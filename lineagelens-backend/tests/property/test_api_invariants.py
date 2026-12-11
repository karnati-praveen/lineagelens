"""Property-based tests for workspace isolation, RBAC, idempotency, search, and JWT revocation.

Covers:
  - Workspace isolation across ingest / read / search / delete
  - RBAC monotonicity (admin >= reviewer >= member >= viewer; visibility superset)
  - Ingest idempotency on X-Idempotency-Key
  - Search filters conjunctive (filter(A & B) == filter(A) & filter(B))
  - Search pagination partition (offset and cursor partitions cover total disjointly)
  - JWT token_version revocation
"""
from __future__ import annotations

import asyncio
import uuid as uuid_pkg
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings as hyp_settings, strategies as st
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.models import ProvenanceRecord, ResourcePermission, UserAccount, Workspace


@pytest.fixture(scope="module")
def prop_client(tmp_path_factory):
    """Module-scoped TestClient against an isolated SQLite DB for property tests."""
    db_file = tmp_path_factory.mktemp("prop_api") / "prop_api.db"
    database_url = f"sqlite+aiosqlite:///{db_file}"

    mp = pytest.MonkeyPatch()
    mp.setenv("DATABASE_URL", database_url)
    mp.setenv("RATE_LIMIT_ENABLED", "false")
    mp.setenv("REGISTRATION_ENABLED", "true")
    mp.setenv("HTTP_MAX_BODY_BYTES", "2097152")
    get_settings.cache_clear()

    from app.main import app
    from tests.conftest import _seed_users

    with TestClient(app) as tc:
        tc.database_url = database_url  # type: ignore[attr-defined]
        _seed_users(
            database_url,
            [
                {
                    "id": str(uuid_pkg.uuid4()),
                    "username": f"prop-setup-{uuid_pkg.uuid4().hex[:8]}",
                    "role": "admin",
                    "workspace_id": f"prop-setup-ws-{uuid_pkg.uuid4().hex[:8]}",
                }
            ],
        )
        yield tc

    mp.undo()
    get_settings.cache_clear()


def _create_user(prop_client, *, role: str = "admin", workspace_id: str | None = None):
    from tests.conftest import SeededUser

    ws = workspace_id or f"prop-ws-{uuid_pkg.uuid4().hex[:10]}"
    uid = str(uuid_pkg.uuid4())
    uname = f"prop-u-{uuid_pkg.uuid4().hex[:10]}"

    async def _seed(session):
        if await session.get(Workspace, ws) is None:
            session.add(Workspace(id=ws, name=ws))
        session.add(
            UserAccount(
                id=uuid_pkg.UUID(uid),
                username=uname,
                password_hash="x",
                workspace_id=ws,
                role=role,
                is_active=True,
                token_version=0,
            )
        )
        await session.commit()

    _run_db(prop_client, _seed)
    settings = get_settings()
    token, _ = create_access_token(
        subject=uid,
        workspace_id=ws,
        scopes=sorted(settings.required_scopes_set),
        settings=settings,
        extra_claims={"token_version": 0, "role": role},
    )
    return SeededUser(id=uid, username=uname, role=role, workspace_id=ws, token=token)


def _run_db(prop_client, fn):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from tests.conftest import _engine_for

    async def _exec():
        eng = _engine_for(prop_client.database_url)
        try:
            fac = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
            async with fac() as s:
                return await fn(s)
        finally:
            await eng.dispose()

    return asyncio.run(_exec())


# ─── 1. Workspace isolation ───────────────────────────────────────────────────

