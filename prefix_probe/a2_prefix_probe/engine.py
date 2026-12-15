"""EngineCore 侧前缀缓存探测。

通过 vllm.general_plugins 在 EngineCore 上安装 utility 方法，由 endpoint 插件
经 EngineCore client 调用。GPU 命中复用调度器的只读前缀查找；内存/硬盘命中
直接查询调度器进程已持有的 Mooncake 存储 client。
"""
from __future__ import annotations

import time
from typing import Any

from vllm.logger import init_logger

logger = init_logger(__name__)

_NEG_INF = -1


def register() -> None:
    from vllm.v1.engine.core import EngineCore

    if getattr(EngineCore, "_a2_prefix_probe_installed", False):
        return
    EngineCore.a2_prefix_cache_info = _cache_info
    EngineCore.a2_prefix_cache_probe = _probe
    EngineCore._a2_prefix_probe_installed = True


def _dp_rank(core: Any) -> int:
    parallel = core.vllm_config.parallel_config
    rank = getattr(parallel, "data_parallel_index", None)
    if rank is None:
        rank = getattr(parallel, "data_parallel_rank", None)
    return int(rank or 0)


def _cache_info(self: Any) -> dict[str, Any]:
    from vllm.v1.core.kv_cache_utils import get_none_hash_seed

    scheduler = self.scheduler
    config = self.vllm_config
    connector = getattr(scheduler, "connector", None)
    return {
        "dp_rank": _dp_rank(self),
        "block_size": int(scheduler.block_size),
        "hash_block_size": int(scheduler.hash_block_size),
        "hash_algo": str(config.cache_config.prefix_caching_hash_algo),
        "none_hash_seed": str(get_none_hash_seed()),
        "prefix_caching": bool(config.cache_config.enable_prefix_caching),
        "connector": type(connector).__name__ if connector is not None else None,
    }


class _ProbeRequest:
    """只读前缀查找所需的 Request 最小字段。"""

    __slots__ = (
        "block_hashes",
        "num_tokens",
        "num_prompt_tokens",
        "num_computed_tokens",
        "shared_prefix_boundary",
        "request_id",
        "skip_reading_prefix_cache",
        "kv_cache_report_mode",
    )

    def __init__(self, block_hashes: list[Any], num_tokens: int) -> None:
        self.block_hashes = block_hashes
        self.num_tokens = num_tokens
        self.num_prompt_tokens = num_tokens
        self.num_computed_tokens = 0
        self.shared_prefix_boundary = 0
        self.request_id = "a2-prefix-probe"
        self.skip_reading_prefix_cache = False
        self.kv_cache_report_mode = "incremental"


def _local_gpu_tokens(scheduler: Any, block_hashes: list[Any], num_tokens: int) -> int:
    if num_tokens <= 1 or not block_hashes:
        return 0
    request = _ProbeRequest(block_hashes, num_tokens)
    local_lookup = getattr(scheduler, "_get_local_prefix_cache_hit", None)
    if callable(local_lookup):
        result = local_lookup(request)
    else:
        result = scheduler.kv_cache_manager.get_computed_blocks(request)
    return int(result[1] or 0)


def _probe(
    self: Any,
    hashes_blob: bytes,
    hash_len: int,
    num_tokens: int,
    check_pool: bool,
) -> dict[str, Any]:
    started = time.perf_counter()
    scheduler = self.scheduler
    num_tokens = int(num_tokens)
    hash_len = int(hash_len)
    block_hashes: list[bytes] = []
    if hashes_blob and hash_len > 0 and len(hashes_blob) % hash_len == 0:
        block_hashes = [
            hashes_blob[offset : offset + hash_len]
            for offset in range(0, len(hashes_blob), hash_len)
        ]

    gpu_tokens = _local_gpu_tokens(scheduler, block_hashes, num_tokens)
    pool: dict[str, Any] = _empty_pool("not_requested")
    if check_pool and block_hashes:
        pool = _pool_probe(self, scheduler, block_hashes, num_tokens)
    return {
        "dp_rank": _dp_rank(self),
        "gpu_tokens": gpu_tokens,
        "pool": pool,
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
    }


