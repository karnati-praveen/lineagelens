"""Regression tests: notarize, attestation verification vs the DB key registry,
key-status edge cases, AI-BOM verification/chain claims.
"""
from __future__ import annotations

import base64
import json
import threading
import uuid as _uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from sqlalchemy import select

from app.core.attestation import (
    KeyRecord,
    SignedAttestation,
    build_attestation,
    get_current_public_key_id,
    get_public_key_hex,
    key_status_at,
    register_key,
    revoke_key,
    sign_attestation,
)
from app.db.models import Attestation, EpochNotarization
from proof_helpers import seed_chain


# ── a throw-away RFC 3161 TSA ───────────────────────────────────────────────

def _der(tag: int, body: bytes) -> bytes:
    n = len(body)
    length = bytes([n]) if n < 0x80 else bytes([0x80 | len(n.to_bytes(2, "big"))]) + n.to_bytes(2, "big")
    return bytes([tag]) + length + body


def _tsa_response(pki_status: int) -> bytes:
    status_info = _der(0x30, _der(0x02, bytes([pki_status])))
    token = _der(0x30, b"fake-cms-timestamp-token") if pki_status in (0, 1) else b""
    return _der(0x30, status_info + token)


@pytest.fixture()
def tsa_server():
    state = {"status": 0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state["requests"].append((self.headers.get("Content-Type"), body))
            payload = _tsa_response(state["status"])
            self.send_response(200)
            self.send_header("Content-Type", "application/timestamp-reply")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):  # silence
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    state["url"] = f"http://127.0.0.1:{srv.server_address[1]}/tsa"
    yield state
    srv.shutdown()


def _set_tsa(monkeypatch, url):
    from app.core.config import get_settings

    if url is None:
        monkeypatch.delenv("TSA_URL", raising=False)
    else:
        monkeypatch.setenv("TSA_URL", url)
    get_settings.cache_clear()


def _notarizations(db_query):
    async def _q(session):
        return list((await session.execute(select(EpochNotarization))).scalars().all())

    return db_query(_q)


def test_notarize_succeeds_when_tsa_configured(client, make_user, db_query, monkeypatch, tsa_server):
    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 3)
    _set_tsa(monkeypatch, tsa_server["url"])

    resp = client.post("/integrity/notarize", params={"workspace_id": admin.workspace_id}, headers=admin.auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["records_included"] == 3

    rows = _notarizations(db_query)
    assert len(rows) == 1 and rows[0].merkle_root == body["merkle_root"]
    token = base64.b64decode(rows[0].tsa_token)
    assert b"fake-cms-timestamp-token" in token
    ctype, req = tsa_server["requests"][0]
    assert ctype == "application/timestamp-query"
    assert bytes.fromhex(body["merkle_root"]) in req, "TimeStampReq must carry the Merkle root digest"

    again = client.post("/integrity/notarize", params={"workspace_id": admin.workspace_id}, headers=admin.auth_headers)
    assert again.json()["message"] == "Epoch already notarized."
    assert len(tsa_server["requests"]) == 1


def test_notarize_fails_closed_when_unconfigured(client, make_user, db_query, monkeypatch):
    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 2)
    _set_tsa(monkeypatch, None)
    resp = client.post("/integrity/notarize", params={"workspace_id": admin.workspace_id}, headers=admin.auth_headers)
    assert resp.status_code == 502
    assert _notarizations(db_query) == []


@pytest.mark.parametrize("pki_status", [2, 3, 4])
def test_notarize_refuses_a_rejected_tsa_response(client, make_user, db_query, monkeypatch, tsa_server, pki_status):
    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 2)
    tsa_server["status"] = pki_status
    _set_tsa(monkeypatch, tsa_server["url"])
    resp = client.post("/integrity/notarize", params={"workspace_id": admin.workspace_id}, headers=admin.auth_headers)
    assert resp.status_code == 502
    assert _notarizations(db_query) == []


def test_notarize_route_is_plan_and_mode_gated():
    from app.api.routes import notary

    route = next(r for r in notary.router.routes if getattr(r, "path", "").endswith("/notarize"))
    names = [getattr(d.dependency, "__name__", "") for d in route.dependencies]
    assert "require_non_solo" in names and "_dependency" in names


def test_notarize_blocked_in_solo_mode(client, make_user, db_query, monkeypatch):
    from app.core.config import get_settings

    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 1)
    monkeypatch.setenv("BACKEND_MODE", "solo")
    get_settings.cache_clear()
    resp = client.post("/integrity/notarize", params={"workspace_id": admin.workspace_id}, headers=admin.auth_headers)
    monkeypatch.setenv("BACKEND_MODE", "team")
    get_settings.cache_clear()
    assert resp.status_code == 403


def test_parse_tsa_status_reads_pki_status_integer():
    from app.services.witness_service import parse_timestamp_response_status

    assert parse_timestamp_response_status(_tsa_response(0)) == 0
    assert parse_timestamp_response_status(_tsa_response(1)) == 1
    assert parse_timestamp_response_status(_tsa_response(2)) == 2
    assert parse_timestamp_response_status(b"") is None
    assert parse_timestamp_response_status(b"<html>502</html>") is None
    assert parse_timestamp_response_status(b"\x30\x84\xff\xff\xff\xff") is None


# ── attestation verify endpoints honour DB revocations ──────────────────────

def _store_attestation(db_query, workspace_id, *, issued_at: datetime) -> str:
    statement = build_attestation("record", "r-1", {"k": "v"}, workspace_id=workspace_id)
    statement["issued_at"] = issued_at.isoformat()
    signed = sign_attestation(statement)

    async def _run(session):
        ref = _uuid.uuid4()
        session.add(
            Attestation(
                public_ref=ref,
                workspace_id=workspace_id,
                subject_type="record",
                subject_id="r-1",
                statement_json=json.dumps(signed.statement, sort_keys=True, default=str),
                signature=signed.signature,
                public_key_id=signed.public_key_id,
            )
        )
        await session.commit()
        return str(ref)

    return db_query(_run)


