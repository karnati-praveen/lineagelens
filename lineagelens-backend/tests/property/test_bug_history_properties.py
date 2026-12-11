"""Property-based regression tests named after bug-history commits in lineagelens-backend.

Selected from:
  git log --format='%h %s' -i -E --grep='fix|bug|security|vuln|repair|correct|bypass|race' -- lineagelens-backend
"""
from __future__ import annotations

import asyncio
import ipaddress
import uuid as uuid_pkg
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException
from hypothesis import HealthCheck, given, settings as hyp_settings, strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes.export import _trace_confidence, _trace_tool_names
from app.api.routes.policies import get_routing_policies_internal
from app.api.routes.search import _escape_like
from app.api.routes.webhooks import _ip_is_blocked, _validate_webhook_url_no_ssrf
from app.core.config import Settings
from app.core.rate_limit import effective_client_ip
from app.core.security import AuthError, decode_token
from app.db.base import Base
from app.db.models import HumanReviewAttestation, UserAccount
from app.schemas.agent_trace import (
    AgentTraceContributor,
    AgentTraceConversation,
    AgentTraceDocument,
    AgentTraceFile,
    AgentTraceRange,
    AgentTraceTool,
)
from app.schemas.provenance import SearchRequest
from app.services.indemnity_service import _get_review_status
from app.services.provenance_service import build_workspace_record_filters
from app.services.risk_service import RISK_LEVEL_FLOORS, RISK_LEVEL_RANGES, risk_level_for_score
from app.services.team_service import ensure_seat_available


def _make_settings(**overrides) -> Settings:
    base = {
        "APP_ENV": "test",
        "BACKEND_MODE": "team",
        "NEO4J_ENABLED": "false",
        "VECTOR_SEARCH_ENABLED": "false",
        "LINEAGE_STRICT_MODE": "false",
        "BACKEND_CORS_ORIGINS": "http://localhost:3000",
        "JWT_SECRET_KEY": "prop-jwt-secret-key-abcdefghijklmnopqrstuvwxyz0123456789",
        "JWT_REFRESH_SECRET_KEY": "prop-refresh-secret-key-0123456789abcdefghijklmnopqrstuvwxyz",
        "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
    }
    base.update(overrides)
    return Settings.model_validate(base)


# ─── 9ea13ec: single risk-level threshold table & /recall/{id} exposure links ──

@hyp_settings(max_examples=101, deadline=None)
@given(score=st.integers(min_value=0, max_value=100))
def test_commit_9ea13ec_risk_level_threshold_consistency(score: int):
    """9ea13ec: risk_level_for_score, RISK_LEVEL_FLOORS, and RISK_LEVEL_RANGES agree."""
    level = risk_level_for_score(score)
    lo, hi = RISK_LEVEL_RANGES[level]
    assert lo <= score <= hi
    floor_map = dict(RISK_LEVEL_FLOORS)
    assert lo == floor_map[level]
    # Every integer 0..100 falls into exactly one band
    matching = [lvl for lvl, (a, b) in RISK_LEVEL_RANGES.items() if a <= score <= b]
    assert matching == [level]


# ─── 18086ba: agent-trace toolName / minConfidence filters ────────────────────

@hyp_settings(max_examples=50, deadline=None)
@given(
    tool_name=st.one_of(st.none(), st.text(min_size=1, max_size=24)),
    adapter=st.one_of(st.none(), st.text(min_size=1, max_size=24)),
    score=st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0, allow_nan=False)),
)
def test_commit_18086ba_agent_trace_filter_helpers(tool_name, adapter, score):
    """18086ba: _trace_tool_names and _trace_confidence never fail when tool/metadata missing."""
    meta: dict = {}
    if adapter is not None:
        meta["lineagelens.tool"] = {"adapter": adapter}
    if score is not None:
        meta["lineagelens.confidence"] = {"score": score}

    doc = AgentTraceDocument(
        id=str(uuid_pkg.uuid4()),
        timestamp="2026-12-06T00:00:00+00:00",
        tool=AgentTraceTool(name=tool_name) if tool_name is not None else None,
        files=[
            AgentTraceFile(
                path="a.py",
                conversations=[
                    AgentTraceConversation(
                        contributor=AgentTraceContributor(type="ai", model_id="gpt-4o"),
                        ranges=[AgentTraceRange(start_line=1, end_line=2)],
                    )
                ],
            )
        ],
        metadata=meta or None,
    )
    names = _trace_tool_names(doc)
    if tool_name:
        assert tool_name.lower() in names
    if adapter:
        assert adapter.lower() in names
    conf = _trace_confidence(doc)
    assert conf == pytest.approx(score if score is not None else 0.0)


# ─── 848d7c1: indemnity review status honours HumanReviewAttestation ─────────

