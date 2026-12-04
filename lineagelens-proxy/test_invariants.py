"""Hypothesis property-based invariant tests for the LineageLens proxy."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, ".")

os.environ.setdefault("UPSTREAM_URL", "https://api.anthropic.com")
os.environ.setdefault("BACKEND_URL", "http://127.0.0.1:19998")
os.environ.setdefault("BACKEND_INGEST_TOKEN", "test-token")
os.environ.setdefault("PROXY_WORKSPACE_ID", "ws-invariants-test")

import httpx  # noqa: E402
from hypothesis import given, settings, strategies as st  # noqa: E402

import classifier  # noqa: E402
import config  # noqa: E402
import connect_tunnel  # noqa: E402
import ingest  # noqa: E402
import proxy  # noqa: E402
import routing_cache  # noqa: E402
from adapters import common as adapter_common  # noqa: E402


# ── 1. Redaction: never leaves matching secret & is idempotent ────────────────

_SECRET_SAMPLES = st.one_of(
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=16, max_size=32).map(lambda s: f"sk-{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=16, max_size=32).map(lambda s: f"sk-ant-{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=20, max_size=32).map(lambda s: f"AIza{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=10, max_size=24).map(lambda s: f"ya29.{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", min_size=20, max_size=30).map(lambda s: f"ghp_{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_", min_size=20, max_size=30).map(lambda s: f"github_pat_{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-", min_size=10, max_size=24).map(lambda s: f"xoxb-{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", min_size=16, max_size=16).map(lambda s: f"AKIA{s}"),
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~+/-", min_size=20, max_size=32).map(lambda s: f"Bearer {s}"),
    st.tuples(
        st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=10, max_size=16),
        st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=10, max_size=16),
        st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=10, max_size=16),
    ).map(lambda t: f"eyJ{t[0]}.{t[1]}.{t[2]}"),
    st.sampled_from([
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ]),
)


@given(
    prefix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n:=,'\"", max_size=40),
    secrets=st.lists(_SECRET_SAMPLES, min_size=0, max_size=4),
    suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n:=,'\"", max_size=40),
)
@settings(max_examples=80)
def test_invariant_redaction_strips_all_secrets_and_is_idempotent(prefix, secrets, suffix):
    raw = prefix + " ".join(secrets) + suffix
    once = ingest._redact(raw)
    twice = ingest._redact(once)
    assert twice == once
    for pat in config.REDACT_PATTERNS:
        assert pat.search(once) is None, f"Pattern {pat.pattern!r} still matched after redaction: {once!r}"


# ── 2. apply_patch DSL parse/apply round-trip ─────────────────────────────────

_SAFE_LINE = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _=():.,", min_size=1, max_size=40)
_SAFE_PATH = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_", min_size=2, max_size=20).map(lambda s: f"{s}.py")


@given(
    specs=st.lists(
        st.tuples(
            st.sampled_from(["add", "update", "delete"]),
            _SAFE_PATH,
            st.lists(_SAFE_LINE, min_size=1, max_size=6),
            st.lists(_SAFE_LINE, min_size=1, max_size=6),
            st.lists(_SAFE_LINE, min_size=0, max_size=4),
        ),
        min_size=1,
        max_size=4,
    )
)
@settings(max_examples=60)
def test_invariant_apply_patch_dsl_round_trip(specs):
    patch_lines = ["*** Begin Patch"]
    expected = []
    for verb, path, old_only, new_only, ctx in specs:
        if verb == "add":
            patch_lines.append(f"*** Add File: {path}")
            for ln in new_only:
                patch_lines.append(f"+{ln}")
            expected.append((verb, path, "", "\n".join(new_only)))
        elif verb == "delete":
            patch_lines.append(f"*** Delete File: {path}")
            for ln in old_only:
                patch_lines.append(f"-{ln}")
            expected.append((verb, path, "\n".join(old_only), ""))
        else:
            patch_lines.append(f"*** Update File: {path}")
            patch_lines.append("@@ -1,1 +1,1 @@")
            for ln in ctx:
                patch_lines.append(f" {ln}")
            for ln in old_only:
                patch_lines.append(f"-{ln}")
            for ln in new_only:
                patch_lines.append(f"+{ln}")
            expected.append((verb, path, "\n".join(ctx + old_only), "\n".join(ctx + new_only)))
    patch_lines.append("*** End Patch")

    parsed = proxy._parse_apply_patch_dsl("\n".join(patch_lines))
    assert len(parsed) == len(expected)
    for rec, (verb, path, exp_old, exp_new) in zip(parsed, expected):
        assert rec["verb"] == verb
        assert rec["file_path"] == path
        assert rec["old_string"] == exp_old
        assert rec["new_string"] == exp_new
        # Applying old->new transform on exp_old yields exp_new
        assert exp_old.replace(rec["old_string"], rec["new_string"], 1) == exp_new


# ── 3. Each tool call resolves to <= 1 terminal status at most once ───────────

@given(
    adapter=st.sampled_from(["anthropic", "codex", "gemini", "openai_chat"]),
    call_id=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=4, max_size=16),
    result_text=st.sampled_from([
        "Applied edit successfully",
        "User rejected edit",
        "Error: file not found",
        "Permission denied by user",
        "Command failed with exit code 1",
    ]),
    is_error=st.booleans(),
    repeat_count=st.integers(min_value=1, max_value=4),
)
@settings(max_examples=60, deadline=None)
def test_invariant_tool_call_resolves_at_most_once_with_terminal_status(
    adapter, call_id, result_text, is_error, repeat_count
):
    captured: list[tuple[str, str]] = []

    async def fake_ingest(edit, session_key, status, error_message, provider):
        captured.append((edit["tool_use_id"], status))

    async def run():
        orig_ingest = proxy._ingest_edit
        orig_ingest_client = ingest._ingest_http_client
        ingest._ingest_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True}))
        )
        proxy._ingest_edit = fake_ingest
        proxy._pending_edits.clear()
        sk = "sess_invariant"
        try:
            if adapter == "anthropic":
                tu = {"type": "tool_use", "id": call_id, "name": "Edit", "input": {"file_path": "f.py", "old_string": "a", "new_string": "b"}}
                await proxy._store_pending_edits(sk, [tu])
                res = {"type": "tool_result", "tool_use_id": call_id, "content": result_text, "is_error": is_error}
                for _ in range(repeat_count):
                    await proxy._resolve_pending_edits(sk, [res], "anthropic")
            elif adapter == "codex":
                patch_str = "*** Begin Patch\n*** Add File: f.py\n+b\n*** End Patch\n"
                fc = {"type": "function_call", "call_id": call_id, "name": "apply_patch", "arguments": json.dumps({"input": patch_str})}
                await proxy._store_codex_pending_edits(sk, [fc])
                out = {"type": "function_call_output", "call_id": call_id, "output": result_text}
                for _ in range(repeat_count):
                    await proxy._resolve_codex_pending_edits(sk, [out], "openai")
            elif adapter == "gemini":
                fc = {"id": call_id, "name": "write_file", "args": {"file_path": "f.py", "content": "b"}}
                await proxy._store_gemini_pending_edits(sk, [fc])
                fr = {"id": call_id, "name": "write_file", "response": {"output": result_text}}
                for _ in range(repeat_count):
                    await proxy._resolve_gemini_pending_edits(sk, [fr], "gemini")
            else:
                tc = {"id": call_id, "name": "write_file", "arguments": json.dumps({"path": "f.py", "content": "b"})}
                await proxy._store_openai_pending_edits(sk, [tc])
                res = {"tool_call_id": call_id, "content": result_text}
                for _ in range(repeat_count):
                    await proxy._resolve_openai_pending_edits(sk, [res], "openai")

            pending = list(proxy._background_tasks)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            assert len(captured) == 1
            assert captured[0][0] == call_id
            assert captured[0][1] in {"applied", "rejected", "errored"}
            assert (sk, call_id) not in proxy._pending_edits
        finally:
            await ingest._ingest_http_client.aclose()
            ingest._ingest_http_client = orig_ingest_client
            proxy._ingest_edit = orig_ingest
            proxy._pending_edits.clear()

    asyncio.run(run())


# ── 4. Pending-edit store never exceeds 5000 & TTL eviction works ─────────────

@given(
    batch_sizes=st.lists(st.integers(min_value=1, max_value=15), min_size=5, max_size=25),
)
@settings(max_examples=20)
def test_invariant_pending_edits_never_exceeds_max(batch_sizes):
    async def run():
        proxy._pending_edits.clear()
        # Pre-fill near the real 5000 cap (4990 entries) to test boundary overflow
        now = time.time()
        for i in range(adapter_common._PENDING_EDITS_MAX - 10):
            proxy._pending_edits[("prefill", f"id_{i}")] = [{"_proposed_at": now}]

        counter = 0
        for b in batch_sizes:
            items = [
                {
                    "type": "tool_use",
                    "id": f"batch_{counter + j}",
                    "name": "Edit",
                    "input": {"file_path": "f.py", "old_string": "a", "new_string": "b"},
                }
                for j in range(b)
            ]
            counter += b
            await proxy._store_pending_edits("sess_cap", items)
            assert len(proxy._pending_edits) <= adapter_common._PENDING_EDITS_MAX
            assert len(proxy._pending_edits) <= 5000

        proxy._pending_edits.clear()

    asyncio.run(run())


@given(
    ages=st.lists(st.integers(min_value=0, max_value=7200), min_size=1, max_size=30),
)
@settings(max_examples=40)
def test_invariant_pending_edits_ttl_eviction(ages):
    async def run():
        proxy._pending_edits.clear()
        now = 1_000_000.0
        for idx, age in enumerate(ages):
            proxy._pending_edits[("s", f"k_{idx}")] = [{"_proposed_at": now - age}]

        evicted = await adapter_common._evict_expired_pending_edits(now=now)
        expected_expired = sum(1 for a in ages if a > adapter_common._PENDING_EDITS_TTL_SECONDS)
        assert evicted == expected_expired
        for edits in proxy._pending_edits.values():
            assert (now - edits[0]["_proposed_at"]) <= adapter_common._PENDING_EDITS_TTL_SECONDS
        proxy._pending_edits.clear()

    asyncio.run(run())


# ── 5. session_key deterministic and never contains raw auth ──────────────────

@given(
    system=st.text(max_size=200),
    auth_token=st.text(
        alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.",
        min_size=17,
        max_size=48,
    ),
)
@settings(max_examples=50)
def test_invariant_session_key_deterministic_and_no_raw_auth(system, auth_token):
    hdrs = {"authorization": f"Bearer {auth_token}", "x-goog-api-key": auth_token}
    pairs = [
        (proxy._session_key, {"system": system}),
        (proxy._codex_session_key, {"instructions": system}),
        (proxy._gemini_session_key, {"systemInstruction": {"parts": [{"text": system}]}}),
        (proxy._openai_chat_session_key, {"messages": [{"role": "system", "content": system}]}),
    ]
    for fn, body in pairs:
        k1 = fn(body, hdrs)
        k2 = fn(body, hdrs)
        assert k1 == k2
        assert len(k1) == 16
        assert all(c in "0123456789abcdef" for c in k1)
        assert auth_token not in k1


# ── 6. CONNECT guard rejects non-allowlisted hosts/ports & all internal IP forms ─

@given(
    ip_variant=st.one_of(
        # IPv4-mapped IPv6
        st.sampled_from(["::ffff:127.0.0.1", "[::ffff:127.0.0.1]", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::ffff:192.168.1.5", "::ffff:0.0.0.0"]),
        # Decimal integer IPv4 (127.0.0.1 = 2130706433, 10.0.0.1 = 167772161, 169.254.169.254 = 2852039166)
        st.sampled_from(["2130706433", "167772161", "2852039166", "3232235777"]),
        # Octal / hex / shorthand IPv4
        st.sampled_from(["0177.0.0.1", "0177.0000.0000.0001", "0x7f.0.0.1", "0x7f000001", "127.1", "10.1"]),
        # Bracketed IPv6 internal
        st.sampled_from(["[::1]", "[::]", "[fe80::1]", "[fc00::1]", "[fd12::1]"]),
    ),
    port=st.integers(min_value=1, max_value=65535),
)
@settings(max_examples=50)
def test_invariant_connect_guard_rejects_all_ip_obfuscations(ip_variant, port):
    async def run():
        assert await connect_tunnel._resolve_and_validate_host(ip_variant) is None
        reader = asyncio.StreamReader()
        reader.feed_data(f"CONNECT {ip_variant}:{port} HTTP/1.1\r\n\r\n".encode())
        reader.feed_eof()
        chunks: list[bytes] = []

        class _W:
            def write(self, d: bytes) -> None:
                chunks.append(d)

            async def drain(self) -> None:
                pass

        res = await connect_tunnel._parse_connect_request(reader, _W())
        assert res is None
        assert b"403 Forbidden" in b"".join(chunks)

    asyncio.run(run())


# ── 7. Classifier is total and deterministic ──────────────────────────────────

_JSON_LIKE = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=40)),
    lambda children: st.one_of(
        st.lists(children, max_size=5),
        st.dictionaries(st.text(max_size=15), children, max_size=6),
    ),
    max_leaves=20,
)


@given(body=_JSON_LIKE)
@settings(max_examples=100)
def test_invariant_classifier_total_and_deterministic(body):
    r1 = classifier.classify_request(body)
    r2 = classifier.classify_request(body)
    assert r1 == r2
    assert r1 in {"simple", "standard", "complex"}


# ── 8. SSE passthrough is byte-identical to upstream ──────────────────────────

@given(
    chunks=st.lists(st.binary(min_size=1, max_size=256), min_size=1, max_size=25),
    status_code=st.sampled_from([200, 200, 200, 400, 500]),
)
@settings(max_examples=40, deadline=None)
def test_invariant_sse_passthrough_byte_identical(chunks, status_code):
    expected = b"".join(chunks)

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for c in chunks:
                yield c

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            headers={"content-type": "text/event-stream"},
            stream=_Stream(),
        )

    async def noop_ingest(*_a, **_kw):
        pass

    async def run():
        orig_ingest = proxy._ingest
        orig_client = getattr(proxy.app.state, "proxy_http_client", None)
        routing_cache._cache[(proxy.WORKSPACE_ID, "anthropic")] = {
            "policy": {"enabled": False},
            "fetched_at": time.monotonic() + 3600.0,
        }
        proxy._ingest = noop_ingest
        proxy.app.state.proxy_http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=proxy.app),
                base_url="http://proxy.local",
            ) as client:
                async with client.stream(
                    "POST",
                    "/v1/messages",
                    headers={"anthropic-version": "2023-06-01"},
                    json={"model": "claude-sonnet-4-6", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                ) as resp:
                    assert resp.status_code == status_code
                    actual = await resp.aread()
                    assert actual == expected
        finally:
            await proxy.app.state.proxy_http_client.aclose()
            proxy.app.state.proxy_http_client = orig_client
            proxy._ingest = orig_ingest
            routing_cache._cache.pop((proxy.WORKSPACE_ID, "anthropic"), None)

    asyncio.run(run())
