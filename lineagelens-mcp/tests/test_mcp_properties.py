"""Property-based tests (Hypothesis) for lineagelens-mcp.

Covers:
  - Bug-fix history commits (d7068ed, c6692fd, 3be83d6)
  - API key Bearer auth precedence over JWT fallback
"""
import json
import re
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from hypothesis import given, settings, strategies as st

_UUID_CANONICAL_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


# ── Commit d7068ed: UUID validation before backend round-trips ────────────────

@given(
    u=st.uuids(),
    upper=st.booleans(),
    pad_left=st.text(alphabet=" \t\n", min_size=0, max_size=3),
    pad_right=st.text(alphabet=" \t\n", min_size=0, max_size=3),
)
def test_commit_d7068ed_validate_uuid_accepts_any_valid_uuid(
    mcp_mod, u: uuid.UUID, upper: bool, pad_left: str, pad_right: str
):
    raw = str(u).upper() if upper else str(u).lower()
    normalized = mcp_mod._validate_uuid(f"{pad_left}{raw}{pad_right}")
    assert normalized == str(u).lower()


@given(raw=st.text(min_size=0, max_size=64))
def test_commit_d7068ed_validate_uuid_rejects_non_uuids(mcp_mod, raw: str):
    cleaned = raw.strip().lower()
    if _UUID_CANONICAL_RE.match(cleaned):
        assert mcp_mod._validate_uuid(raw) == cleaned
    else:
        assert mcp_mod._validate_uuid(raw) is None


@pytest.mark.asyncio
@given(bad=st.text(min_size=1, max_size=40).filter(lambda s: not _UUID_CANONICAL_RE.match(s.strip().lower())))
@settings(max_examples=30)
async def test_commit_d7068ed_invalid_uuid_never_calls_backend(mcp_mod, bad: str):
    mock_req = AsyncMock()
    with patch.object(mcp_mod, "_req", new=mock_req):
        r1 = await mcp_mod.get_record(bad)
        r2 = await mcp_mod.explain_record(bad)
        assert mock_req.await_count == 0
        assert "invalid UUID" in r1
        assert "invalid UUID" in r2
        # get_incident_provenance treats empty/whitespace-only as "fetch latest incident"
        if bad.strip():
            r3 = await mcp_mod.get_incident_provenance(incident_uuid=bad)
            assert mock_req.await_count == 0
            assert "invalid UUID" in r3


# ── Commit d7068ed: non-JSON 2xx response handled gracefully ──────────────────

@pytest.mark.asyncio
@given(
    html_body=st.text(min_size=1, max_size=500).filter(
        lambda s: not _is_json(s)
    )
)
@settings(max_examples=25)
async def test_commit_d7068ed_non_json_2xx_surfaces_clear_error(mcp_mod, html_body: str):
    fake_resp = MagicMock()
    fake_resp.is_success = True
    fake_resp.status_code = 200
    fake_resp.text = html_body
    fake_resp.json.side_effect = ValueError("No JSON")

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=False)
    fake_client.request = AsyncMock(return_value=fake_resp)

    with (
        patch.object(mcp_mod, "_API_KEY", "llk_testkey123456"),
        patch.object(mcp_mod, "_BACKEND_URL_ENV", "http://backend:8787"),
        patch.object(mcp_mod, "BACKEND_URL", "http://backend:8787"),
        patch.object(httpx, "AsyncClient", return_value=fake_client),
    ):
        with pytest.raises(RuntimeError, match="non-JSON response"):
            await mcp_mod._req("GET", "/provenance/11111111-1111-1111-1111-111111111111")


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except Exception:
        return False


# ── Commit c6692fd: 403 Lite-gate vs auth error & list_workspaces shape ───────

@given(
    status_code=st.sampled_from([401, 403, 500, 503]),
    detail=st.text(min_size=0, max_size=120),
)
def test_commit_c6692fd_handle_status_error_property(mcp_mod, status_code: int, detail: str):
    out = mcp_mod._handle_status_error(status_code, detail, "http://localhost:8787")
    lower = detail.lower()
    if status_code == 403:
        if "lite" in lower or "not available" in lower or "upgrade" in lower:
            assert out == f"Error: {detail}"
        else:
            assert out == mcp_mod._AUTH_ERROR_MSG
    elif status_code == 401:
        assert out == mcp_mod._AUTH_ERROR_MSG
    elif status_code == 503 and "neo4j" in lower:
        assert out == mcp_mod._NEO4J_UNAVAILABLE_MSG
    else:
        assert out is None


@pytest.mark.asyncio
@given(
    workspaces=st.lists(
        st.fixed_dictionaries(
            {
                "workspaceId": st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=2, max_size=20),
                "username": st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=2, max_size=16),
                "role": st.sampled_from(["admin", "member"]),
                "accountCreatedAt": st.just("2026-06-01T10:00:00Z"),
            }
        ),
        min_size=1,
        max_size=5,
    )
)
@settings(max_examples=25)
async def test_commit_c6692fd_list_workspaces_matches_backend_shape(mcp_mod, workspaces):
    async def fake_req(method, path, **kwargs):
        return workspaces

    with patch.object(mcp_mod, "_req", new=fake_req):
        text = await mcp_mod.list_workspaces()

    for ws in workspaces:
        assert ws["workspaceId"] in text
        assert ws["username"] in text


# ── Commit 3be83d6: _pct fraction vs percentage formatting ────────────────────

@given(
    v=st.one_of(
        st.none(),
        st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        st.floats(min_value=1.0001, max_value=100.0, allow_nan=False, allow_infinity=False),
        st.text(min_size=1, max_size=12).filter(lambda s: not _is_float(s)),
    )
)
def test_commit_3be83d6_pct_formatting_property(mcp_mod, v):
    result = mcp_mod._pct(v)
    if v is None:
        assert result == "—"
    elif isinstance(v, float):
        expected = f"{(v * 100 if v <= 1 else v):.1f}%"
        assert result == expected
    else:
        assert result == str(v)


def _is_float(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


# ── API key Bearer auth precedence ────────────────────────────────────────────

@pytest.mark.asyncio
@given(
    api_key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=8, max_size=32).map(
        lambda s: f"llk_{s}"
    ),
    fallback_jwt=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789.", min_size=10, max_size=30),
    path=st.sampled_from(["/search", "/provenance/11111111-1111-1111-1111-111111111111", "/insights/dashboard", "/explain"]),
)
@settings(max_examples=20)
async def test_api_key_bearer_auth_precedence(mcp_mod, api_key: str, fallback_jwt: str, path: str):
    captured_headers = {}

    fake_resp = MagicMock()
    fake_resp.is_success = True
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"ok": True}

    async def fake_request(method, url, headers=None, **kwargs):
        captured_headers.update(headers or {})
        return fake_resp

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=False)
    fake_client.request = AsyncMock(side_effect=fake_request)

    with (
        patch.object(mcp_mod, "_API_KEY", api_key),
        patch.object(mcp_mod, "_STATIC_TOKEN", fallback_jwt),
        patch.object(mcp_mod, "_USERNAME", "user"),
        patch.object(mcp_mod, "_PASSWORD", "pass"),
        patch.object(mcp_mod, "_BACKEND_URL_ENV", "http://backend:8787"),
        patch.object(mcp_mod, "BACKEND_URL", "http://backend:8787"),
        patch.object(httpx, "AsyncClient", return_value=fake_client),
    ):
        res = await mcp_mod._req("POST", path, json={})

    assert res == {"ok": True}
    assert captured_headers.get("Authorization") == f"Bearer {api_key}"
    assert "X-API-Key" not in captured_headers