@hyp_settings(max_examples=15, deadline=None)
@given(
    verdict=st.sampled_from(["approved", "changes_requested", "commented"]),
    use_scope_ref=st.booleans(),
)
def test_commit_848d7c1_indemnity_honours_human_review_attestation(verdict: str, use_scope_ref: bool):
    """848d7c1: _get_review_status maps HumanReviewAttestation verdicts accurately."""
    async def _run() -> str:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
            async with factory() as session:
                rec_uuid = str(uuid_pkg.uuid4())
                scope = "pr:42" if use_scope_ref else rec_uuid
                session.add(
                    HumanReviewAttestation(
                        workspace_id="ws-indem",
                        scope_ref=scope,
                        reviewer_user_id="rev-1",
                        lines_reviewed=50,
                        seconds_on_diff=120,
                        comment_count=2,
                        depth_signal="adequate",
                        verdict=verdict,
                    )
                )
                await session.commit()
                return await _get_review_status(
                    session,
                    "ws-indem",
                    rec_uuid,
                    scope_refs=("pr:42",) if use_scope_ref else (),
                )
        finally:
            await engine.dispose()

    status_val = asyncio.run(_run())
    expected = {"approved": "approved", "changes_requested": "rejected"}.get(verdict, "unknown")
    assert status_val == expected


# ─── 8964fe6: webhook SSRF validation blocks non-global / smuggled IPs ────────

@hyp_settings(max_examples=50, deadline=None)
@given(
    octets=st.one_of(
        st.tuples(st.just(127), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255)),
        st.tuples(st.just(10), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255)),
        st.tuples(st.just(172), st.integers(16, 31), st.integers(0, 255), st.integers(0, 255)),
        st.tuples(st.just(192), st.just(168), st.integers(0, 255), st.integers(0, 255)),
        st.tuples(st.just(169), st.just(254), st.integers(0, 255), st.integers(0, 255)),
        st.tuples(st.just(100), st.integers(64, 127), st.integers(0, 255), st.integers(0, 255)),
    )
)
def test_commit_8964fe6_webhook_ssrf_blocks_private_and_mapped_ips(octets):
    """8964fe6: _ip_is_blocked blocks private/loopback/CGNAT and IPv4-mapped IPv6."""
    ip_str = ".".join(str(o) for o in octets)
    v4 = ipaddress.ip_address(ip_str)
    v6_mapped = ipaddress.ip_address(f"::ffff:{ip_str}")
    assert _ip_is_blocked(v4) is True
    assert _ip_is_blocked(v6_mapped) is True


@hyp_settings(max_examples=20, deadline=None)
@given(
    scheme=st.sampled_from(["file", "ftp", "gopher", "javascript", "data"]),
    host=st.sampled_from(["localhost", "127.0.0.1", "0.0.0.0", "169.254.169.254"]),
)
def test_commit_8964fe6_webhook_url_rejects_bad_schemes_and_hosts(scheme: str, host: str):
    async def _check():
        with pytest.raises(HTTPException) as exc1:
            await _validate_webhook_url_no_ssrf(f"{scheme}://example.com/hook")
        assert exc1.value.status_code == 422
        with pytest.raises(HTTPException) as exc2:
            await _validate_webhook_url_no_ssrf(f"https://{host}/hook")
        assert exc2.value.status_code == 422

    asyncio.run(_check())


# ─── 3077b94: constant-time ingest-token compare from settings ────────────────