def _empty_pool(
    reason: str,
    queried_tokens: int = 0,
    tier_supported: bool = False,
) -> dict[str, Any]:
    return {
        "total_tokens": 0,
        "memory_tokens": 0,
        "disk_tokens": 0,
        "queried_tokens": int(queried_tokens),
        "tier_supported": bool(tier_supported),
        "reason": reason,
    }


def _pool_probe(
    core: Any,
    scheduler: Any,
    block_hashes: list[bytes],
    num_tokens: int,
) -> dict[str, Any]:
    connector = getattr(scheduler, "connector", None)
    connector_scheduler = getattr(connector, "connector_scheduler", None)
    if connector_scheduler is None or not hasattr(connector_scheduler, "store_scheduler"):
        return _empty_pool("no_ascend_store_connector")
    if getattr(connector_scheduler, "use_layerwise", False):
        return _empty_pool("layerwise_unsupported")
    if getattr(connector_scheduler, "kv_role", None) == "kv_consumer" and not getattr(
        connector_scheduler, "consumer_is_to_load", False
    ):
        return _empty_pool("consumer_no_load")

    granularity = int(getattr(connector_scheduler, "cache_transfer_granularity", 0) or 0)
    if granularity <= 0:
        return _empty_pool("no_granularity")
    queried_tokens = int(num_tokens)
    if getattr(connector_scheduler, "_discard_partial_chunks", True):
        queried_tokens = queried_tokens // granularity * granularity
    if queried_tokens < granularity:
        return _empty_pool("below_granularity", queried_tokens)

    probe = _PoolProbe(connector_scheduler, block_hashes, queried_tokens)
    total_tokens = int(probe.query_total())
    if total_tokens <= 0:
        return {
            "total_tokens": 0,
            "memory_tokens": 0,
            "disk_tokens": 0,
            "queried_tokens": queried_tokens,
            "tier_supported": False,
            "reason": "miss",
        }
    memory_tokens, disk_tokens = probe.query_tiers(total_tokens)
    tier_supported = bool(getattr(probe, "tier_supported", False))
    if memory_tokens is not None:
        memory_tokens = min(int(memory_tokens), total_tokens)
    if disk_tokens is not None:
        disk_tokens = min(int(disk_tokens), total_tokens)
    return {
        "total_tokens": total_tokens,
        "memory_tokens": memory_tokens,
        "disk_tokens": disk_tokens,
        "queried_tokens": queried_tokens,
        "tier_supported": tier_supported,
        "reason": "hit",
    }