@hyp_settings(max_examples=12, deadline=None)
@given(
    code=st.text(min_size=1, max_size=80, alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd", "Zs"))),
    model=st.sampled_from(["gpt-4o", "claude-sonnet-4", "gemini-1.5-pro"]),
)
def test_workspace_isolation_across_endpoints(prop_client, code: str, model: str):
    """Records ingested in ws_a are invisible & non-deletable from ws_b."""
    admin_a = _create_user(prop_client, role="admin")
    admin_b = _create_user(prop_client, role="admin")
    assert admin_a.workspace_id != admin_b.workspace_id

    r_in = prop_client.post(
        "/ingest",
        json={
            "workspaceId": admin_a.workspace_id,
            "filePath": "/src/iso.py",
            "insertedText": code,
            "modelName": model,
        },
        headers=admin_a.auth_headers,
    )
    assert r_in.status_code == 200, r_in.text
    rid = r_in.json()["uuid"]

    # Cross-workspace GET /provenance/{uuid} -> 404
    assert prop_client.get(f"/provenance/{rid}", headers=admin_b.auth_headers).status_code == 404

    # Cross-workspace GET /provenance list excludes rid
    r_list_b = prop_client.get("/provenance", headers=admin_b.auth_headers)
    assert r_list_b.status_code == 200
    assert rid not in {item["uuid"] for item in r_list_b.json()["results"]}

    # Cross-workspace POST /search (body workspaceId mismatch -> 403; own ws excludes rid)
    r_cross = prop_client.post(
        "/search",
        json={"workspaceId": admin_a.workspace_id},
        headers=admin_b.auth_headers,
    )
    assert r_cross.status_code == 403

    r_own = prop_client.post(
        "/search",
        json={"workspaceId": admin_b.workspace_id, "topK": 200},
        headers=admin_b.auth_headers,
    )
    assert r_own.status_code == 200
    assert rid not in {item["uuid"] for item in r_own.json()["results"]}

    # Cross-workspace DELETE -> 404
    assert prop_client.delete(f"/provenance/{rid}", headers=admin_b.auth_headers).status_code == 404


# ─── 2. RBAC monotonicity ─────────────────────────────────────────────────────

@hyp_settings(max_examples=12, deadline=None)
@given(non_admin_role=st.sampled_from(["reviewer", "member", "viewer"]))
def test_rbac_monotonicity_admin_dominates_and_visibility_superset(prop_client, non_admin_role: str):
    """Admin can perform everything lower roles can; restricted records stay hidden from non-admins."""
    admin = _create_user(prop_client, role="admin")
    other = _create_user(prop_client, role=non_admin_role, workspace_id=admin.workspace_id)

    # Ingest two records
    r1 = prop_client.post(
        "/ingest",
        json={"workspaceId": admin.workspace_id, "filePath": "/open.py", "insertedText": "a=1"},
        headers=admin.auth_headers,
    )
    r2 = prop_client.post(
        "/ingest",
        json={"workspaceId": admin.workspace_id, "filePath": "/secret.py", "insertedText": "b=2"},
        headers=admin.auth_headers,
    )
    assert r1.status_code == 200 and r2.status_code == 200
    id_open = r1.json()["uuid"]
    id_restricted = r2.json()["uuid"]

    # Restrict id_restricted to admin only
    p_resp = prop_client.post(
        "/permissions",
        json={
            "workspaceId": admin.workspace_id,
            "recordUuid": id_restricted,
            "userId": admin.id,
            "canView": True,
        },
        headers=admin.auth_headers,
    )
    assert p_resp.status_code == 201

    # Non-admin cannot grant permissions (admin-only gate)
    assert (
        prop_client.post(
            "/permissions",
            json={"workspaceId": admin.workspace_id, "recordUuid": id_open, "userId": other.id},
            headers=other.auth_headers,
        ).status_code
        == 403
    )

    # Visibility monotonicity: admin's visible set is a strict superset of non-admin's visible set
    admin_ids = {
        item["uuid"]
        for item in prop_client.post(
            "/search", json={"workspaceId": admin.workspace_id, "topK": 50}, headers=admin.auth_headers
        ).json()["results"]
    }
    other_ids = {
        item["uuid"]
        for item in prop_client.post(
            "/search", json={"workspaceId": admin.workspace_id, "topK": 50}, headers=other.auth_headers
        ).json()["results"]
    }
    assert other_ids.issubset(admin_ids)
    assert id_restricted in admin_ids
    assert id_restricted not in other_ids
    assert id_open in other_ids


# ─── 3. Ingest idempotency on X-Idempotency-Key ───────────────────────────────

@hyp_settings(max_examples=12, deadline=None)
@given(repeats=st.integers(min_value=2, max_value=5))
def test_ingest_idempotency_key_returns_single_record(prop_client, repeats: int):
    """Repeating POST /ingest with the same X-Idempotency-Key produces exactly one DB row."""
    admin = _create_user(prop_client, role="admin")
    idem_key = str(uuid_pkg.uuid4())
    payload = {
        "id": idem_key,
        "workspaceId": admin.workspace_id,
        "filePath": "/src/idem.py",
        "insertedText": "x = 42\n",
        "modelName": "gpt-4o",
    }

    returned_uuids: list[str] = []
    stored_flags: list[bool] = []
    for _ in range(repeats):
        resp = prop_client.post(
            "/ingest",
            json=payload,
            headers={**admin.auth_headers, "X-Idempotency-Key": idem_key},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        returned_uuids.append(body["uuid"])
        stored_flags.append(body["stored"])

    assert len(set(returned_uuids)) == 1
    assert stored_flags[0] is True
    assert all(flag is False for flag in stored_flags[1:])

    async def _count(session):
        return await session.scalar(
            select(func.count()).select_from(ProvenanceRecord).where(
                ProvenanceRecord.workspace_id == admin.workspace_id,
                ProvenanceRecord.uuid == uuid_pkg.UUID(returned_uuids[0]),
            )
        )

    assert _run_db(prop_client, _count) == 1


# ─── 4. Search filters conjunctive & pagination partition ─────────────────────

@hyp_settings(max_examples=8, deadline=None)
@given(
    n_records=st.integers(min_value=4, max_value=8),
    page_size=st.integers(min_value=1, max_value=4),
)
def test_search_filters_conjunctive_and_pagination_partition(prop_client, n_records: int, page_size: int):
    """Search filters are conjunctive and pagination partitions all matching records."""
    admin = _create_user(prop_client, role="admin")
    base_ts = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)

    for i in range(n_records):
        model = "gpt-4o" if i % 2 == 0 else "claude-sonnet-4"
        # Include eval() in every 3rd record so risk scores vary cleanly
        code = "result = eval(x)\n" if i % 3 == 0 else f"def fn_{i}(): return {i}\n"
        resp = prop_client.post(
            "/ingest",
            json={
                "workspaceId": admin.workspace_id,
                "timestampIso": (base_ts + timedelta(seconds=i)).isoformat(),
                "filePath": f"/src/mod_{i}.py",
                "insertedText": code,
                "modelName": model,
                "prompt": {"messages": [{"role": "user", "content": f"prompt {i}"}]},
            },
            headers=admin.auth_headers,
        )
        assert resp.status_code == 200, resp.text

    def _search_ids(**kwargs) -> tuple[list[str], int | None, str | None]:
        r = prop_client.post(
            "/search",
            json={"workspaceId": admin.workspace_id, **kwargs},
            headers=admin.auth_headers,
        )
        assert r.status_code == 200, r.text
        data = r.json()
        return [it["uuid"] for it in data["results"]], data["total"], data["nextCursor"]

    # Conjunctive invariant: filter(model & riskMin) == filter(model) & filter(riskMin)
    all_ids, total_all, _ = _search_ids(topK=200)
    assert total_all == n_records
    assert len(all_ids) == n_records

    ids_model, _, _ = _search_ids(modelName="gpt-4o", topK=200)
    ids_risk, _, _ = _search_ids(riskMin=30, topK=200)
    ids_both, _, _ = _search_ids(modelName="gpt-4o", riskMin=30, topK=200)
    assert set(ids_both) == set(ids_model) & set(ids_risk)

    # Offset pagination partition: disjoint slices whose union equals all_ids
    offset_pages: list[str] = []
    offset = 0
    while offset < n_records:
        page_ids, tot, _ = _search_ids(topK=page_size, offset=offset)
        assert tot == n_records
        assert len(page_ids) <= page_size
        offset_pages.extend(page_ids)
        offset += page_size
    assert len(offset_pages) == len(set(offset_pages)) == n_records
    assert offset_pages == all_ids

    # Cursor pagination partition: disjoint slices whose union equals all_ids
    cursor_pages: list[str] = []
    cursor: str | None = None
    for _ in range(n_records + 2):
        page_ids, _, next_cur = _search_ids(topK=page_size, cursor=cursor)
        cursor_pages.extend(page_ids)
        if not next_cur or len(page_ids) < page_size:
            break
        cursor = next_cur
    assert len(cursor_pages) == len(set(cursor_pages)) == n_records
    assert cursor_pages == all_ids


# ─── 5. JWT token_version revocation ──────────────────────────────────────────

@hyp_settings(max_examples=15, deadline=None)
@given(
    v_initial=st.integers(min_value=0, max_value=100),
    v_delta=st.integers(min_value=1, max_value=50),
)
def test_jwt_token_version_revocation(prop_client, v_initial: int, v_delta: int):
    """Any JWT whose token_version != DB token_version is rejected with 401."""
    user = _create_user(prop_client, role="member")
    settings = get_settings()

    async def _set_ver(session, ver: int):
        await session.execute(
            update(UserAccount)
            .where(UserAccount.id == uuid_pkg.UUID(user.id))
            .values(token_version=ver)
        )
        await session.commit()

    _run_db(prop_client, lambda s: _set_ver(s, v_initial))

    token_ok, _ = create_access_token(
        subject=user.id,
        workspace_id=user.workspace_id,
        scopes=sorted(settings.required_scopes_set),
        settings=settings,
        extra_claims={"token_version": v_initial, "role": "member"},
    )
    assert (
        prop_client.get("/provenance", headers={"Authorization": f"Bearer {token_ok}"}).status_code
        == 200
    )

    # Bump token_version in DB (simulates logout / password change) -> old token fails 401
    _run_db(prop_client, lambda s: _set_ver(s, v_initial + v_delta))
    resp_revoked = prop_client.get(
        "/provenance", headers={"Authorization": f"Bearer {token_ok}"}
    )
    assert resp_revoked.status_code == 401

    # Token issued at new version succeeds
    token_new, _ = create_access_token(
        subject=user.id,
        workspace_id=user.workspace_id,
        scopes=sorted(settings.required_scopes_set),
        settings=settings,
        extra_claims={"token_version": v_initial + v_delta, "role": "member"},
    )
    assert (
        prop_client.get("/provenance", headers={"Authorization": f"Bearer {token_new}"}).status_code
        == 200
    )