@hyp_settings(max_examples=30, deadline=None)
@given(
    expected=st.text(min_size=8, max_size=40, alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd"))),
    supplied=st.one_of(st.none(), st.text(max_size=40)),
)
def test_commit_3077b94_constant_time_ingest_token_from_settings(expected: str, supplied: str | None):
    """3077b94: get_routing_policies_internal reads token from Settings and rejects mismatches."""
    if supplied is not None and supplied == expected:
        return
    settings = _make_settings(BACKEND_INGEST_TOKEN=expected)

    async def _run():
        with pytest.raises(HTTPException) as exc:
            await get_routing_policies_internal(
                x_backend_token=supplied,
                session=SimpleNamespace(),  # never reached on 401
                settings=settings,
            )
        assert exc.value.status_code == 401

    asyncio.run(_run())


# ─── fa6f307: only admins may create workspaces ───────────────────────────────

@hyp_settings(max_examples=6, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(role=st.sampled_from(["member", "reviewer", "viewer"]))
def test_commit_fa6f307_non_admin_cannot_create_workspace(client, make_user, role: str):
    """fa6f307: POST /workspaces must forbid non-admin roles."""
    user = make_user(role=role)
    resp = client.post(
        "/workspaces",
        json={"name": f"ws-{uuid_pkg.uuid4().hex[:8]}"},
        headers=user.auth_headers,
    )
    assert resp.status_code == 403


# ─── 1a95e94: licensed seat cap enforcement ───────────────────────────────────

@hyp_settings(max_examples=12, deadline=None)
@given(seats=st.integers(min_value=1, max_value=5), active_users=st.integers(min_value=0, max_value=7))
def test_commit_1a95e94_seat_limit_enforcement(seats: int, active_users: int):
    """1a95e94: ensure_seat_available rejects at/above licensed seat cap and allows below."""
    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
            async with factory() as session:
                for i in range(active_users):
                    session.add(
                        UserAccount(
                            id=uuid_pkg.uuid4(),
                            username=f"u-{i}",
                            password_hash="x",
                            workspace_id="ws-seat",
                            role="member",
                            is_active=True,
                        )
                    )
                await session.commit()
                fake_settings = SimpleNamespace(
                    entitlement=SimpleNamespace(licensed=True, seats=seats)
                )
                if active_users >= seats:
                    with pytest.raises(HTTPException) as exc:
                        await ensure_seat_available(session, fake_settings)
                    assert exc.value.status_code == 402
                else:
                    await ensure_seat_available(session, fake_settings)
        finally:
            await engine.dispose()

    asyncio.run(_run())


# ─── 7f8407a: decode_token workspaceId camelCase claim fallback ───────────────

@hyp_settings(max_examples=30, deadline=None)
@given(
    claim_key=st.sampled_from(["workspace_id", "workspaceId", "workspace"]),
    ws_id=st.text(min_size=1, max_size=32, alphabet=st.characters(whitelist_categories=("Ll", "Nd"), whitelist_characters="-_")),
)
def test_commit_7f8407a_decode_token_workspace_claim_fallback(claim_key: str, ws_id: str):
    """7f8407a: decode_token accepts workspace_id, workspaceId, and workspace claims."""
    settings = _make_settings()
    now = datetime.now(UTC)
    payload = {
        "sub": str(uuid_pkg.uuid4()),
        claim_key: ws_id,
        "scopes": sorted(settings.required_scopes_set),
        "token_type": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
        "aud": settings.jwt_audience,
        "iss": settings.jwt_issuer,
    }
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    ctx = decode_token(token, settings)
    assert ctx.workspace_id == ws_id

    # Empty/whitespace workspace must still fail
    payload[claim_key] = "   "
    bad_token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    with pytest.raises(AuthError):
        decode_token(bad_token, settings)


# ─── d775613: effective_client_ip ignores XFF from untrusted peers ────────────

@hyp_settings(max_examples=40, deadline=None)
@given(
    peer=st.ip_addresses(v=4).map(str).filter(lambda s: not s.startswith("10.0.0.")),
    spoofed=st.ip_addresses(v=4).map(str),
)
def test_commit_d775613_effective_client_ip_untrusted_peer(peer: str, spoofed: str):
    """d775613: untrusted peer cannot spoof client IP via X-Forwarded-For or X-Real-IP."""
    trusted = "10.0.0.1,10.0.0.2"
    assert effective_client_ip(peer, spoofed, spoofed, trusted) == peer
    assert effective_client_ip(peer, f"{spoofed}, 10.0.0.1", "", None) == peer


# ─── 34be069: _escape_like neutralizes wildcard metacharacters ────────────────

@hyp_settings(max_examples=50, deadline=None)
@given(q=st.text(max_size=60))
def test_commit_34be069_escape_like_prevents_unescaped_wildcards(q: str):
    """34be069: _escape_like escapes every %, _, and backslash."""
    escaped = _escape_like(q)
    # Count unescaped wildcards: walk with escape char '\'
    i = 0
    while i < len(escaped):
        ch = escaped[i]
        if ch == "\\":
            assert i + 1 < len(escaped), "trailing unescaped backslash"
            assert escaped[i + 1] in {"\\", "%", "_"}
            i += 2
        else:
            assert ch not in {"%", "_"}
            i += 1


# ─── ca6694a: JSON column filters work without .astext crash ──────────────────

@hyp_settings(max_examples=30, deadline=None)
@given(
    model=st.one_of(st.none(), st.text(max_size=20)),
    risk_level=st.one_of(st.none(), st.sampled_from(["low", "medium", "high", "critical"])),
    agent_tool=st.one_of(st.none(), st.sampled_from(["cursor", "claude-code", "copilot"])),
    capture_status=st.one_of(st.none(), st.sampled_from(["full", "file_diff", "unavailable"])),
    category=st.one_of(st.none(), st.sampled_from(["shell", "secrets", "sql"])),
)
def test_commit_ca6694a_search_filters_build_cleanly(
    model, risk_level, agent_tool, capture_status, category
):
    """ca6694a / 9ea13ec: build_workspace_record_filters never uses Postgres-only .astext."""
    req = SearchRequest(
        model=model,
        riskLevel=risk_level,
        agentTool=agent_tool,
        captureStatus=capture_status,
        category=category,
    )
    filters = build_workspace_record_filters(req, "ws-prop")
    assert len(filters) >= 1