def _revoke_current_key(db_query):
    async def _run(session):
        await register_key(session, public_key_id=get_current_public_key_id(), public_key_hex=get_public_key_hex())
        await revoke_key(session, get_current_public_key_id(), reason="test", revoked_by="tester")
        await session.commit()

    db_query(_run)


def test_public_verify_rejects_attestation_signed_after_db_revocation(client, make_user, db_query):
    admin = make_user(role="admin")
    ref = _store_attestation(db_query, admin.workspace_id, issued_at=datetime.now(UTC) + timedelta(hours=1))
    assert client.get(f"/attestations/{ref}/verify").json()["valid"] is True

    _revoke_current_key(db_query)  # DB-only revocation: no env/redeploy
    body = client.get(f"/attestations/{ref}/verify").json()
    assert body["valid"] is False, "env-only verify_attestation ignored the DB revocation"
    detail = client.get(f"/attestations/{ref}", headers=admin.auth_headers).json()
    assert detail["valid"] is False


def test_historical_attestation_stays_valid_after_later_revocation(client, make_user, db_query):
    admin = make_user(role="admin")
    ref = _store_attestation(db_query, admin.workspace_id, issued_at=datetime.now(UTC) - timedelta(hours=1))
    _revoke_current_key(db_query)
    assert client.get(f"/attestations/{ref}/verify").json()["valid"] is True


def test_verify_reports_the_key_that_actually_verified(client, make_user, db_query):
    admin = make_user(role="admin")
    ref = _store_attestation(db_query, admin.workspace_id, issued_at=datetime.now(UTC))
    body = client.get(f"/attestations/{ref}/verify").json()
    assert body["public_key_id"] == get_current_public_key_id()
    assert body["public_key_hex"] == get_public_key_hex()


# ── key status edge cases ───────────────────────────────────────────────────

def _kr(**kw):
    return KeyRecord(public_key_id="k", public_key_hex="aa" * 32, **kw)


def test_status_compromised_without_timestamp_is_never_valid():
    assert key_status_at(_kr(status="compromised"), datetime(2020, 1, 1, tzinfo=UTC)) == "compromised"
    assert key_status_at(_kr(status="compromised"), None) == "compromised"


def test_naive_datetime_is_treated_as_utc_not_a_crash():
    rec = _kr(valid_from="2026-01-01T00:00:00+00:00")
    assert key_status_at(rec, datetime(2026, 6, 1)) == "valid"
    assert key_status_at(rec, datetime(2025, 6, 1)) == "not_yet_valid"


def test_key_status_boundaries_are_closed_intervals():
    t0, t1, tc = "2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00", "2026-03-01T00:00:00+00:00"
    rec = _kr(valid_from=t0, valid_until=t1, compromised_at=tc, status="active")
    at = lambda s: key_status_at(rec, datetime.fromisoformat(s))  # noqa: E731
    assert at("2025-12-31T23:59:59.999999+00:00") == "not_yet_valid"
    assert at(t0) == "valid"
    assert at(t1) == "valid"
    assert at("2026-02-01T00:00:00.000001+00:00") == "expired"
    assert at("2026-02-28T23:59:59+00:00") == "expired"
    assert at(tc) == "compromised"  # compromise wins over expiry, inclusive of the instant


# ── AI-BOM ──────────────────────────────────────────────────────────────────

def test_aibom_chain_verified_is_not_fooled_by_content_edits(client, make_user, db_query):
    """`chain_verified` used to be a bare prev_hash-linkage check: editing a
    record's content while leaving hashes alone still reported chain_verified."""
    from app.db.models import ProvenanceRecord
    from app.services.aibom_service import generate_aibom

    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 3)

    async def _tamper(session):
        rec = (
            await session.execute(select(ProvenanceRecord).where(ProvenanceRecord.uuid == _uuid.UUID(chain[1]["uuid"])))
        ).scalar_one()
        rec.inserted_code = "evil()"
        await session.commit()

    db_query(_tamper)

    async def _gen(session):
        return await generate_aibom(session, admin.workspace_id)

    aibom = db_query(_gen)
    assert aibom["summary"]["chain_verified"] is False
    assert aibom["summary"]["chain_break_uuid"] == chain[1]["uuid"]


def test_aibom_date_filtered_segment_is_not_reported_as_a_break(client, make_user, db_query):
    from app.services.aibom_service import generate_aibom

    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 4)
    cut = datetime.now(UTC) - timedelta(minutes=2, seconds=30)

    async def _gen(session):
        return await generate_aibom(session, admin.workspace_id, date_from=cut)

    aibom = db_query(_gen)
    assert aibom["summary"]["chain_verified"] is True
    assert aibom["summary"]["chain_scope"] == "segment"


def test_verify_aibom_resolves_key_by_id_not_by_whatever_is_loaded(client, make_user, db_query, monkeypatch):
    """Ed25519 verification used the server's *current* key unconditionally, so an
    AI-BOM signed by a since-rotated key could never verify."""
    from app.services import aibom_service

    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 1)

    async def _gen(session):
        return await aibom_service.generate_aibom(session, admin.workspace_id)

    doc = json.loads(json.dumps(db_query(_gen)))
    assert aibom_service.verify_aibom(doc)["ed25519"] is True

    doc["signature"]["ed25519"]["publicKeyId"] = "someotherkey00000"
    assert aibom_service.verify_aibom(doc)["ed25519"] is False
