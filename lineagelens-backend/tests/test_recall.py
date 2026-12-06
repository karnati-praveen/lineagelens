"""Contract tests for /recall (F2 — AI Code Recall)."""
from __future__ import annotations
import asyncio
import uuid as uuid_pkg
from unittest.mock import MagicMock
from app.db.session import _CURRENT_ALEMBIC_HEAD

def test_current_alembic_head_matches_revision():
    assert _CURRENT_ALEMBIC_HEAD == "202612040001"

def _quarantine_status(db_query, record_uuid: str) -> str | None:
    async def _q(s):
        from sqlalchemy import select
        from app.db.models import ProvenanceRecord
        return (await s.execute(select(ProvenanceRecord.quarantine_status).where(ProvenanceRecord.uuid == uuid_pkg.UUID(record_uuid)))).scalar_one_or_none()
    return db_query(_q)

def _audit_actions(db_query, workspace_id: str) -> list[str]:
    async def _q(s):
        from sqlalchemy import select
        from app.db.models import AuditLog
        return list((await s.execute(select(AuditLog.action).where(AuditLog.workspace_id == workspace_id))).scalars().all())
    return db_query(_q)

def test_non_admin_gets_403_on_preview(client, make_user):
    assert client.post("/recall/preview", json={"model": "gpt-4o"}, headers=make_user(role="member").auth_headers).status_code == 403

def test_preview_filters_and_matches(client, make_user, seed_record):
    admin = make_user(role="admin")
    rec_uuid = seed_record(admin.workspace_id, model_name="gpt-4-turbo")
    seed_record(admin.workspace_id, model_name="gpt-4-turbo")
    r_model = client.post("/recall/preview", json={"model": "gpt-4-turbo"}, headers=admin.auth_headers)
    assert r_model.status_code == 200 and r_model.json()["matchedCount"] >= 2 and rec_uuid in r_model.json()["matchedUuids"] and "blastRadiusCount" in r_model.json()
    r_uuid = client.post("/recall/preview", json={"recordUuid": rec_uuid}, headers=admin.auth_headers)
    assert r_uuid.status_code == 200 and r_uuid.json()["matchedUuids"] == [rec_uuid]
    r_none = client.post("/recall/preview", json={"model": "claude-opus-nonexistent"}, headers=admin.auth_headers)
    assert r_none.status_code == 200 and r_none.json()["matchedCount"] == 0

def test_create_quarantine_and_clear_recall(client, make_user, db_query, seed_record):
    admin = make_user(role="admin")
    rec_uuid = seed_record(admin.workspace_id, model_name="flagged-model")
    assert _quarantine_status(db_query, rec_uuid) == "active"
    cr = client.post("/recall", json={"model": "flagged-model"}, headers=admin.auth_headers)
    assert cr.status_code == 201 and cr.json()["status"] == "open" and cr.json()["matchedCount"] >= 1 and cr.json()["id"] is not None
    assert _quarantine_status(db_query, rec_uuid) == "flagged"
    actions = _audit_actions(db_query, admin.workspace_id)
    assert "recall.open" in actions and "recall.flag" in actions
    cid = cr.json()["id"]
    qr = client.post(f"/recall/{cid}/quarantine", headers=admin.auth_headers)
    assert qr.status_code == 200 and qr.json()["quarantinedCount"] >= 1
    assert _quarantine_status(db_query, rec_uuid) == "quarantined"
    assert "recall.quarantine" in _audit_actions(db_query, admin.workspace_id)
    cl = client.post(f"/recall/{cid}/clear", headers=admin.auth_headers)
    assert cl.status_code == 200 and cl.json()["clearedCount"] >= 1
    assert _quarantine_status(db_query, rec_uuid) == "cleared"

def test_blast_radius_includes_descendants(client, make_user, seed_record, monkeypatch):
    admin = make_user(role="admin")
    parent_uuid = seed_record(admin.workspace_id, model_name="blast-model")
    child_uuid = seed_record(admin.workspace_id, model_name="blast-model")
    from app.services.recall_service import BlastRadiusResult
    async def _fake_blast(neo4j_svc, uuids, workspace_id, *args, **kwargs):
        desc = [child_uuid] if parent_uuid in uuids else []
        return BlastRadiusResult(descendant_uuids=desc, coverage_status="checked" if desc else "checked_empty", sources_checked=["neo4j"], graph_checkpoint="2026-06-26T00:00:00+00:00")
    monkeypatch.setattr("app.api.routes.recall.compute_blast_radius", _fake_blast)
    from app.main import app as fastapi_app
    original = fastapi_app.state.neo4j_service
    fastapi_app.state.neo4j_service = MagicMock()
    try:
        r = client.post("/recall/preview", json={"model": "blast-model"}, headers=admin.auth_headers)
        assert r.status_code == 200 and child_uuid in r.json()["blastUuids"] and r.json()["blastRadiusCount"] >= 1 and r.json()["blastRadius"]["coverageStatus"] == "checked"
    finally:
        fastapi_app.state.neo4j_service = original

