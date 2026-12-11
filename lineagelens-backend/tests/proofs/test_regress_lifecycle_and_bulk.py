"""Regression tests for confirmed trust-core defects (each fails before its fix).

  * POST /bulk/delete hard-deleted rows (broke the hash chain, orphaned record_keys)
  * bulk CSV export lacked formula-injection sanitisation
  * a tombstone could be forged WITHOUT the signing key: clone any genuine
    deletion event, relabel its (unsigned) record_uuid column, null the
    record's commitments -> /integrity/verify answered ok.
  * /integrity/verify did not recompute the hash of redacted records, so a
    redacted record's file_path / model_name could be rewritten undetected.
"""
from __future__ import annotations

import csv
import io
import uuid as _uuid

from sqlalchemy import select

from app.db.models import ProvenanceRecord, RecordEncryptionKey, RecordLifecycleEvent
from proof_helpers import seed_chain, verify


def _rows(db_query, ws):
    async def _q(session):
        res = await session.execute(
            select(ProvenanceRecord).where(ProvenanceRecord.workspace_id == ws).order_by(ProvenanceRecord.id)
        )
        return list(res.scalars().all())

    return db_query(_q)


# ── bulk delete → signed tombstones ─────────────────────────────────────────

def test_bulk_delete_keeps_chain_verifiable_and_signs_tombstones(client, make_user, db_query):
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 4)
    victims = [chain[0]["uuid"], chain[2]["uuid"]]

    async def _add_key(session):
        session.add(RecordEncryptionKey(record_uuid=victims[0], encryption_key="deadbeef"))
        await session.commit()

    db_query(_add_key)

    resp = client.post(
        "/bulk/delete",
        json={"uuids": victims + [str(_uuid.uuid4())], "workspaceId": admin.workspace_id},
        headers=admin.auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["deleted"] == 2
    assert sorted(body["deleted_uuids"]) == sorted(victims)
    assert len(body["not_found"]) == 1

    rows = _rows(db_query, admin.workspace_id)
    assert len(rows) == 4, "rows must be tombstoned, never physically removed"
    by_uuid = {str(r.uuid): r for r in rows}
    for u in victims:
        assert by_uuid[u].lifecycle_state == "deleted"
        assert by_uuid[u].inserted_code == ""
        assert by_uuid[u].prompt_messages is None

    async def _events_and_keys(session):
        ev = (await session.execute(select(RecordLifecycleEvent))).scalars().all()
        keys = (await session.execute(select(RecordEncryptionKey))).scalars().all()
        return ev, keys

    events, keys = db_query(_events_and_keys)
    assert sorted(e.record_uuid for e in events if e.event_type == "deletion") == sorted(victims)
    assert keys == [], "crypto-shredding: the record key must be destroyed"

    v = verify(client, admin)
    assert v["ok"] is True, v
    assert v["states"] == {"active": 2, "validly_redacted": 0, "validly_deleted": 2}


def test_bulk_delete_is_idempotent_for_already_deleted_records(client, make_user, db_query):
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 2)
    payload = {"uuids": [chain[0]["uuid"]], "workspaceId": admin.workspace_id}
    assert client.post("/bulk/delete", json=payload, headers=admin.auth_headers).json()["deleted"] == 1
    again = client.post("/bulk/delete", json=payload, headers=admin.auth_headers).json()
    assert again["deleted"] == 0
    assert again["already_deleted"] == [chain[0]["uuid"]]

    async def _n_events(session):
        return len((await session.execute(select(RecordLifecycleEvent))).scalars().all())

    assert db_query(_n_events) == 1
    assert verify(client, admin)["ok"] is True


