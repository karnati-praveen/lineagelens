"""Reproducible performance benchmark for the LineageLens proxy.

Measures:
  1. Direct fake-upstream baseline vs proxied FastAPI app (ASGITransport -> MockTransport)
     to isolate proxy-added latency (non-streaming small/large, streaming 100/500 SSE chunks)
     and sustained request throughput (req/s).
  2. Micro-benchmarks for proxy hot-path stages:
     - detect_provider_from_inbound
     - classify_request
     - ingest._redact / ingest._redact_value
     - ingest._compute_shingles
     - ingest._build_commitments

Runs >= 5 measured iterations (default 7) after warmup and reports medians.

Usage:
    cd lineagelens-proxy && python bench/bench_proxy.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import statistics
import sys
import time
from pathlib import Path

# Configure isolated test environment before importing proxy modules.
os.environ.setdefault("UPSTREAM_URL", "https://api.anthropic.com")
os.environ.setdefault("BACKEND_URL", "http://127.0.0.1:19998")
os.environ.setdefault("BACKEND_INGEST_TOKEN", "bench-token")
os.environ.setdefault("PROXY_WORKSPACE_ID", "bench-ws")

PROXY_DIR = Path(__file__).resolve().parent.parent
if str(PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(PROXY_DIR))

import httpx  # noqa: E402
import classifier  # noqa: E402
import ingest  # noqa: E402
import proxy  # noqa: E402
import routing_cache  # noqa: E402


# ── Synthetic realistic payloads ──────────────────────────────────────────────

_SAMPLE_CODE = "\n".join(
    f"def compute_item_{i}(x: int, y: int) -> int:\n    return (x * {i + 1}) + y\n"
    for i in range(120)
)  # ~8.5 KB of Python code

_SAMPLE_TEXT_WITH_SECRETS = (
    "Here is the client setup:\n"
    "API_KEY = 'sk-proj-abcdefghijklmnopqrstuvwxyz123456'\n"
    "GH_TOKEN = 'ghp_1234567890abcdefghij1234567890abcd'\n"
    + _SAMPLE_CODE
)

_ANTHROPIC_SMALL_REQ = json.dumps({
    "model": "claude-sonnet-4-6",
    "max_tokens": 128,
    "system": "You are a helpful coding assistant.",
    "messages": [{"role": "user", "content": "Write a health check function."}],
}).encode()

_ANTHROPIC_LARGE_REQ = json.dumps({
    "model": "claude-opus-4-7",
    "max_tokens": 1024,
    "system": "You are an expert software engineer.",
    "tools": [{"name": "Edit", "input_schema": {"type": "object"}}],
    "messages": [
        {"role": "user", "content": f"Refactor this module:\n```python\n{_SAMPLE_CODE}\n```"},
        {"role": "assistant", "content": "Sure, I will inspect the code."},
        {"role": "user", "content": "Please apply the edit cleanly."},
    ],
}).encode()

_ANTHROPIC_SMALL_RESP = json.dumps({
    "id": "msg_bench_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-4-6",
    "content": [{"type": "text", "text": "```python app.py\ndef health():\n    return {'ok': True}\n```"}],
    "usage": {"input_tokens": 40, "output_tokens": 25},
}).encode()

_ANTHROPIC_TOOL_RESP = json.dumps({
    "id": "msg_bench_2",
    "type": "message",
    "role": "assistant",
    "model": "claude-opus-4-7",
    "content": [{
        "type": "tool_use",
        "id": "toolu_bench_1",
        "name": "Edit",
        "input": {
            "file_path": "app/service.py",
            "old_string": "def old():\n    pass\n",
            "new_string": _SAMPLE_CODE,
        },
    }],
    "usage": {"input_tokens": 1500, "output_tokens": 900},
}).encode()


_ANTHROPIC_LARGE_NO_TOOLS_REQ = json.dumps({
    "model": "claude-opus-4-7",
    "max_tokens": 1024,
    "system": "You are a careful coding assistant.",
    "messages": [
        {"role": "user", "content": f"Explain this module:\n```python\n{_SAMPLE_CODE}\n```"},
        {"role": "assistant", "content": "Here is an overview."},
        {"role": "user", "content": "Give me a detailed walkthrough of every function and edge case in the module above."},
    ],
}).encode()

_ANTHROPIC_TOOL_RESOLVE_REQ = json.dumps({
    "model": "claude-opus-4-7",
    "max_tokens": 256,
    "system": "You are a helpful coding assistant.",
    "tools": [{"name": "Edit", "input_schema": {"type": "object"}}],
    "messages": [
        {"role": "user", "content": "Edit app/service.py"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_bench_resolve", "name": "Edit", "input": {"file_path": "app/service.py", "old_string": "pass", "new_string": _SAMPLE_CODE}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_bench_resolve", "content": "Successfully edited app/service.py"}]},
    ],
}).encode()


def _make_sse_chunks(n_deltas: int) -> list[bytes]:
    chunks = [
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_s1","role":"assistant"}}\n\n',
        b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
    ]
    for i in range(n_deltas):
        evt = {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": f"line_{i} = {i}\n"},
        }
        chunks.append(f"event: content_block_delta\ndata: {json.dumps(evt)}\n\n".encode())
    chunks.append(b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n')
    chunks.append(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
    return chunks


_SSE_100 = _make_sse_chunks(100)
_SSE_500 = _make_sse_chunks(500)


def _make_sse_tool_chunks(n_deltas: int) -> list[bytes]:
    chunks = [
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_t1","role":"assistant"}}\n\n',
        b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_sse_1","name":"Edit","input":{}}}\n\n',
    ]
    payload_str = json.dumps({"file_path": "app/service.py", "old_string": "pass", "new_string": _SAMPLE_CODE})
    step = max(1, len(payload_str) // n_deltas)
    for i in range(0, len(payload_str), step):
        part = payload_str[i : i + step]
        evt = {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": part},
        }
        chunks.append(f"event: content_block_delta\ndata: {json.dumps(evt)}\n\n".encode())
    chunks.append(b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n')
    chunks.append(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
    return chunks


_SSE_TOOL_200 = _make_sse_tool_chunks(200)


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for c in self._chunks:
            yield c


def _build_mock_upstream_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        mode = request.headers.get("x-bench-mode", "small")
        if mode == "small":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=_ANTHROPIC_SMALL_RESP,
            )
        if mode == "large":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=_ANTHROPIC_TOOL_RESP,
            )
        if mode == "sse100":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_ChunkStream(_SSE_100),
            )
        if mode == "sse500":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_ChunkStream(_SSE_500),
            )
        if mode == "sse_tool200":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_ChunkStream(_SSE_TOOL_200),
            )
        return httpx.Response(404, content=b"not found")

    return httpx.MockTransport(handler)


def _build_mock_ingest_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    return httpx.MockTransport(handler)


def _bench_sync(name: str, fn, inner_iters: int, runs: int = 7) -> dict:
    # Warmup
    for _ in range(max(2, inner_iters // 5)):
        fn()

    per_call_us: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        for _ in range(inner_iters):
            fn()
        dt = time.perf_counter() - t0
        per_call_us.append((dt / inner_iters) * 1_000_000)

    return {
        "name": name,
        "median_us": round(statistics.median(per_call_us), 2),
        "min_us": round(min(per_call_us), 2),
        "max_us": round(max(per_call_us), 2),
        "runs": runs,
        "inner_iters": inner_iters,
    }


async def _measure_http(
    runs: int = 7,
    batch_nonstream: int = 40,
    batch_stream: int = 20,
) -> list[dict]:
    upstream_transport = _build_mock_upstream_transport()
    ingest_transport = _build_mock_ingest_transport()

    # Pre-seed routing cache so per-request benchmark measures steady-state cache hit
    async with routing_cache._cache_lock:
        routing_cache._cache[("bench-ws", "anthropic")] = {
            "policy": {
                "id": "bench-policy",
                "workspaceId": "bench-ws",
                "provider": "anthropic",
                "enabled": True,
                "mappings": {
                    "simple": "claude-haiku-4-5-20251001",
                    "standard": "claude-sonnet-4-6",
                    "complex": "claude-opus-4-7",
                },
            },
            "fetched_at": time.monotonic() + 3600.0,
        }

    orig_ingest_client = ingest._ingest_http_client
    orig_proxy_client = getattr(proxy.app.state, "proxy_http_client", None)

    ingest._ingest_http_client = httpx.AsyncClient(transport=ingest_transport, timeout=10.0)
    proxy_upstream_client = httpx.AsyncClient(transport=upstream_transport, timeout=30.0)
    proxy.app.state.proxy_http_client = proxy_upstream_client

    direct_client = httpx.AsyncClient(transport=upstream_transport, base_url="https://api.anthropic.com")
    proxy_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy.app),
        base_url="http://proxy.local",
    )

    headers_base = {
        "anthropic-version": "2023-06-01",
        "x-api-key": "sk-ant-bench-secret-0123456789abcdef",
        "content-type": "application/json",
    }

    async def _drain_background_tasks():
        pending = list(proxy._background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _run_case(
        label: str,
        mode: str,
        req_body: bytes,
        batch: int,
        stream: bool,
    ) -> dict:
        hdrs = {**headers_base, "x-bench-mode": mode}

        async def _call_direct():
            if stream:
                async with direct_client.stream("POST", "/v1/messages", headers=hdrs, content=req_body) as r:
                    async for _ in r.aiter_bytes():
                        pass
            else:
                await direct_client.post("/v1/messages", headers=hdrs, content=req_body)

        async def _call_proxy():
            if stream:
                async with proxy_client.stream("POST", "/v1/messages", headers=hdrs, content=req_body) as r:
                    async for _ in r.aiter_bytes():
                        pass
            else:
                await proxy_client.post("/v1/messages", headers=hdrs, content=req_body)

        # Warmup
        for _ in range(5):
            await _call_direct()
            await _call_proxy()
        await _drain_background_tasks()

        direct_ms: list[float] = []
        proxy_ms: list[float] = []
        added_ms: list[float] = []
        rps_list: list[float] = []

        for _ in range(runs):
            t0 = time.perf_counter()
            for _ in range(batch):
                await _call_direct()
            d_dt = time.perf_counter() - t0

            t1 = time.perf_counter()
            for _ in range(batch):
                await _call_proxy()
            p_dt = time.perf_counter() - t1

            await _drain_background_tasks()

            d_per = (d_dt / batch) * 1000.0
            p_per = (p_dt / batch) * 1000.0
            direct_ms.append(d_per)
            proxy_ms.append(p_per)
            added_ms.append(max(0.0, p_per - d_per))
            rps_list.append(batch / p_dt)

        return {
            "name": label,
            "direct_median_ms": round(statistics.median(direct_ms), 3),
            "proxy_median_ms": round(statistics.median(proxy_ms), 3),
            "added_median_ms": round(statistics.median(added_ms), 3),
            "throughput_rps": round(statistics.median(rps_list), 1),
            "runs": runs,
            "batch": batch,
        }

    try:
        results = [
            await _run_case("nonstream_small_1kb", "small", _ANTHROPIC_SMALL_REQ, batch_nonstream, False),
            await _run_case("nonstream_large_10kb_tool", "large", _ANTHROPIC_LARGE_REQ, batch_nonstream, False),
            await _run_case("nonstream_tool_resolve", "small", _ANTHROPIC_TOOL_RESOLVE_REQ, batch_nonstream, False),
            await _run_case("stream_sse_100_chunks", "sse100", _ANTHROPIC_SMALL_REQ, batch_stream, True),
            await _run_case("stream_sse_500_chunks", "sse500", _ANTHROPIC_SMALL_REQ, batch_stream, True),
            await _run_case("stream_sse_tool_200_chunks", "sse_tool200", _ANTHROPIC_LARGE_REQ, batch_stream, True),
        ]
    finally:
        await _drain_background_tasks()
        await direct_client.aclose()
        await proxy_client.aclose()
        await proxy_upstream_client.aclose()
        await ingest._ingest_http_client.aclose()
        ingest._ingest_http_client = orig_ingest_client
        proxy.app.state.proxy_http_client = orig_proxy_client

    return results


def main() -> None:
    logging.disable(logging.INFO)
    req_dict_large = json.loads(_ANTHROPIC_LARGE_REQ)
    req_dict_no_tools = json.loads(_ANTHROPIC_LARGE_NO_TOOLS_REQ)
    req_dict_small = json.loads(_ANTHROPIC_SMALL_REQ)
    sample_headers = {
        "anthropic-version": "2023-06-01",
        "x-api-key": "sk-ant-bench-secret-0123456789abcdef",
        "content-type": "application/json",
    }

    micro = [
        _bench_sync(
            "detect_provider_from_inbound",
            lambda: proxy.detect_provider_from_inbound("/v1/messages", sample_headers),
            inner_iters=2000,
        ),
        _bench_sync(
            "classify_request_small",
            lambda: classifier.classify_request(req_dict_small),
            inner_iters=1000,
        ),
        _bench_sync(
            "classify_request_8kb_notools",
            lambda: classifier.classify_request(req_dict_no_tools),
            inner_iters=500,
        ),
        _bench_sync(
            "ingest_redact_10kb",
            lambda: ingest._redact(_SAMPLE_TEXT_WITH_SECRETS),
            inner_iters=200,
        ),
        _bench_sync(
            "ingest_compute_shingles_8kb",
            lambda: ingest._compute_shingles(_SAMPLE_CODE),
            inner_iters=50,
        ),
        _bench_sync(
            "ingest_build_commitments",
            lambda: ingest._build_commitments(
                inserted_text=_SAMPLE_CODE,
                prompt_messages=req_dict_large["messages"],
            ),
            inner_iters=200,
        ),
    ]

    http_results = asyncio.run(_measure_http())

    print("=== MICROBENCHMARKS (median of 7 runs) ===")
    for row in micro:
        print(
            f"{row['name']:32s}  median={row['median_us']:9.2f} us  "
            f"(min={row['min_us']:8.2f}, max={row['max_us']:8.2f})"
        )

    print("\n=== END-TO-END HTTP BENCHMARKS (median of 7 runs) ===")
    for row in http_results:
        print(
            f"{row['name']:28s}  direct={row['direct_median_ms']:7.3f} ms  "
            f"proxy={row['proxy_median_ms']:7.3f} ms  "
            f"added={row['added_median_ms']:7.3f} ms  "
            f"tput={row['throughput_rps']:7.1f} req/s"
        )

    out = {"micro": micro, "http": http_results}
    print("\nJSON_SUMMARY:" + json.dumps(out))


if __name__ == "__main__":
    main()