class _PoolProbe:
    def __init__(self, connector_scheduler: Any, block_hashes: list[bytes], token_len: int) -> None:
        self.cs = connector_scheduler
        self.block_hashes = block_hashes
        self.token_len = int(token_len)
        self.hash_block_size = int(self.cs.hash_block_size)
        hashed = block_hashes[: max(0, self.token_len // self.hash_block_size)]
        self.hashed_block_hashes = hashed
        self.coordinator = getattr(self.cs, "cache_coordinator", None)
        self.group_block_sizes = [int(size) for size in self.cs.grouped_block_size]
        self.group_families = list(getattr(self.cs, "kv_cache_group_families", []))
        self.model_name = str(self.cs.model_name).rstrip("/")
        self.tp_size = int(self.cs.tp_size)
        self.pp_size = int(self.cs.pp_size)
        self.dcp_size = int(self.cs.dcp_size)
        self.put_step = int(getattr(self.cs, "put_step", 1) or 1)
        self.kv_cache_config = getattr(self.cs, "kv_cache_config", None)
        self.kv_cache_group_ids = list(getattr(self.cs, "kv_cache_group_ids", [0]))
        self.store_scheduler = self.cs.store_scheduler
        self._hashes_cache: dict[int, list[Any]] = {}
        self._chunk_cache: dict[tuple[int, int], tuple[Any, list[str]]] = {}
        self._prefix_cache: dict[int, list[str]] = {}
        self._align_cache: dict[int, bool] = {}
        self.exists: dict[int, dict[int, bool]] = {}
        self.tier_supported = False

    def _use_coordinator(self) -> bool:
        if self.coordinator is None or self.kv_cache_config is None:
            return False
        groups = getattr(self.kv_cache_config, "kv_cache_groups", None) or []
        return sorted(self.kv_cache_group_ids) == list(range(len(groups)))

    def _group_uses_align_state(self, group_id: int) -> bool:
        if group_id in self._align_cache:
            return self._align_cache[group_id]
        result = False
        groups = getattr(self.kv_cache_config, "kv_cache_groups", None) or []
        if group_id < len(groups):
            try:
                from vllm.v1.kv_cache_interface import MambaSpec, UniformTypeKVCacheSpecs

                spec = groups[group_id].kv_cache_spec
                if isinstance(spec, UniformTypeKVCacheSpecs):
                    names = getattr(groups[group_id], "layer_names", None) or []
                    specs = [spec.kv_cache_specs[n] for n in names if n in spec.kv_cache_specs]
                    if not specs:
                        specs = list(spec.kv_cache_specs.values())
                else:
                    specs = [spec]
                result = any(
                    isinstance(item, MambaSpec)
                    and getattr(item, "mamba_cache_mode", None) == "align"
                    for item in specs
                )
            except Exception:
                result = group_id in getattr(self.cs, "num_speculative_blocks_by_group", {})
        self._align_cache[group_id] = result
        return result

    def _group_hashes(self, group_id: int) -> list[Any]:
        cached = self._hashes_cache.get(group_id)
        if cached is not None:
            return cached
        block_size = self.group_block_sizes[group_id]
        scale = max(1, block_size // self.hash_block_size)
        count = len(self.hashed_block_hashes) // scale
        hashes = [self.hashed_block_hashes[(index + 1) * scale - 1] for index in range(count)]
        self._hashes_cache[group_id] = hashes
        return hashes

    def _variant_prefixes(self, group_id: int) -> list[str]:
        cached = self._prefix_cache.get(group_id)
        if cached is not None:
            return cached
        if self._group_uses_align_state(group_id):
            head_ranks = self.tp_size
        elif getattr(self.cs, "use_mla", False):
            head_ranks = 1
        else:
            num_kv_head = int(getattr(self.cs, "num_kv_head", 0) or 0)
            head_ranks = (
                min(self.tp_size, num_kv_head)
                if num_kv_head > 0
                else max(1, self.tp_size // max(1, self.put_step))
            )
        family = self.group_families[group_id] if group_id < len(self.group_families) else "default"
        prefixes: list[str] = []
        for pp_rank in range(max(1, self.pp_size)):
            for dcp_rank in range(max(1, self.dcp_size)):
                for head_rank in range(head_ranks):
                    prefixes.append(
                        f"{self.model_name}@dcp:{dcp_rank}@head_or_tp_rank:{head_rank}"
                        f"@pp_rank:{pp_rank}@group:{group_id}@cache_role:kv"
                        f"@cache_family:{family}@"
                    )
        self._prefix_cache[group_id] = prefixes
        return prefixes

    def _chunk(self, group_id: int, index: int) -> tuple[Any, list[str]]:
        key = (group_id, index)
        cached = self._chunk_cache.get(key)
        if cached is not None:
            return cached
        block_hash = self._group_hashes(group_id)[index]
        hash_text = block_hash if isinstance(block_hash, str) else block_hash.hex()
        keys = [prefix + hash_text for prefix in self._variant_prefixes(group_id)]
        result = (block_hash, keys)
        self._chunk_cache[key] = result
        return result

    def _exists_states(self, keys: list[str]) -> list[bool]:
        backend = self.store_scheduler
        exists_fn = getattr(backend, "batch_is_exist", None)
        if not callable(exists_fn):
            raise RuntimeError("store scheduler has no batch_is_exist")
        states = exists_fn(keys)
        if states is None or len(states) != len(keys):
            raise RuntimeError(
                f"batch_is_exist returned {None if states is None else len(states)} "
                f"states for {len(keys)} keys"
            )
        result: list[bool] = []
        for index, value in enumerate(states):
            state = int(value)
            if state == 1:
                result.append(True)
            elif state == 0:
                result.append(False)
            else:
                raise RuntimeError(f"batch_is_exist failed at key index {index}: state={state}")
        return result

    def _query_group_exists(
        self,
        group_id: int,
        group_block_hashes: Any,
        lookup_mask: Any,
    ) -> list[Any]:
        spans: list[tuple[int, list[str]]] = []
        all_keys: list[str] = []
        for index in range(len(group_block_hashes)):
            if lookup_mask is not None and not (
                index < len(lookup_mask) and bool(lookup_mask[index])
            ):
                continue
            _, keys = self._chunk(group_id, index)
            spans.append((index, keys))
            all_keys.extend(keys)
        group_exists = self.exists.setdefault(group_id, {})
        if not all_keys:
            return []
        states = self._exists_states(all_keys)
        present: list[Any] = []
        offset = 0
        for index, keys in spans:
            block_states = states[offset : offset + len(keys)]
            offset += len(keys)
            ok = all(block_states)
            group_exists[index] = ok
            if ok:
                present.append(group_block_hashes[index])
        return present

    def query_total(self) -> int:
        if self._use_coordinator():
            return int(
                self.coordinator.find_reachable_hit_tokens(
                    self.block_hashes,
                    self.token_len,
                    self._query_group_exists,
                    log_context="a2_prefix_probe",
                    hbm_hit_tokens=0,
                )
            )
        return self._fallback_hit(None)

    def _fallback_group_flags(self, group_id: int, tier: dict[int, set[int]] | None) -> dict[int, bool]:
        hashes = self._group_hashes(group_id)
        flags: dict[int, bool] = {}
        if tier is not None:
            allowed = tier.get(group_id, set())
            for index in range(len(hashes)):
                flags[index] = index in allowed
            return flags
        existing = self.exists.get(group_id)
        if existing is not None and existing:
            return dict(existing)
        spans: list[tuple[int, list[str]]] = []
        all_keys: list[str] = []
        for index in range(len(hashes)):
            _, keys = self._chunk(group_id, index)
            spans.append((index, keys))
            all_keys.extend(keys)
        group_exists = self.exists.setdefault(group_id, {})
        if all_keys:
            states = self._exists_states(all_keys)
            offset = 0
            for index, keys in spans:
                block_states = states[offset : offset + len(keys)]
                offset += len(keys)
                group_exists[index] = all(block_states)
        for index in range(len(hashes)):
            flags[index] = bool(group_exists.get(index, False))
        return flags

    def _fallback_hit(self, tier: dict[int, set[int]] | None) -> int:
        granularity = int(getattr(self.cs, "cache_transfer_granularity", 1) or 1)
        hits: list[int] = []
        for group_id in self.kv_cache_group_ids:
            if group_id >= len(self.group_block_sizes):
                continue
            block_size = self.group_block_sizes[group_id]
            flags = self._fallback_group_flags(group_id, tier)
            count = len(flags)
            if count == 0:
                hits.append(0)
                continue
            ends = [min((index + 1) * block_size, self.token_len) for index in range(count)]
            starts = [index * block_size for index in range(count)]
            if self._group_uses_align_state(group_id):
                hit_end = 0
                for index in range(count - 1, -1, -1):
                    if flags.get(index, False) and ends[index] % granularity == 0:
                        hit_end = ends[index]
                        break
            else:
                hit_end = ends[-1]
                for index in range(count):
                    if not flags.get(index, False):
                        hit_end = 0
                        for hit_index in range(index, 0, -1):
                            if starts[hit_index] % granularity == 0:
                                hit_end = starts[hit_index]
                                break
                        break
            hits.append(int(hit_end))
        return min(hits) if hits else 0

    def _descriptor_tiers(
        self,
        total_tokens: int,
    ) -> tuple[dict[int, set[int]], dict[int, set[int]]] | None:
        backend = self.store_scheduler
        ensure = getattr(backend, "ensure_initialized", None)
        if callable(ensure):
            ensure()
        store = getattr(backend, "store", None)
        fetch = getattr(store, "batch_get_replica_desc", None) if store is not None else None
        if not callable(fetch):
            return None
        selected: list[tuple[int, int, list[str]]] = []
        for group_id, mapping in self.exists.items():
            if group_id >= len(self.group_block_sizes):
                continue
            block_size = self.group_block_sizes[group_id]
            for index, ok in mapping.items():
                if not ok:
                    continue
                if index * block_size >= total_tokens:
                    continue
                _, keys = self._chunk(group_id, index)
                selected.append((group_id, index, keys))
        if not selected:
            return {}, {}
        flat_keys: list[str] = []
        spans: list[tuple[int, int, int, int]] = []
        for group_id, index, keys in selected:
            spans.append((group_id, index, len(flat_keys), len(keys)))
            flat_keys.extend(keys)
        descriptors: dict[str, Any] = {}
        batch_size = 8192
        for start in range(0, len(flat_keys), batch_size):
            batch = flat_keys[start : start + batch_size]
            result = fetch(batch)
            if not isinstance(result, dict):
                raise RuntimeError(
                    f"batch_get_replica_desc returned {type(result).__name__}, expected dict"
                )
            descriptors.update(result)
        memory: dict[int, set[int]] = {}
        disk: dict[int, set[int]] = {}
        for group_id, index, start, count in spans:
            keys = flat_keys[start : start + count]
            has_memory = True
            has_disk = True
            for key in keys:
                infos = descriptors.get(key)
                if not infos:
                    has_memory = False
                    has_disk = False
                    break
                if not isinstance(infos, (list, tuple)):
                    infos = [infos]
                key_memory = any(_descriptor_flag(info, "is_memory_replica") for info in infos)
                key_disk = any(
                    _descriptor_flag(info, "is_disk_replica")
                    or _descriptor_flag(info, "is_local_disk_replica")
                    for info in infos
                )
                has_memory = has_memory and key_memory
                has_disk = has_disk and key_disk
                if not has_memory and not has_disk:
                    break
            if has_memory:
                memory.setdefault(group_id, set()).add(index)
            if has_disk:
                disk.setdefault(group_id, set()).add(index)
        return memory, disk

    def _tier_query(
        self,
        tier: dict[int, set[int]],
    ) -> int:
        if self._use_coordinator():
            def query_group_hits(group_id: int, group_block_hashes: Any, lookup_mask: Any) -> list[Any]:
                indices = tier.get(group_id)
                if not indices:
                    return []
                present: list[Any] = []
                for index in indices:
                    if index >= len(group_block_hashes):
                        continue
                    if lookup_mask is not None and not (
                        index < len(lookup_mask) and bool(lookup_mask[index])
                    ):
                        continue
                    present.append(group_block_hashes[index])
                return present

            return int(
                self.coordinator.find_reachable_hit_tokens(
                    self.block_hashes,
                    self.token_len,
                    query_group_hits,
                    log_context="a2_prefix_probe_tier",
                    hbm_hit_tokens=0,
                )
            )
        return self._fallback_hit(tier)

    def query_tiers(self, total_tokens: int) -> tuple[int | None, int | None]:
        tiers = self._descriptor_tiers(total_tokens)
        if tiers is None:
            self.tier_supported = False
            return None, None
        self.tier_supported = True
        memory_set, disk_set = tiers
        memory_tokens = self._tier_query(memory_set)
        disk_tokens = self._tier_query(disk_set)
        return memory_tokens, disk_tokens


def _descriptor_flag(descriptor: Any, name: str) -> bool:
    method = getattr(descriptor, name, None)
    if not callable(method):
        return False
    try:
        return bool(method())
    except Exception:
        return False
