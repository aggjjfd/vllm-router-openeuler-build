"""单机 vLLM-Ascend DP 分流代理：按实时前缀缓存状态选 rank，拒绝冷长请求。"""
from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

BACKEND_URL = os.environ.get("BACKEND_URL", "http://127.0.0.1:8900").rstrip("/")
PROBE_PATH = os.environ.get("PROBE_PATH", "/plugins/a2_prefix_probe/probe")
PROBE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT_SECS", "2"))
COLD_PROMPT_MISS_TOKENS = int(os.environ.get("COLD_PROMPT_MISS_TOKENS", "50000"))
SHORT_PROMPT_TOKENS = int(os.environ.get("SHORT_PROMPT_TOKENS", "4096"))
AFFINITY_MIN_HIT_TOKENS = int(os.environ.get("AFFINITY_MIN_HIT_TOKENS", "256"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").lower()

_COLORS = {"info": "\033[36m", "warn": "\033[33m", "error": "\033[31m", "ok": "\033[32m"}
_LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30, "error": 40}
_MIN_LOG_LEVEL = _LEVELS.get(LOG_LEVEL, 20)
_RESET = "\033[0m"
_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


def log(level: str, stage: str, **fields: Any) -> None:
    if _LEVELS.get(level, 20) < _MIN_LOG_LEVEL:
        return
    color = _COLORS.get(level, _COLORS["info"])
    parts = " ".join(f"{key}={value}" for key, value in fields.items())
    stamp = time.strftime("%H:%M:%S")
    print(f"{stamp} {color}[{stage}]{_RESET} {parts}", flush=True)


class RouterState:
    def __init__(self) -> None:
        self.inflight: dict[int, int] = {}
        self.cursor = 0

    def acquire(self, rank: int) -> None:
        self.inflight[rank] = self.inflight.get(rank, 0) + 1

    def release(self, rank: int) -> None:
        current = self.inflight.get(rank, 0)
        if current <= 1:
            self.inflight.pop(rank, None)
        else:
            self.inflight[rank] = current - 1

    def choose_least_loaded(self, candidates: list[int]) -> int:
        ordered = sorted(set(candidates))
        if not ordered:
            return 0
        min_load = min(self.inflight.get(rank, 0) for rank in ordered)
        pool = [rank for rank in ordered if self.inflight.get(rank, 0) == min_load]
        start = self.cursor % len(ordered)
        rotated = ordered[start:] + ordered[:start]
        chosen = next(rank for rank in rotated if rank in pool)
        self.cursor = (ordered.index(chosen) + 1) % len(ordered)
        return chosen


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http_client = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=512, max_keepalive_connections=128),
        timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=None),
        trust_env=False,
    )
    app.state.router = RouterState()
    try:
        yield
    finally:
        await app.state.http_client.aclose()


app = FastAPI(lifespan=lifespan)


