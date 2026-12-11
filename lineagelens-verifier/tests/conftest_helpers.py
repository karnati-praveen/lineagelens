"""Shared fixture builders for the verifier's trust tests (no backend imports)."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

KEY_ID = "testkey0000000a"


def keypair():
    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    return priv, pub_hex


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, default=str).encode()


def base_capsule(**overrides) -> dict:
    doc = {
        "capsuleSchemaVersion": "1.0",
        "variant": "full_internal",
        "workspaceId": "ws-test",
        "generatedAt": datetime.now(UTC).isoformat(),
        "scope": {"recordCount": 0, "notes": []},
        "agentTraceDocuments": [],
        "recordChain": [],
        "claims": {},
        "policyVersions": {},
        "lifecycleEvents": [],
        "outcomeEvents": [],
        "recallEvents": [],
        "reviewEvents": [],
        "auditEvents": [],
        "actionEvents": [],
        "aibom": {"schema_version": "1.1", "summary": {}, "records": []},
        "licenseCorpus": {"configured": False},
        "keyRegistry": [],
        "versions": {},
        "slsaProvenanceRef": None,
    }
    doc.update(overrides)
    return doc


def build_zip(capsule_doc: dict, priv, key_id: str = KEY_ID, *, extra_members=None) -> bytes:
    """Build a capsule zip; `extra_members` = list of (name, bytes) written raw
    (and, unless the name starts with '!', listed in the manifest)."""
    signature_hex = priv.sign(canonical(capsule_doc)).hex()
    capsule_bytes = json.dumps(capsule_doc, sort_keys=True, indent=2).encode()
    sig_bytes = json.dumps(
        {"algorithm": "ed25519", "signature": signature_hex, "publicKeyId": key_id}, sort_keys=True
    ).encode()
    members = [("capsule.json", capsule_bytes), ("capsule.json.sig", sig_bytes)]
    unlisted = []
    for name, data in extra_members or []:
        if name.startswith("!"):
            unlisted.append((name[1:], data))
        else:
            members.append((name, data))
    entries = [
        {
            "path": n,
            "sha256": hashlib.sha256(d).hexdigest(),
            "sizeBytes": len(d),
            "contentType": "application/octet-stream",
        }
        for n, d in members
    ]
    manifest_bytes = json.dumps({"capsuleSchemaVersion": "1.0", "entries": entries}, sort_keys=True).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, d in members + unlisted:
            zf.writestr(n, d)
        zf.writestr("manifest.json", manifest_bytes)
    return buf.getvalue()


def write_zip(tmp_path, data: bytes, name: str = "capsule.zip") -> str:
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def record_hash(rec: dict) -> str:
    """Independent re-derivation of the chain hash for fixture records."""
    canon = json.dumps(
        {
            "uuid": rec["uuid"],
            "workspace_id": rec["workspaceId"],
            "file_path": rec["filePath"],
            "inserted_code": rec.get("insertedCode") or "",
            "model_name": rec.get("modelName") or "",
            "prompt_sha256": rec.get("promptSha256") or "",
            "timestamp_iso": rec["timestampIso"],
            "prev_hash": rec.get("prevHash") or "",
        },
        sort_keys=True,
    )
    return hashlib.sha256(canon.encode()).hexdigest()


def make_record(uuid: str, prev: str | None, code: str = "x = 1", **kw) -> dict:
    rec = {
        "uuid": uuid,
        "workspaceId": "ws-test",
        "filePath": "f.py",
        "insertedCode": code,
        "modelName": "gpt-4o",
        "promptSha256": hashlib.sha256(b"p" + uuid.encode()).hexdigest(),
        "contentSha256": hashlib.sha256(code.encode()).hexdigest(),
        "timestampIso": "2026-06-26T00:00:00+00:00",
        "prevHash": prev,
        "lifecycleState": "active",
    }
    rec.update(kw)
    rec["recordHash"] = record_hash(rec)
    return rec


def make_signed_event(priv, key_id: str, rec: dict, event_type: str, *, issued_at=None, **overrides) -> dict:
    """A lifecycle event the way the backend emits it (statement + signature)."""
    commitment = {
        "prompt_sha256": rec["promptSha256"],
        "content_sha256": rec["contentSha256"],
        "fields_removed": ["prompt_messages"],
    }
    statement = {
        "claims": {
            "event_type": event_type,
            "reason": None,
            "policy_ref": None,
            "authorized_by": "tester",
            "commitment": commitment,
        },
        "issued_at": issued_at or datetime.now(UTC).isoformat(),
        "issuer": "lineagelens-attestation",
        "prev_hash": rec["recordHash"],
        "subject": {"id": rec["uuid"], "type": "record_lifecycle"},
        "workspace_id": rec["workspaceId"],
    }
    statement.update(overrides.pop("statement_overrides", {}))
    event = {
        "recordUuid": rec["uuid"],
        "eventType": event_type,
        "contentCommitment": commitment,
        "statement": statement,
        "signature": priv.sign(canonical(statement)).hex(),
        "publicKeyId": key_id,
        "signatureValid": True,
    }
    event.update(overrides)
    return event