def test_bulk_delete_cannot_cross_workspaces(client, make_user, db_query):
    admin = make_user(role="admin")
    other = make_user(role="admin")
    theirs = seed_chain(db_query, other.workspace_id, 1)
    resp = client.post(
        "/bulk/delete",
        json={"uuids": [theirs[0]["uuid"]], "workspaceId": admin.workspace_id},
        headers=admin.auth_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["deleted"] == 0
    assert _rows(db_query, other.workspace_id)[0].lifecycle_state in (None, "active")


# ── bulk CSV export: formula injection ──────────────────────────────────────

def test_bulk_csv_export_neutralises_formula_injection(client, make_user, db_query):
    admin = make_user(role="admin")

    async def _seed(session):
        out = []
        for payload in ("=HYPERLINK(\"http://evil\",\"x\")", "+1+1", "-2+3", "@SUM(A1)", "\tcmd", "plain"):
            rid = _uuid.uuid4()
            from datetime import UTC, datetime

            session.add(
                ProvenanceRecord(
                    uuid=rid,
                    workspace_id=admin.workspace_id,
                    file_path=payload,
                    timestamp_iso=datetime.now(UTC),
                    inserted_code=payload,
                    provenance_payload={},
                    model_name=payload,
                )
            )
            out.append(str(rid))
        await session.commit()
        return out

    uuids = db_query(_seed)
    resp = client.post(
        "/bulk/export",
        json={"uuids": uuids, "format": "csv", "workspaceId": admin.workspace_id},
        headers=admin.auth_headers,
    )
    assert resp.status_code == 200, resp.text
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert len(rows) == 6
    for row in rows:
        for col in ("filePath", "insertedCode", "modelName"):
            val = row.get(col, "")
            assert not val or val[0] not in "=+-@\t\r", f"{col}={val!r} would execute as a formula"
    assert any(r["insertedCode"] == "plain" for r in rows)


# ── forged tombstone ────────────────────────────────────────────────────────

def test_forged_tombstone_without_signing_key_is_detected(client, make_user, db_query):
    """Counterexample to 'a tombstone cannot be forged without the signing key'."""
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 3)
    donor, victim = chain[0]["uuid"], chain[1]["uuid"]

    # Genuine deletion of the donor record.
    assert client.delete(f"/provenance/{donor}", headers=admin.auth_headers).status_code == 204
    assert verify(client, admin)["ok"] is True

    async def _forge(session):
        # Attacker has DB write access but NOT the Ed25519 key.
        ev = (
            await session.execute(select(RecordLifecycleEvent).where(RecordLifecycleEvent.record_uuid == donor))
        ).scalar_one()
        clone = RecordLifecycleEvent(
            workspace_id=ev.workspace_id,
            record_uuid=victim,  # unsigned column, relabelled
            event_type=ev.event_type,
            reason=ev.reason,
            policy_ref=ev.policy_ref,
            authorized_by=ev.authorized_by,
            content_commitment=ev.content_commitment,
            statement_json=ev.statement_json,
            signature=ev.signature,
            public_key_id=ev.public_key_id,
            prev_hash=ev.prev_hash,
        )
        session.add(clone)
        rec = (
            await session.execute(select(ProvenanceRecord).where(ProvenanceRecord.uuid == _uuid.UUID(victim)))
        ).scalar_one()
        rec.inserted_code = ""
        rec.prompt_messages = None
        rec.prompt_sha256 = None  # commitments nulled -> "only compare if not None" skips them
        rec.content_sha256 = None
        rec.lifecycle_state = "deleted"
        rec.is_redacted = True
        await session.commit()

    db_query(_forge)
    v = verify(client, admin)
    assert v["ok"] is False, "forged tombstone accepted without the signing key"
    assert v["first_break_uuid"] == victim


def test_redacted_record_hashed_fields_cannot_be_rewritten(client, make_user, db_query):
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 2)
    assert client.patch(f"/provenance/{chain[1]['uuid']}/redact", headers=admin.auth_headers).status_code == 200
    assert verify(client, admin)["ok"] is True

    async def _rewrite(session):
        rec = (
            await session.execute(select(ProvenanceRecord).where(ProvenanceRecord.uuid == _uuid.UUID(chain[1]["uuid"])))
        ).scalar_one()
        rec.file_path = "attacker/other.py"
        rec.model_name = "totally-different-model"
        await session.commit()

    db_query(_rewrite)
    v = verify(client, admin)
    assert v["ok"] is False
    assert v["first_break_uuid"] == chain[1]["uuid"]


def test_last_redacted_record_hash_cannot_be_overwritten(client, make_user, db_query):
    """The next record's prev_hash used to be the only thing pinning a redacted
    record's record_hash — so the LAST record of a chain was unprotected."""
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 2)
    assert client.delete(f"/provenance/{chain[1]['uuid']}", headers=admin.auth_headers).status_code == 204

    async def _rewrite(session):
        rec = (
            await session.execute(select(ProvenanceRecord).where(ProvenanceRecord.uuid == _uuid.UUID(chain[1]["uuid"])))
        ).scalar_one()
        rec.record_hash = "f" * 64
        await session.commit()

    db_query(_rewrite)
    assert verify(client, admin)["ok"] is False