def _headers_for_upstream(request: Request, rank: int | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        lowered = key.lower()
        if lowered in _HOP_HEADERS or lowered == "x-data-parallel-rank":
            continue
        headers[key] = value
    if rank is not None:
        headers["X-data-parallel-rank"] = str(rank)
    return headers


def _response_headers(upstream: httpx.Response, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in upstream.headers.items():
        lowered = key.lower()
        if lowered in _HOP_HEADERS or lowered == "content-encoding":
            continue
        headers[key] = value
    if extra:
        headers.update(extra)
    return headers


async def _probe(client: httpx.AsyncClient, body: bytes) -> dict[str, Any] | None:
    try:
        response = await client.post(
            f"{BACKEND_URL}{PROBE_PATH}",
            content=body,
            headers={"Content-Type": "application/json"},
            timeout=PROBE_TIMEOUT,
        )
    except Exception as error:
        log("warn", "探测失败", error=repr(error))
        return None
    if response.status_code != 200:
        log("warn", "探测失败", status=response.status_code, body=response.text[:200])
        return None
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        log("warn", "探测失败", error="invalid_json")
        return None
    return payload if isinstance(payload, dict) else None


def _decide(probe: dict[str, Any]) -> dict[str, Any]:
    prompt_tokens = int(probe.get("prompt_tokens") or 0)
    pool = probe.get("pool") or {}
    pool_total = int(pool.get("total_tokens") or 0)
    gpu_hits = probe.get("gpu_hits") or []
    parsed: list[tuple[int, int]] = []
    for item in gpu_hits:
        if not isinstance(item, dict):
            continue
        try:
            parsed.append((int(item.get("rank")), int(item.get("tokens") or 0)))
        except (TypeError, ValueError):
            continue
    best_gpu = max((tokens for _, tokens in parsed), default=0)
    known_tokens = max(best_gpu, pool_total)
    if prompt_tokens - known_tokens > COLD_PROMPT_MISS_TOKENS:
        return {
            "action": "reject",
            "reason": "cold_prefix_miss",
            "prompt_tokens": prompt_tokens,
            "known_prefix_tokens": known_tokens,
            "cold_miss_tokens": prompt_tokens - known_tokens,
            "cold_miss_limit": COLD_PROMPT_MISS_TOKENS,
            "gpu_tokens": best_gpu,
            "pool_tokens": pool_total,
        }
    if not parsed:
        return {"action": "forward", "rank": None, "prompt_tokens": prompt_tokens, "pool_tokens": pool_total}
    use_affinity = best_gpu > 0 and (
        prompt_tokens > SHORT_PROMPT_TOKENS or best_gpu >= AFFINITY_MIN_HIT_TOKENS
    )
    if use_affinity:
        candidates = [rank for rank, tokens in parsed if tokens == best_gpu]
    else:
        candidates = [rank for rank, _ in parsed]
    return {
        "action": "forward",
        "candidates": candidates,
        "prompt_tokens": prompt_tokens,
        "best_gpu": best_gpu,
        "pool_tokens": pool_total,
        "affinity": use_affinity,
    }


def _cached_tokens(payload: Any) -> int:
    if not isinstance(payload, dict):
        return 0
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        return 0
    try:
        return int(details.get("cached_tokens") or 0)
    except (TypeError, ValueError):
        return 0


async def _forward(request: Request, path: str) -> Response:
    body = await request.body()
    payload: dict[str, Any] | None = None
    if body:
        try:
            parsed = json.loads(body)
        except (ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            payload = parsed
    client: httpx.AsyncClient = request.app.state.http_client
    router: RouterState = request.app.state.router
    probe = await _probe(client, body) if payload is not None else None
    rank: int | None = None
    decision: dict[str, Any] = {"action": "forward", "rank": None}
    if probe is not None:
        decision = _decide(probe)
        if decision["action"] == "reject":
            log(
                "warn",
                "拒绝",
                prompt_tokens=decision["prompt_tokens"],
                known_prefix_tokens=decision["known_prefix_tokens"],
                cold_miss_tokens=decision["cold_miss_tokens"],
                limit=COLD_PROMPT_MISS_TOKENS,
            )
            return JSONResponse(
                {
                    "error": {
                        "message": (
                            f"长请求冷增量{decision['cold_miss_tokens']} tokens超过上限"
                            f"{COLD_PROMPT_MISS_TOKENS}，请先通过同前缀增量对话建立缓存"
                        ),
                        "type": "cold_prefix_miss",
                        "prompt_tokens": decision["prompt_tokens"],
                        "known_prefix_tokens": decision["known_prefix_tokens"],
                        "cold_miss_tokens": decision["cold_miss_tokens"],
                        "cold_miss_limit": COLD_PROMPT_MISS_TOKENS,
                        "gpu_tokens": decision["gpu_tokens"],
                        "pool_tokens": decision["pool_tokens"],
                    }
                },
                status_code=413,
            )
        candidates = decision.get("candidates") or []
        if candidates:
            rank = router.choose_least_loaded(candidates)
    headers = _headers_for_upstream(request, rank)
    upstream_request = client.build_request(
        request.method,
        f"{BACKEND_URL}{path}",
        content=body,
        headers=headers,
    )
    if rank is not None:
        router.acquire(rank)
    started = time.perf_counter()
    try:
        upstream = await client.send(upstream_request, stream=True)
    except Exception as error:
        if rank is not None:
            router.release(rank)
        log("error", "转发失败", error=repr(error))
        return JSONResponse(
            {"error": {"message": f"后端请求失败：{error}", "type": "upstream_error"}},
            status_code=502,
        )
    stream = bool(payload.get("stream")) if payload is not None else False
    extra_headers: dict[str, str] = {}
    if rank is not None:
        extra_headers["X-Prefix-Proxy-Rank"] = str(rank)
    if probe is not None:
        extra_headers["X-Prefix-Proxy-Known-Tokens"] = str(
            decision.get("known_prefix_tokens")
            if "known_prefix_tokens" in decision
            else max(decision.get("best_gpu", 0), decision.get("pool_tokens", 0))
        )
    if stream:
        async def body_iterator():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()
                if rank is not None:
                    router.release(rank)
                log(
                    "info",
                    "完成",
                    rank=rank,
                    status=upstream.status_code,
                    ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=decision.get("prompt_tokens"),
                    gpu_tokens=decision.get("best_gpu"),
                    pool_tokens=decision.get("pool_tokens"),
                    inflight=router.inflight.get(rank, 0) if rank is not None else None,
                )

        log(
            "info",
            "路由",
            rank=rank,
            status=upstream.status_code,
            prompt_tokens=decision.get("prompt_tokens"),
            gpu_tokens=decision.get("best_gpu"),
            pool_tokens=decision.get("pool_tokens"),
            affinity=decision.get("affinity"),
            inflight=router.inflight.get(rank, 0) if rank is not None else None,
        )
        return StreamingResponse(
            body_iterator(),
            status_code=upstream.status_code,
            headers=_response_headers(upstream, extra_headers),
        )
    try:
        content = await upstream.aread()
    finally:
        await upstream.aclose()
        if rank is not None:
            router.release(rank)
    cached = 0
    content_type = upstream.headers.get("content-type", "")
    if "json" in content_type and upstream.status_code == 200:
        try:
            cached = _cached_tokens(json.loads(content))
        except (ValueError, json.JSONDecodeError):
            cached = 0
    log(
        "info",
        "完成",
        rank=rank,
        status=upstream.status_code,
        ms=int((time.perf_counter() - started) * 1000),
        prompt_tokens=decision.get("prompt_tokens"),
        gpu_tokens=decision.get("best_gpu"),
        pool_tokens=decision.get("pool_tokens"),
        cached_tokens=cached,
        inflight=router.inflight.get(rank, 0) if rank is not None else None,
    )
    return Response(
        content=content,
        status_code=upstream.status_code,
        headers=_response_headers(upstream, extra_headers),
    )


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    return await _forward(request, "/v1/chat/completions")


@app.post("/v1/completions")
async def completions(request: Request) -> Response:
    return await _forward(request, "/v1/completions")


@app.post("/v1/responses")
async def responses(request: Request) -> Response:
    return await _forward(request, "/v1/responses")


@app.get("/health")
@app.get("/healthcheck")
async def healthcheck(request: Request) -> JSONResponse:
    client: httpx.AsyncClient = request.app.state.http_client
    try:
        response = await client.get(f"{BACKEND_URL}/health", timeout=3.0)
        ready = response.status_code == 200
    except Exception:
        ready = False
    payload = {
        "status": "healthy" if ready else "starting",
        "backend": BACKEND_URL,
        "probe_path": PROBE_PATH,
        "cold_miss_limit": COLD_PROMPT_MISS_TOKENS,
    }
    return JSONResponse(payload, status_code=200 if ready else 503)


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def passthrough(path: str, request: Request) -> Response:
    body = await request.body()
    client: httpx.AsyncClient = request.app.state.http_client
    headers = _headers_for_upstream(request, None)
    upstream_request = client.build_request(
        request.method,
        f"{BACKEND_URL}/{path}",
        content=body,
        headers=headers,
    )
    upstream = await client.send(upstream_request, stream=True)
    try:
        content = await upstream.aread()
    finally:
        await upstream.aclose()
    return Response(
        content=content,
        status_code=upstream.status_code,
        headers=_response_headers(upstream),
    )


if __name__ == "__main__":
    uvicorn_level = "warning" if LOG_LEVEL in ("warn", "warning") else LOG_LEVEL
    uvicorn.run(
        app,
        host=os.environ.get("PROXY_HOST", "0.0.0.0"),
        port=int(os.environ.get("PROXY_PORT", "30120")),
        log_level=uvicorn_level,
    )
