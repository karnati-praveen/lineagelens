"""Regression tests for confirmed proxy bugs (3a, 3b, 3c, 3d)."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")

os.environ.setdefault("UPSTREAM_URL", "https://api.anthropic.com")
os.environ.setdefault("BACKEND_URL", "http://127.0.0.1:19998")
os.environ.setdefault("BACKEND_INGEST_TOKEN", "test-token")
os.environ.setdefault("PROXY_WORKSPACE_ID", "ws-bugfix-test")

import httpx  # noqa: E402
import pytest  # noqa: E402

import config  # noqa: E402
import connect_tunnel  # noqa: E402
import ingest  # noqa: E402
import proxy  # noqa: E402
import routing_cache  # noqa: E402

_PROXY_DIR = Path(__file__).resolve().parent


# ── Bug 3a: Dockerfile preserves adapters/ package directory ───────────────────

def test_dockerfile_copies_adapters_into_adapters_dir():
    dockerfile = (_PROXY_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"COPY\s+.*adapters/\s+\./adapters/", dockerfile), (
        "Dockerfile must copy adapters/ to ./adapters/ so `from adapters.common import ...` works"
    )
    # Ensure adapters/ is not flattened into ./ alongside top-level modules
    for line in dockerfile.splitlines():
        if line.strip().startswith("COPY") and "adapters/" in line:
            assert line.rstrip().endswith("./adapters/"), (
                f"COPY line must target ./adapters/, got: {line!r}"
            )


# ── Bug 3b: config.py native default 127.0.0.1, Dockerfile ENV PROXY_HOST=0.0.0.0 ─

def test_config_native_default_is_loopback(monkeypatch):
    monkeypatch.delenv("PROXY_HOST", raising=False)
    reloaded = importlib.reload(config)
    try:
        assert reloaded.PROXY_HOST == "127.0.0.1"
    finally:
        importlib.reload(config)


def test_dockerfile_sets_container_proxy_host_and_relay_guard_preserved(monkeypatch):
    dockerfile = (_PROXY_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "ENV PROXY_HOST=0.0.0.0" in dockerfile

    # Container non-loopback bind without PROXY_CONNECT_TOKEN must still fail closed.
    monkeypatch.setattr(connect_tunnel, "PROXY_HOST", "0.0.0.0")
    monkeypatch.setattr(connect_tunnel, "PROXY_CONNECT_TOKEN", "")
    with pytest.raises(SystemExit):
        connect_tunnel._assert_not_open_relay()

    monkeypatch.setattr(connect_tunnel, "PROXY_CONNECT_TOKEN", "container-secret-token")
    connect_tunnel._assert_not_open_relay()


# ── Bug 3c: x-goog-api-key header matches Gemini provider ────────────────────

@pytest.mark.parametrize(
    "headers,expected",
    [
        ({"x-goog-api-key": "AIzaSyTestKey1234567890"}, "gemini"),
        ({"X-Goog-Api-Key": "AIzaSyTestKey1234567890"}, "gemini"),
        ({"x-goog-user-project": "my-gcp-project"}, "gemini"),
        ({"x-goog": "legacy"}, "gemini"),
        ({"x-google-unrelated": "1"}, "unknown"),
    ],
)
def test_detect_provider_x_goog_headers(headers, expected):
    assert proxy.detect_provider_from_inbound("/custom/endpoint", headers) == expected


# ── Bug 3d: provenance modelName & original/routed models on dynamic routing ─

def test_routed_model_recorded_in_provenance_for_tool_edit():
    async def run():
        upstream_requests: list[dict] = []
        ingest_payloads: list[dict] = []

        def upstream_handler(request: httpx.Request) -> httpx.Response:
            body_json = json.loads(request.content)
            upstream_requests.append(body_json)
            if len(upstream_requests) == 1:
                return httpx.Response(
                    200,
                    json={
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": body_json["model"],
                        "content": [{
                            "type": "tool_use",
                            "id": "toolu_route_1",
                            "name": "Edit",
                            "input": {
                                "file_path": "app.py",
                                "old_string": "x = 1",
                                "new_string": "x = 2",
                            },
                        }],
                        "usage": {"input_tokens": 100, "output_tokens": 50},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "msg_2",
                    "type": "message",
                    "role": "assistant",
                    "model": body_json["model"],
                    "content": [{"type": "text", "text": "Done."}],
                    "usage": {"input_tokens": 50, "output_tokens": 10},
                },
            )

        def ingest_handler(request: httpx.Request) -> httpx.Response:
            ingest_payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

        async with routing_cache._cache_lock:
            routing_cache._cache[(proxy.WORKSPACE_ID, "anthropic")] = {
                "policy": {
                    "id": "pol-route-1",
                    "workspaceId": proxy.WORKSPACE_ID,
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

        orig_proxy_client = getattr(proxy.app.state, "proxy_http_client", None)
        orig_ingest_client = ingest._ingest_http_client
        orig_token = ingest.INGEST_TOKEN
        ingest.INGEST_TOKEN = "test-token"
        proxy._pending_edits.clear()

        proxy.app.state.proxy_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler)
        )
        ingest._ingest_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(ingest_handler)
        )

        hdrs = {
            "anthropic-version": "2023-06-01",
            "x-api-key": "sk-ant-test-key-0123456789",
            "content-type": "application/json",
        }

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=proxy.app),
                base_url="http://proxy.local",
            ) as client:
                # Turn 1: simple prompt (no tools) -> routed opus -> haiku, returns tool_use
                r1 = await client.post(
                    "/v1/messages",
                    headers=hdrs,
                    json={
                        "model": "claude-opus-4-7",
                        "system": "Be helpful.",
                        "messages": [{"role": "user", "content": "Edit app.py"}],
                        "max_tokens": 128,
                    },
                )
                assert r1.status_code == 200
                assert upstream_requests[0]["model"] == "claude-haiku-4-5-20251001"

                # Turn 2: client sends tool_result resolving the edit
                r2 = await client.post(
                    "/v1/messages",
                    headers=hdrs,
                    json={
                        "model": "claude-opus-4-7",
                        "system": "Be helpful.",
                        "messages": [
                            {"role": "user", "content": "Edit app.py"},
                            {
                                "role": "user",
                                "content": [{
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_route_1",
                                    "content": "Applied",
                                    "is_error": False,
                                }],
                            },
                        ],
                        "max_tokens": 128,
                    },
                )
                assert r2.status_code == 200

            pending = list(proxy._background_tasks)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            edit_ingests = [p for p in ingest_payloads if p.get("filePath") == "app.py"]
            assert len(edit_ingests) == 1
            rec = edit_ingests[0]
            assert rec["provenance"]["modelName"] == "claude-haiku-4-5-20251001"
            assert rec["provenance"]["originalModel"] == "claude-opus-4-7"
            assert rec["provenance"]["routedModel"] == "claude-haiku-4-5-20251001"
            assert rec["routing"]["originalModel"] == "claude-opus-4-7"
            assert rec["routing"]["routedModel"] == "claude-haiku-4-5-20251001"

            # Turn 2 has a tool_result block with no text -> classified "standard" -> routed to sonnet
            text_ingests = [p for p in ingest_payloads if p.get("insertedText") == "Done."]
            assert len(text_ingests) == 1
            assert text_ingests[0]["provenance"]["modelName"] == "claude-sonnet-4-6"
            assert text_ingests[0]["provenance"]["originalModel"] == "claude-opus-4-7"
            assert text_ingests[0]["provenance"]["routedModel"] == "claude-sonnet-4-6"
        finally:
            await proxy.app.state.proxy_http_client.aclose()
            await ingest._ingest_http_client.aclose()
            proxy.app.state.proxy_http_client = orig_proxy_client
            ingest._ingest_http_client = orig_ingest_client
            ingest.INGEST_TOKEN = orig_token
            routing_cache._cache.pop((proxy.WORKSPACE_ID, "anthropic"), None)
            proxy._pending_edits.clear()

    asyncio.run(run())
