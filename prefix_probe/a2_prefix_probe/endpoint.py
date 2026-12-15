"""API server 侧 HTTP 探测端点。

通过 vllm.endpoint_plugins 注册 `/plugins/a2_prefix_probe/probe`。路由在 API
server 进程内完成请求渲染与 block hash 计算，再并发调用各 EngineCore 的
utility 方法汇总 GPU 与 Mooncake 池命中。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from vllm.logger import init_logger

logger = init_logger(__name__)

PROBE_PATH = "/plugins/a2_prefix_probe/probe"


class PrefixCacheProbePlugin:
    name = "a2_prefix_probe"
    required_tasks = ("generate",)

    def attach_router(self, app: FastAPI) -> None:
        @app.post(PROBE_PATH)
        async def prefix_cache_probe(raw_request: Request) -> JSONResponse:
            handler = getattr(raw_request.app.state, "a2_prefix_probe", None)
            if handler is None:
                raise HTTPException(status_code=503, detail="prefix probe not initialized")
            try:
                body = await raw_request.json()
            except Exception as error:
                raise HTTPException(status_code=400, detail=f"invalid JSON: {error}") from error
            if not isinstance(body, dict):
                raise HTTPException(status_code=400, detail="request body must be a JSON object")
            try:
                return JSONResponse(await handler.probe(body))
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            except Exception as error:
                logger.exception("前缀缓存探测失败")
                raise HTTPException(status_code=502, detail=str(error)) from error

    async def init_state(self, engine_client: Any, state: Any, args: Any) -> None:
        if engine_client is None:
            state.a2_prefix_probe = None
            return
        state.a2_prefix_probe = PrefixCacheProbe(engine_client, state)


class _HashRequest:
    __slots__ = (
        "block_hashes",
        "all_token_ids",
        "num_tokens",
        "cache_salt",
        "mm_features",
        "lora_request",
        "prompt_embeds",
        "_prompt_embeds_per_block_hashes",
    )

    def __init__(self, token_ids: list[int], cache_salt: str | None) -> None:
        self.block_hashes: list[bytes] = []
        self.all_token_ids = token_ids
        self.num_tokens = len(token_ids)
        self.cache_salt = cache_salt
        self.mm_features: list[Any] = []
        self.lora_request = None
        self.prompt_embeds = None
        self._prompt_embeds_per_block_hashes: dict[tuple[int, int], bytes] = {}


class PrefixCacheProbe:
    def __init__(self, engine_client: Any, state: Any) -> None:
        self.engine_client = engine_client
        self.state = state
        self._info: dict[str, Any] | None = None
        self._info_lock = asyncio.Lock()
        self._block_hasher = None

    def _engine_targets(self) -> tuple[Any, list[tuple[int, Any]]]:
        client = getattr(self.engine_client, "engine_core", None)
        if client is None:
            raise RuntimeError("engine_client has no engine_core")
        engines = getattr(client, "core_engines", None)
        if engines:
            ranks = getattr(client, "engine_ranks_managed", None)
            if not ranks or len(ranks) != len(engines):
                ranks = list(range(len(engines)))
            return client, [(int(rank), engine) for rank, engine in zip(ranks, engines)]
        single = getattr(client, "core_engine", None)
        if single is not None:
            return client, [(0, single)]
        raise RuntimeError("engine_core client has no engine identity")

    @staticmethod
    async def _call_utility(client: Any, method: str, args: tuple[Any, ...], engine: Any) -> Any:
        private = getattr(client, "_call_utility_async", None)
        if callable(private):
            return await private(method, *args, engine=engine)
        public = getattr(client, "call_utility_async", None)
        if callable(public):
            return await public(method, *args)
        raise RuntimeError("engine_core client has no utility call method")

    @staticmethod
    def _supports_per_engine_call(client: Any) -> bool:
        return callable(getattr(client, "_call_utility_async", None))

    async def _get_info(self) -> dict[str, Any]:
        if self._info is not None:
            return self._info
        async with self._info_lock:
            if self._info is not None:
                return self._info
            client, targets = self._engine_targets()
            _, engine = targets[0]
            info = await self._call_utility(client, "a2_prefix_cache_info", (), engine)
            if not isinstance(info, dict) or "hash_block_size" not in info:
                raise RuntimeError(f"unexpected prefix cache info: {info!r}")
            from vllm.utils.hashing import get_hash_fn_by_name
            from vllm.v1.core import kv_cache_utils

            hash_fn = get_hash_fn_by_name(str(info["hash_algo"]))
            seed = str(info["none_hash_seed"])
            kv_cache_utils._NONE_HASH_SEED = seed
            kv_cache_utils.NONE_HASH = kv_cache_utils.BlockHash(hash_fn(seed))
            self._block_hasher = kv_cache_utils.get_request_block_hasher(
                int(info["hash_block_size"]), hash_fn
            )
            self._info = info
            return info

    async def _render_chat(self, body: dict[str, Any]) -> tuple[list[int], str | None]:
        from vllm.entrypoints.openai.chat_completion.protocol import ChatCompletionRequest
        from vllm.entrypoints.serve.engine.protocol import ErrorResponse

        request = ChatCompletionRequest.model_validate(body)
        renderer = getattr(self.state, "serving_render", None)
        if renderer is None:
            raise ValueError("serving_render unavailable")
        result = await renderer.render_chat_request(request)
        if isinstance(result, ErrorResponse):
            raise ValueError(result.error.message)
        if getattr(result, "features", None) is not None:
            raise ValueError("multimodal probe unsupported")
        token_ids = list(result.token_ids)
        if not token_ids:
            raise ValueError("no token_ids rendered")
        return token_ids, getattr(result, "cache_salt", None)

    async def _render_completion(self, body: dict[str, Any]) -> tuple[list[int], str | None]:
        from vllm.entrypoints.openai.completion.protocol import CompletionRequest
        from vllm.entrypoints.serve.engine.protocol import ErrorResponse

        request = CompletionRequest.model_validate(body)
        renderer = getattr(self.state, "serving_render", None)
        if renderer is None:
            raise ValueError("serving_render unavailable")
        result = await renderer.render_completion_request(request)
        if isinstance(result, ErrorResponse):
            raise ValueError(result.error.message)
        if not isinstance(result, list) or len(result) != 1:
            raise ValueError("probe supports exactly one completion prompt")
        item = result[0]
        if getattr(item, "features", None) is not None:
            raise ValueError("multimodal probe unsupported")
        token_ids = list(item.token_ids)
        if not token_ids:
            raise ValueError("no token_ids rendered")
        return token_ids, getattr(item, "cache_salt", None)

    async def _render_responses(self, body: dict[str, Any]) -> tuple[list[int], str | None]:
        from vllm.entrypoints.openai.responses.protocol import ResponsesRequest
        from vllm.entrypoints.serve.engine.protocol import ErrorResponse

        request = ResponsesRequest.model_validate(body)
        renderer = getattr(self.state, "serving_render", None)
        if renderer is None:
            raise ValueError("serving_render unavailable")
        result = await renderer.render_responses_request(request)
        if isinstance(result, ErrorResponse):
            raise ValueError(result.error.message)
        if getattr(result, "features", None) is not None:
            raise ValueError("multimodal probe unsupported")
        token_ids = list(result.token_ids)
        if not token_ids:
            raise ValueError("no token_ids rendered")
        return token_ids, getattr(result, "cache_salt", None)

    async def _token_ids(self, body: dict[str, Any]) -> tuple[list[int], str | None]:
        raw_tokens = body.get("token_ids", body.get("prompt_token_ids"))
        if raw_tokens is not None:
            if not isinstance(raw_tokens, list) or not raw_tokens:
                raise ValueError("token_ids must be a non-empty integer list")
            if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in raw_tokens):
                raise ValueError("token_ids must be a non-empty integer list")
            return list(raw_tokens), body.get("cache_salt")
        if "messages" in body:
            return await self._render_chat(body)
        if "prompt" in body:
            return await self._render_completion(body)
        if "input" in body:
            return await self._render_responses(body)
        raise ValueError("request must contain token_ids, messages, prompt or input")

    async def _block_hash_blob(
        self,
        token_ids: list[int],
        cache_salt: str | None,
    ) -> tuple[bytes, int, dict[str, Any]]:
        info = await self._get_info()
        hasher = self._block_hasher
        if hasher is None:
            raise RuntimeError("block hasher not initialized")
        hashes = hasher(_HashRequest(token_ids, cache_salt))
        if not hashes:
            return b"", 0, info
        return b"".join(hashes), len(hashes[0]), info

    async def probe(self, body: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        token_ids, cache_salt = await self._token_ids(body)
        hashes_blob, hash_len, info = await self._block_hash_blob(token_ids, cache_salt)
        num_tokens = len(token_ids)
        client, targets = self._engine_targets()
        if not targets:
            raise RuntimeError("no engine cores")
        if len(targets) > 1 and not self._supports_per_engine_call(client):
            raise RuntimeError("engine_core client cannot target individual engines")
        ranks = [rank for rank, _ in targets]
        if not hashes_blob:
            gpu_hits = [{"rank": rank, "tokens": 0} for rank in ranks]
            pool = {
                "total_tokens": 0,
                "memory_tokens": 0,
                "disk_tokens": 0,
                "queried_tokens": 0,
                "tier_supported": False,
                "reason": "no_full_block",
            }
        else:
            async def one(index: int, rank: int, engine: Any) -> dict[str, Any]:
                result = await self._call_utility(
                    client,
                    "a2_prefix_cache_probe",
                    (hashes_blob, hash_len, num_tokens, index == 0),
                    engine,
                )
                if not isinstance(result, dict):
                    raise RuntimeError(f"unexpected engine probe result: {result!r}")
                return result

            results = await asyncio.gather(
                *(one(index, rank, engine) for index, (rank, engine) in enumerate(targets))
            )
            gpu_hits = []
            pool = None
            for rank, result in zip(ranks, results):
                actual_rank = int(result.get("dp_rank", rank))
                gpu_hits.append({"rank": actual_rank, "tokens": int(result.get("gpu_tokens", 0))})
                if pool is None and isinstance(result.get("pool"), dict):
                    pool = result["pool"]
            gpu_hits.sort(key=lambda item: item["rank"])
            if pool is None:
                pool = {
                    "total_tokens": 0,
                    "memory_tokens": 0,
                    "disk_tokens": 0,
                    "queried_tokens": 0,
                    "tier_supported": False,
                    "reason": "no_pool_result",
                }
        return {
            "prompt_tokens": num_tokens,
            "block_size": int(info.get("block_size", 0)),
            "hash_block_size": int(info.get("hash_block_size", 0)),
            "gpu_hits": gpu_hits,
            "pool": pool,
            "probe_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }
