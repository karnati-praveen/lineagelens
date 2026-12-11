"""Hypothesis property tests derived from historical proxy bug/security commits.

Each test function is named after the git commit hash whose fix it pins, so a
regression of any historically fixed bug fails immediately on generated inputs.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import ipaddress
import json
import os
import socket
import sys
from unittest.mock import patch

sys.path.insert(0, ".")

os.environ.setdefault("UPSTREAM_URL", "https://api.anthropic.com")
os.environ.setdefault("BACKEND_URL", "http://127.0.0.1:19998")
os.environ.setdefault("BACKEND_INGEST_TOKEN", "test-token")
os.environ.setdefault("PROXY_WORKSPACE_ID", "ws-bughist-test")

import httpx  # noqa: E402
from hypothesis import HealthCheck, given, settings, strategies as st  # noqa: E402

import config  # noqa: E402
import connect_tunnel  # noqa: E402
import ingest  # noqa: E402
import pricing  # noqa: E402
import proxy  # noqa: E402


class _FakeWriter:
    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        pass


def _make_reader(payload: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    return reader


# ── 10c9b47: IPv6 bracketed-literal / scope-ID / multicast / reserved bypass ─

_INTERNAL_IPV6_BASES = st.one_of(
    st.just("::1"),
    st.just("::"),
    st.builds(lambda a, b: f"fc{a:02x}:{b:04x}::1", st.integers(0, 1), st.integers(0, 0xFFFF)),
    st.builds(lambda b: f"fe80::{b:04x}", st.integers(1, 0xFFFF)),
    st.builds(lambda b: f"ff02::{b:04x}", st.integers(1, 0xFFFF)),
    st.sampled_from(["127.0.0.1", "10.0.0.1", "169.254.169.254", "192.168.1.1", "0.0.0.0"]).map(
        lambda v4: f"::ffff:{v4}"
    ),
)


@given(
    ip=_INTERNAL_IPV6_BASES,
    bracket=st.booleans(),
    scope=st.one_of(st.just(""), st.sampled_from(["%eth0", "%en0", "%lo0"])),
    upper=st.booleans(),
)
@settings(max_examples=60)
def test_10c9b47_ipv6_bracketed_internal_literals_blocked(ip, bracket, scope, upper):
    host = f"{ip}{scope}"
    if upper:
        host = host.upper()
    if bracket:
        host = f"[{host}]"
    assert asyncio.run(connect_tunnel._resolve_and_validate_host(host)) is None


# ── 2805678: CONNECT non-LLM host/port block & unknown-provider fail-closed ───

@given(
    host=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789.-", min_size=1, max_size=30).filter(
        lambda h: h.lower() not in config._KNOWN_LLM_DOMAINS
    ),
    port=st.integers(min_value=1, max_value=65535),
)
@settings(max_examples=50)
def test_2805678_connect_rejects_non_allowlisted_host(host, port):
    async def run():
        reader = _make_reader(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        writer = _FakeWriter()
        res = await connect_tunnel._parse_connect_request(reader, writer)
        assert res is None
        assert b"403 Forbidden" in bytes(writer.buf)

    asyncio.run(run())


@given(
    host=st.sampled_from(sorted(config._KNOWN_LLM_DOMAINS)),
    port=st.integers(min_value=1, max_value=65535).filter(lambda p: p != 443),
)
@settings(max_examples=30)
def test_2805678_connect_rejects_non_443_port(host, port):
    async def run():
        reader = _make_reader(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        writer = _FakeWriter()
        res = await connect_tunnel._parse_connect_request(reader, writer)
        assert res is None
        assert b"403 Forbidden" in bytes(writer.buf)

    asyncio.run(run())


@given(
    path=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-", min_size=1, max_size=24).filter(
        lambda p: not any(
            kw in p.lower()
            for kw in ("messages", "chat/completions", "responses", "embeddings", "completions", "v1beta", "gemini", "generatecontent")
        )
    ),
    secret=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=8, max_size=32),
)
@settings(max_examples=30, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_2805678_unknown_provider_fails_closed_no_upstream_call(path, secret):
    called = False

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="unexpected")

    async def run():
        orig = getattr(proxy.app.state, "proxy_http_client", None)
        proxy.app.state.proxy_http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=proxy.app),
                base_url="http://proxy.local",
            ) as client:
                resp = await client.post(
                    "/" + path.lstrip("/"),
                    headers={"authorization": f"Bearer {secret}", "x-api-key": secret},
                    content=b"{}",
                )
                assert resp.status_code == 400
                assert not called
        finally:
            await proxy.app.state.proxy_http_client.aclose()
            proxy.app.state.proxy_http_client = orig

    asyncio.run(run())


# ── d775613: CONNECT Proxy-Authorization Bearer token enforcement ─────────────

@given(
    expected_tok=st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=8, max_size=32),
    supplied_tok=st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=0, max_size=32),
)
@settings(max_examples=40)
def test_d775613_connect_token_required(expected_tok, supplied_tok):
    if supplied_tok == expected_tok:
        return

    async def run():
        orig = connect_tunnel.PROXY_CONNECT_TOKEN
        connect_tunnel.PROXY_CONNECT_TOKEN = expected_tok
        try:
            hdr = f"Proxy-Authorization: Bearer {supplied_tok}\r\n" if supplied_tok else ""
            raw = f"CONNECT api.openai.com:443 HTTP/1.1\r\n{hdr}\r\n".encode()
            reader = _make_reader(raw)
            writer = _FakeWriter()
            res = await connect_tunnel._parse_connect_request(reader, writer)
            assert res is None
            assert b"407 Proxy Authentication Required" in bytes(writer.buf)
        finally:
            connect_tunnel.PROXY_CONNECT_TOKEN = orig

    asyncio.run(run())


# ── d7068ed: MITM upstream TLS verifies hostname via server_hostname=host ─────

@given(
    host=st.sampled_from(sorted(config._KNOWN_LLM_DOMAINS)),
    ip=st.builds(lambda a, b: f"93.184.{a}.{b}", st.integers(1, 250), st.integers(1, 250)),
)
@settings(max_examples=20)
def test_d7068ed_mitm_upstream_passes_server_hostname(host, ip):
    seen_kwargs: list[dict] = []

    async def fake_open_connection(addr, port, **kwargs):
        seen_kwargs.append({"addr": addr, "port": port, **kwargs})
        return object(), object()

    async def run():
        orig_cert, orig_key = connect_tunnel.PROXY_CA_CERT_PATH, connect_tunnel.PROXY_CA_KEY_PATH
        connect_tunnel.PROXY_CA_CERT_PATH = "/tmp/ca.pem"
        connect_tunnel.PROXY_CA_KEY_PATH = "/tmp/ca.key"
        writer = _FakeWriter()
        try:
            with patch("asyncio.open_connection", side_effect=fake_open_connection):
                res = await connect_tunnel._connect_to_upstream(host, ip, 443, writer)
                assert res is not None
                assert seen_kwargs[0]["addr"] == ip
                assert seen_kwargs[0]["server_hostname"] == host
                assert seen_kwargs[0]["ssl"] is not None
        finally:
            connect_tunnel.PROXY_CA_CERT_PATH = orig_cert
            connect_tunnel.PROXY_CA_KEY_PATH = orig_key

    asyncio.run(run())


# ── 4f20fff: invalid PROXY_REDACT_PATTERNS does not crash config load ─────────

@given(
    bad_pat=st.sampled_from(["[unclosed", "(unclosed", "*leading_star", "(?P<bad", "[z-a]"]),
    extra=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=0, max_size=8),
)
@settings(max_examples=20)
def test_4f20fff_invalid_redact_pattern_ignored_safely(bad_pat, extra):
    orig = os.environ.get("PROXY_REDACT_PATTERNS")
    os.environ["PROXY_REDACT_PATTERNS"] = f"{bad_pat}{extra},sk-valid_[0-9]{{4}}"
    try:
        reloaded = importlib.reload(config)
        assert len(reloaded.REDACT_PATTERNS) >= len(reloaded._DEFAULT_REDACT_PATTERN_STRINGS)
    finally:
        if orig is None:
            os.environ.pop("PROXY_REDACT_PATTERNS", None)
        else:
            os.environ["PROXY_REDACT_PATTERNS"] = orig
        importlib.reload(config)


# ── 669f894: apply_patch DSL handles CRLF without leaving trailing \r ─────────

@given(
    path=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_.", min_size=3, max_size=24),
    lines=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _=()", min_size=1, max_size=30), min_size=1, max_size=8),
)
@settings(max_examples=50)
def test_669f894_apply_patch_crlf_strips_cr(path, lines):
    body = "\r\n".join(f"+{ln}" for ln in lines)
    patch_crlf = f"*** Begin Patch\r\n*** Add File: {path}\r\n{body}\r\n*** End Patch\r\n"
    patch_lf = patch_crlf.replace("\r\n", "\n")
    edits_crlf = proxy._parse_apply_patch_dsl(patch_crlf)
    edits_lf = proxy._parse_apply_patch_dsl(patch_lf)
    assert edits_crlf == edits_lf
    assert edits_crlf[0]["file_path"] == path
    assert "\r" not in edits_crlf[0]["new_string"]


# ── 116c4e9: streaming buffer overflow skips capture without dropping client bytes ─

@given(
    chunks=st.lists(st.binary(min_size=1, max_size=128), min_size=2, max_size=20),
)
@settings(max_examples=30, deadline=None)
def test_116c4e9_streaming_overflow_skips_capture_and_streams_all(chunks):
    total = sum(len(c) for c in chunks)
    cap = max(1, total - 1)
    ingested: list[str] = []

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for c in chunks:
                yield c

    def upstream_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream())

    async def fake_ingest(text, *_a, **_kw):
        ingested.append(text)

    async def run():
        orig_max = proxy.MAX_BODY_BYTES
        orig_resp_max = proxy.MAX_RESPONSE_BODY_BYTES
        orig_ingest = proxy._ingest
        proxy.MAX_BODY_BYTES = cap
        proxy.MAX_RESPONSE_BODY_BYTES = cap * 10
        proxy._ingest = fake_ingest
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler))
        try:
            resp = await proxy._handle_streaming(
                "POST", "https://api.anthropic.com/v1/messages", {}, b"{}", "v1/messages",
                provider="anthropic", http_client=client,
            )
            parts = []
            async for chunk in resp.body_iterator:
                parts.append(chunk if isinstance(chunk, bytes) else chunk.encode())
            assert b"".join(parts) == b"".join(chunks)
            await asyncio.sleep(0.01)
            assert ingested == []
        finally:
            await client.aclose()
            proxy.MAX_BODY_BYTES = orig_max
            proxy.MAX_RESPONSE_BODY_BYTES = orig_resp_max
            proxy._ingest = orig_ingest

    asyncio.run(run())


# ── 37691ff: hop-by-hop headers dropped & 502 never leaks exception details ───

@given(
    hdr_name=st.sampled_from([
        "Host", "CONTENT-LENGTH", "Transfer-Encoding", "Connection",
        "Keep-Alive", "Proxy-Authenticate", "Proxy-Authorization", "TE", "Trailers", "Upgrade",
    ]),
    secret_exc=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=8, max_size=24),
)
@settings(max_examples=30)
def test_37691ff_hop_by_hop_dropped_and_502_opaque(hdr_name, secret_exc):
    fwd = proxy._fwd_headers({hdr_name: "bad", "X-Custom": "ok"})
    assert hdr_name not in fwd
    assert fwd["X-Custom"] == "ok"

    def fail_handler(_req: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"INTERNAL_SECRET_{secret_exc}")

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(fail_handler))
        try:
            resp = await proxy._handle_non_streaming(
                "POST", "https://api.anthropic.com/v1/messages", {}, b"{}", "v1/messages",
                http_client=client,
            )
            assert resp.status_code == 502
            assert resp.body == b"Bad gateway"
            assert secret_exc.encode() not in resp.body
        finally:
            await client.aclose()

    asyncio.run(run())


# ── 1328486: _host_cert_cache bounded by _HOST_CERT_CACHE_MAX ─────────────────

@given(
    hosts=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=12).map(lambda s: f"{s}.example.com"),
        min_size=6,
        max_size=12,
    )
)
@settings(max_examples=10, deadline=None)
def test_1328486_host_cert_cache_bounded(hosts):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    import datetime as dt
    import tempfile

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TestCA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(subj)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    with tempfile.NamedTemporaryFile(suffix=".pem", delete=False) as cf, \
         tempfile.NamedTemporaryFile(suffix=".pem", delete=False) as kf:
        cf.write(ca_cert.public_bytes(serialization.Encoding.PEM))
        kf.write(ca_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
        cpath, kpath = cf.name, kf.name

    orig_c, orig_k = connect_tunnel.PROXY_CA_CERT_PATH, connect_tunnel.PROXY_CA_KEY_PATH
    orig_max = connect_tunnel._HOST_CERT_CACHE_MAX
    connect_tunnel.PROXY_CA_CERT_PATH = cpath
    connect_tunnel.PROXY_CA_KEY_PATH = kpath
    connect_tunnel._HOST_CERT_CACHE_MAX = 4
    connect_tunnel._host_cert_cache.clear()
    try:
        for h in hosts:
            connect_tunnel._generate_host_cert(h)
            assert len(connect_tunnel._host_cert_cache) <= 4
    finally:
        connect_tunnel._host_cert_cache.clear()
        connect_tunnel._HOST_CERT_CACHE_MAX = orig_max
        connect_tunnel.PROXY_CA_CERT_PATH = orig_c
        connect_tunnel.PROXY_CA_KEY_PATH = orig_k
        os.unlink(cpath)
        os.unlink(kpath)


# ── 894241d & 078ad7f: 4xx/5xx skip capture, compat hosts, _extract_code ──────

@given(
    status_code=st.integers(min_value=400, max_value=599),
    host=st.sampled_from(["api.together.xyz", "api.groq.com", "api.fireworks.ai", "api.mistral.ai", "my.openai.azure.com"]),
)
@settings(max_examples=25)
def test_894241d_078ad7f_error_status_skips_capture_and_compat_hosts(status_code, host):
    assert proxy.detect_provider_and_format(f"https://{host}/v1/chat/completions", {}) == "openai"

    ingested: list[str] = []

    def err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "upstream failure"})

    async def fake_ingest(text, *_a, **_kw):
        ingested.append(text)

    async def run():
        orig_ingest = proxy._ingest
        proxy._ingest = fake_ingest
        client = httpx.AsyncClient(transport=httpx.MockTransport(err_handler))
        try:
            resp = await proxy._handle_non_streaming(
                "POST", "https://api.openai.com/v1/chat/completions", {}, b"{}", "v1/chat/completions",
                provider="openai", http_client=client,
            )
            assert resp.status_code == status_code
            await asyncio.sleep(0.01)
            assert ingested == []
        finally:
            await client.aclose()
            proxy._ingest = orig_ingest

    asyncio.run(run())


@given(
    lang=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=10),
    code=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _=()\n", min_size=1, max_size=40).filter(lambda s: s.strip()),
)
@settings(max_examples=30)
def test_078ad7f_extract_code_strips_fence_language_tag(lang, code):
    md = f"Here is code:\n```{lang}\n{code}\n```\n"
    extracted = ingest._extract_code(md)
    assert extracted == code.strip()


# ── 3a995fc: SHA-256 commitments & 64-bit shingles ────────────────────────────

@given(
    text=st.text(min_size=1, max_size=200),
    msgs=st.lists(st.fixed_dictionaries({"role": st.sampled_from(["user", "assistant"]), "content": st.text(max_size=50)}), max_size=5),
)
@settings(max_examples=40)
def test_3a995fc_commitments_and_64bit_shingles(text, msgs):
    c = ingest._build_commitments(inserted_text=text, prompt_messages=msgs)
    assert c["insertedTextSha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert c["promptSha256"] == hashlib.sha256(json.dumps(msgs, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    shingles = ingest._compute_shingles(text)
    for h in shingles:
        assert 0 <= h < (1 << 64)


# ── 3be83d6: estimate_savings non-negative ────────────────────────────────────

@given(
    m1=st.sampled_from(["claude-opus-4-7", "claude-haiku-4-5", "gpt-4o", "gpt-4o-mini", "unknown-model"]),
    m2=st.sampled_from(["claude-opus-4-7", "claude-haiku-4-5", "gpt-4o", "gpt-4o-mini", "unknown-model"]),
    in_tok=st.integers(min_value=0, max_value=1_000_000),
    out_tok=st.integers(min_value=0, max_value=1_000_000),
)
@settings(max_examples=50)
def test_3be83d6_estimate_savings_non_negative(m1, m2, in_tok, out_tok):
    s = pricing.estimate_savings(m1, m2, in_tok, out_tok)
    assert s >= 0.0


# ── e213604: prompt context preserves model, system, messages ─────────────────

@given(
    model=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-.", min_size=1, max_size=30),
    system=st.text(min_size=0, max_size=80),
    user_msg=st.text(min_size=1, max_size=80),
)
@settings(max_examples=40)
def test_e213604_prompt_context_preserves_fields(model, system, user_msg):
    ctx_anth = proxy._extract_anthropic_prompt_context({
        "model": model,
        "system": system,
        "messages": [{"role": "user", "content": user_msg}],
    })
    assert ctx_anth["model"] == model
    assert ctx_anth["system"] == system
    assert ctx_anth["messages"] == [{"role": "user", "content": user_msg}]

    ctx_gem = proxy._extract_gemini_prompt_context(
        {"systemInstruction": {"parts": [{"text": system}]}, "contents": [{"role": "user", "parts": [{"text": user_msg}]}]},
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
    )
    assert ctx_gem["model"] == model
    assert ctx_gem["system"] == (system if system else "")
