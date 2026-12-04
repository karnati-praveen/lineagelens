"""Backend-built capsules vs the independent verifier: trust properties.

Complements tests/test_capsule_verifier_roundtrip.py (which pins the happy
path) with the adversarial / scoped cases.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import uuid as _uuid
import zipfile
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("lineagelens_verifier")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from lineagelens_verifier import verify as V
from app.core.attestation import get_current_public_key_id, get_public_key_hex
from app.services.capsule_service import CapsuleBuildOptions, build_capsule
from proof_helpers import seed_chain


def _anchor():
    return {get_current_public_key_id(): get_public_key_hex()}


def _build(db_query, ws, options=None):
    async def _run(session):
        return (await build_capsule(session, ws, options or CapsuleBuildOptions())).capsule_bytes

    return db_query(_run)


def _verify_bytes(data: bytes, **kw):
    fd, path = tempfile.mkstemp(suffix=".zip")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return V.verify_capsule(path, **kw)
    finally:
        os.unlink(path)


def test_capsule_with_deleted_records_verifies_with_independent_signature_check(client, make_user, db_query):
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 3)
    assert client.delete(f"/provenance/{chain[1]['uuid']}", headers=admin.auth_headers).status_code == 204
    assert client.patch(f"/provenance/{chain[2]['uuid']}/redact", headers=admin.auth_headers).status_code == 200

    res = _verify_bytes(_build(db_query, admin.workspace_id), trusted_keys=_anchor())
    assert res.status == V.STATUS_VALID_WITH_REDACTIONS, res.details


def test_unanchored_backend_capsule_is_labelled_not_valid(client, make_user, db_query):
    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 2)
    res = _verify_bytes(_build(db_query, admin.workspace_id))
    assert res.status == V.STATUS_VALID_UNANCHORED


def test_forged_capsule_with_attacker_registry_is_untrusted(client, make_user, db_query):
    """Re-sign a real capsule's (mutated) document with an attacker key and swap
    the registry — the old verifier said 'valid'."""
    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 2)
    data = _build(db_query, admin.workspace_id)

    src = zipfile.ZipFile(io.BytesIO(data))
    doc = json.loads(src.read("capsule.json"))
    attacker = Ed25519PrivateKey.generate()
    attacker_pub = attacker.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    key_id = get_current_public_key_id()  # attacker claims the vendor's key id
    doc["keyRegistry"] = [{"publicKeyId": key_id, "publicKeyHex": attacker_pub, "status": "active"}]
    canonical = json.dumps(doc, sort_keys=True, default=str).encode()
    sig = {"algorithm": "ed25519", "signature": attacker.sign(canonical).hex(), "publicKeyId": key_id}

    import hashlib

    members = {"capsule.json": json.dumps(doc, sort_keys=True, indent=2).encode(),
               "capsule.json.sig": json.dumps(sig, sort_keys=True, indent=2).encode()}
    manifest = {"capsuleSchemaVersion": "1.0", "entries": [
        {"path": n, "sha256": hashlib.sha256(b).hexdigest(), "sizeBytes": len(b), "contentType": "x"}
        for n, b in members.items()]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for n, b in members.items():
            out.writestr(n, b)
        out.writestr("manifest.json", json.dumps(manifest).encode())

    forged = buf.getvalue()
    assert _verify_bytes(forged).status == V.STATUS_VALID_UNANCHORED  # math is fine...
    assert _verify_bytes(forged, trusted_keys=_anchor()).status == V.STATUS_UNTRUSTED_KEY  # ...identity is not


def test_date_scoped_capsule_is_incomplete_not_tampered(client, make_user, db_query):
    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 4)
    # records are 1 minute apart ending ~1 minute ago; keep only the later two
    cut = datetime.now(UTC) - timedelta(minutes=2, seconds=30)
    data = _build(db_query, admin.workspace_id, CapsuleBuildOptions(date_from=cut))
    res = _verify_bytes(data, trusted_keys=_anchor())
    assert res.status == V.STATUS_VALID_BUT_INCOMPLETE, res.details
    assert res.chain_ok is True


def test_capsule_signature_survives_non_str_dict_keys(client, make_user, db_query, monkeypatch):
    """json.dumps(sort_keys) of {10: .., 9: ..} orders by int before stringifying,
    so the signed bytes differed from what a verifier re-derives after a JSON
    round-trip. The builder now signs the round-tripped document."""
    import app.services.capsule_service as cs

    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 1)
    real = cs.license_match_service.corpus_summary
    monkeypatch.setattr(cs.license_match_service, "corpus_summary", lambda: {**real(), 10: "ten", 9: "nine"})
    res = _verify_bytes(_build(db_query, admin.workspace_id), trusted_keys=_anchor())
    assert res.signature_ok is True, res.details
    assert res.status == V.STATUS_VALID, res.details


def test_backend_aibom_verifies_offline_with_only_the_public_key(client, make_user, db_query):
    from app.services.aibom_service import generate_aibom

    admin = make_user(role="admin")
    seed_chain(db_query, admin.workspace_id, 2)

    async def _run(session):
        return await generate_aibom(session, admin.workspace_id)

    doc = db_query(_run)
    doc = json.loads(json.dumps(doc))  # as an auditor would receive it
    assert V.verify_aibom(doc, trusted_keys=_anchor()).status == V.STATUS_VALID
    doc["summary"]["ai_authored_pct"] = 3.0
    assert V.verify_aibom(doc, trusted_keys=_anchor()).status == V.STATUS_TAMPERED