class _FakeNeoResult:
    def __init__(self, rows): self._rows = rows
    async def data(self): return self._rows
class _FakeNeoSession:
    def __init__(self, rows): self._rows = rows
    async def run(self, query, params): return _FakeNeoResult(self._rows)
    async def __aenter__(self): return self
    async def __aexit__(self, *args): return False
class _FakeNeo4jService:
    def __init__(self, rows):
        self._rows, self._database = rows, "neo4j"
        self._driver = type("D", (), {"session": lambda s, database=None: _FakeNeoSession(rows)})()

def test_blast_radius_partial_and_under_cap(monkeypatch):
    import app.services.recall_service as recall_svc
    monkeypatch.setattr(recall_svc, "_MAX_BLAST_RADIUS_RESULTS", 2)
    res_p = asyncio.run(recall_svc.compute_blast_radius(_FakeNeo4jService([{"versionId": f"v{i}"} for i in range(3)]), ["seed1"], "ws-t"))
    assert res_p.coverage_status == "blast_radius_partial" and len(res_p.descendant_uuids) == 2 and any("truncated" in l for l in res_p.limitations)
    monkeypatch.setattr(recall_svc, "_MAX_BLAST_RADIUS_RESULTS", 10)
    res_f = asyncio.run(recall_svc.compute_blast_radius(_FakeNeo4jService([{"versionId": "v0"}]), ["seed1"], "ws-f"))
    assert res_f.coverage_status == "checked" and res_f.limitations == []

def test_blast_radius_unavailable_not_zero(client, make_user, seed_record):
    admin = make_user(role="admin")
    assert seed_record(admin.workspace_id, model_name="cov-model")
    r = client.post("/recall/preview", json={"model": "cov-model"}, headers=admin.auth_headers)
    assert r.status_code == 200 and r.json()["blastRadius"]["coverageStatus"] == "unavailable" and any("neo4j" in l for l in r.json()["blastRadius"]["limitations"])

def test_recall_freezes_signed_membership(client, make_user, db_query, seed_record):
    admin = make_user(role="admin")
    rec = seed_record(admin.workspace_id, model_name="freeze-model")
    cr = client.post("/recall", json={"model": "freeze-model"}, headers=admin.auth_headers)
    assert cr.status_code == 201, cr.text
    body = cr.json()
    assert rec in body["memberUuids"] and body["memberDigest"] is not None and body["memberSignature"] is not None
    new_rec = seed_record(admin.workspace_id, model_name="freeze-model")
    assert client.post(f"/recall/{body['id']}/quarantine", headers=admin.auth_headers).status_code == 200
    assert _quarantine_status(db_query, rec) == "quarantined" and _quarantine_status(db_query, new_rec) == "active"

def test_workspace_isolation_and_lifecycle(client, make_user, seed_record):
    admin_a, admin_b = make_user(role="admin"), make_user(role="admin")
    rec_uuid = seed_record(admin_a.workspace_id, model_name="ws-iso")
    assert rec_uuid not in client.post("/recall/preview", json={"model": "ws-iso"}, headers=admin_b.auth_headers).json()["matchedUuids"]
    cr = client.post("/recall", json={"model": "close-test"}, headers=admin_a.auth_headers)
    cid = cr.json()["id"]
    assert client.post(f"/recall/{cid}/close", headers=admin_a.auth_headers).json()["status"] == "closed"
    assert client.post(f"/recall/{cid}/close", headers=admin_a.auth_headers).status_code == 409
    assert client.get("/recall", headers=admin_a.auth_headers).json()["items"]
    assert client.get("/recall/999999", headers=admin_a.auth_headers).status_code == 404

def test_compute_blast_radius_sql_canonical_fallback(client, make_user, db_query, seed_record):
    from app.services.recall_service import compute_blast_radius
    admin = make_user(role="admin")
    seed_uuid = seed_record(admin.workspace_id, model_name="seed-model", ts_offset_hours=0)
    desc_uuid = seed_record(admin.workspace_id, model_name="desc-model", ts_offset_hours=1)
    res = db_query(lambda s: compute_blast_radius(None, [seed_uuid], admin.workspace_id, session=s, use_sql_fallback=True))
    assert res.sources_checked == ["sql_canonical"] and desc_uuid in res.descendant_uuids and res.coverage_status == "checked"
