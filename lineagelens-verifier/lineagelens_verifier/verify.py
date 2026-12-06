from __future__ import annotations
"""Standalone offline verifier for LineageLens Evidence Capsules (PART 5 #52).

Deliberately has exactly one third-party dependency (cryptography, for
Ed25519 verify) and zero coupling to the LineageLens backend — no database,
no network call, no license, no shared secret. Everything it needs to verify
a capsule's *integrity* travels inside the capsule: the signed document, its
manifest, and the key registry snapshot at generation time.

Integrity is not authenticity. A capsule's own embedded keyRegistry can never
establish who signed it — anyone can mint a key, embed it and self-sign. The
signer's identity is therefore only established against an **out-of-band trust
anchor** (``trusted_keys``: e.g. the release key-registry JSON you obtained
from the vendor through a separate channel). Without an anchor the verifier
still checks every integrity property but reports ``valid_unanchored`` and
never ``valid``.

The Ed25519 verify and hash-chain recomputation below are intentionally
re-implemented here rather than imported from the backend (small, ~10-20
lines each) — that duplication is what lets this tool keep working after
every other LineageLens service, and the company itself, is gone. A
round-trip test (tests/test_capsule_verifier_roundtrip.py, backend-side)
guards the two independent implementations from drifting apart.
"""
import hashlib
import json
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Mapping
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
VERIFIER_VERSION = "1.1.0"
SUPPORTED_CAPSULE_SCHEMA_VERSIONS = frozenset({"1.0"})
STATUS_VALID = "valid"
STATUS_VALID_WITH_REDACTIONS = "valid_with_redactions"
STATUS_VALID_BUT_INCOMPLETE = "valid_but_incomplete"
STATUS_VALID_UNANCHORED = "valid_unanchored"
STATUS_UNTRUSTED_KEY = "untrusted_key"
STATUS_UNVERIFIABLE = "unverifiable"
STATUS_TAMPERED = "tampered"
STATUS_UNSUPPORTED_SCHEMA = "unsupported_schema"
STATUS_EXPIRED_OR_COMPROMISED_KEY = "expired_or_compromised_key"
ANCHORED_OK_STATUSES = frozenset({STATUS_VALID, STATUS_VALID_WITH_REDACTIONS})
@dataclass
class VerificationResult:
    status: str
    manifest_ok: bool = False
    signature_ok: bool = False
    chain_ok: bool = False
    key_trust_ok: bool = False
    anchored: bool = False
    details: list[str] = field(default_factory=list)
    def to_dict(self) -> dict:
        return {"status": self.status, "manifestOk": self.manifest_ok, "signatureOk": self.signature_ok, "chainOk": self.chain_ok, "keyTrustOk": self.key_trust_ok, "anchored": self.anchored, "details": self.details,}
def load_trusted_keys(source: Any) -> dict[str, dict]:
    """Normalise an out-of-band trust anchor into ``{publicKeyId: record}``."""
    if isinstance(source, Mapping) and isinstance(source.get("keys"), list):
        source = source["keys"]
    out: dict[str, dict] = {}
    if isinstance(source, list):
        for rec in source:
            if not isinstance(rec, Mapping) or not isinstance(rec.get("publicKeyId"), str) or not isinstance(rec.get("publicKeyHex"), str):
                raise ValueError("trust anchor entries need string publicKeyId and publicKeyHex")
            out[rec["publicKeyId"]] = dict(rec)
        return out
    if isinstance(source, Mapping):
        for key_id, value in source.items():
            if not isinstance(key_id, str):
                raise ValueError("trust anchor mapping must be keyed by publicKeyId")
            if isinstance(value, str):
                out[key_id] = {"publicKeyId": key_id, "publicKeyHex": value}
            elif isinstance(value, Mapping) and isinstance(value.get("publicKeyHex"), str):
                out[key_id] = {"publicKeyId": key_id, **value}
            else:
                raise ValueError("trust anchor mapping must be {publicKeyId: publicKeyHex | record}")
        return out
    raise ValueError("unrecognised trust anchor format")
_MAX_CAPSULE_FILES = 10_000
_MAX_CAPSULE_FILE_BYTES = 10 * 1024 * 1024
_MAX_CAPSULE_TOTAL_BYTES = 100 * 1024 * 1024
def load_capsule(path: str) -> tuple[dict, dict, str, str, dict[str, bytes]]:
    """Open a capsule zip. Returns (capsule_json, manifest_json, signature_hex,"""
    files: dict[str, bytes] = {}
    total = 0
    with zipfile.ZipFile(path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_CAPSULE_FILES:
            raise ValueError(f"capsule has too many files: {len(infos)}")
        names = [i.filename for i in infos]
        if len(set(names)) != len(names):
            dupes = sorted({n for n in names if names.count(n) > 1})
            raise ValueError(f"capsule has duplicate member names: {dupes!r}")
        for info in infos:
            if info.file_size > _MAX_CAPSULE_FILE_BYTES:
                raise ValueError(f"capsule member {info.filename!r} exceeds size cap")
        if sum(i.file_size for i in infos) > _MAX_CAPSULE_TOTAL_BYTES:
            raise ValueError("capsule exceeds total size cap")
        for info in infos:
            data = zf.read(info.filename)
            total += len(data)
            if total > _MAX_CAPSULE_TOTAL_BYTES:
                raise ValueError("capsule exceeds total size cap")
            files[info.filename] = data
    for required in ("capsule.json", "capsule.json.sig", "manifest.json"):
        if required not in files:
            raise ValueError(f"{required} missing from archive")
    capsule_json = json.loads(files["capsule.json"])
    sig_doc = json.loads(files["capsule.json.sig"])
    manifest_json = json.loads(files["manifest.json"])
    if not isinstance(capsule_json, dict) or not isinstance(sig_doc, dict) or not isinstance(manifest_json, dict):
        raise ValueError("capsule.json, capsule.json.sig and manifest.json must be JSON objects")
    if not isinstance(sig_doc.get("signature"), str) or not isinstance(sig_doc.get("publicKeyId"), str):
        raise ValueError("capsule.json.sig must contain string 'signature' and 'publicKeyId'")
    manifest_files = {k: v for k, v in files.items() if k != "manifest.json"}
    return capsule_json, manifest_json, sig_doc["signature"], sig_doc["publicKeyId"], manifest_files
def diff_manifest(actual: Mapping[str, tuple[str, int]], entries: list[tuple[str, str, int]],) -> list[str]:
    """Pure core of manifest verification."""
    problems: list[str] = []
    entry_paths = {p for p, _, _ in entries}
    for path, sha, size in entries:
        got = actual.get(path)
        if got is None:
            problems.append(f"manifest lists {path!r} but it is missing from the archive")
            continue
        if got[0] != sha:
            problems.append(f"{path!r} sha256 mismatch: manifest says {sha}, actual {got[0]}")
        if got[1] != size:
            problems.append(f"{path!r} size mismatch")
    for path in actual:
        if path not in entry_paths:
            problems.append(f"{path!r} present in archive but not listed in manifest")
    return problems
def verify_manifest(files: dict[str, bytes], manifest: dict) -> tuple[bool, list[str]]:
    """Recompute SHA-256 of every archive member and compare to the manifest."""
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list):
        return False, ["manifest has no 'entries' list"]
    malformed: list[str] = []
    entries: list[tuple[str, str, int]] = []
    for idx, e in enumerate(raw_entries):
        if (isinstance(e, dict) and isinstance(e.get("path"), str) and isinstance(e.get("sha256"), str) and isinstance(e.get("sizeBytes"), int) and not isinstance(e.get("sizeBytes"), bool)):
            entries.append((e["path"], e["sha256"], e["sizeBytes"]))
        else:
            malformed.append(f"manifest entry #{idx} is malformed")
    actual = {p: (hashlib.sha256(c).hexdigest(), len(c)) for p, c in files.items()}
    problems = [*malformed, *diff_manifest(actual, entries)]
    return (len(problems) == 0, problems)
def _canonical_json(obj: object) -> bytes:
    """Must match the backend's canonicalisation exactly: sort_keys, default=str,"""
    return json.dumps(obj, sort_keys=True, default=str).encode()
def _verify_ed25519(message: bytes, signature_hex: str, public_key_hex: str) -> bool:
    try:
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        pub.verify(bytes.fromhex(signature_hex), message)
        return True
    except Exception:
        return False
def verify_signature(capsule_json: dict, signature_hex: str, public_key_hex: str) -> bool:
    """Verify a detached Ed25519 signature over the canonical capsule JSON."""
    return _verify_ed25519(_canonical_json(capsule_json), signature_hex, public_key_hex)
def _parse_ts(value: object) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
def evaluate_key_status(status, moment, compromised_at, valid_from, valid_until) -> str:
    """Pure decision tree for a key's trust status at ``moment``."""
    if status == "retired":
        return "retired"
    if status == "compromised" and compromised_at is None:
        return "compromised"
    if compromised_at is not None and moment >= compromised_at:
        return "compromised"
    if valid_from is not None and moment < valid_from:
        return "not_yet_valid"
    if valid_until is not None and moment > valid_until:
        return "expired"
    return "valid"
def _record_status_at(record: Mapping, moment: datetime) -> str:
    return evaluate_key_status(record.get("status"), moment, _parse_ts(record.get("compromisedAt")), _parse_ts(record.get("validFrom")), _parse_ts(record.get("validUntil")),)
def _embedded_record(capsule_json: dict, public_key_id: str) -> Mapping | None:
    for r in capsule_json.get("keyRegistry") or []:
        if isinstance(r, Mapping) and r.get("publicKeyId") == public_key_id:
            return r
    return None
def _resolve_key(capsule_json: dict, public_key_id: str, trusted_keys: Mapping[str, Mapping] | None) -> tuple[Mapping | None, Mapping | None]:
    """Return (record used to verify, embedded record)."""
    embedded = _embedded_record(capsule_json, public_key_id)
    if trusted_keys is None:
        return embedded, embedded
    anchor = trusted_keys.get(public_key_id)
    if anchor is None:
        return None, embedded
    if embedded is not None and embedded.get("publicKeyHex") not in (None, anchor.get("publicKeyHex")):
        return None, embedded
    return anchor, embedded
def key_status_at_moment(capsule_json: dict, public_key_id: str, moment: datetime | None, trusted_keys: Mapping[str, Mapping] | None = None,) -> str:
    """Trust status of ``public_key_id`` at ``moment``: valid | not_yet_valid |"""
    if moment is None:
        return "unknown_key"
    record, embedded = _resolve_key(capsule_json, public_key_id, trusted_keys)
    if record is None:
        return "unknown_key"
    verdict = _record_status_at(record, moment)
    if verdict == "valid" and trusted_keys is not None and embedded is not None and embedded is not record:
        verdict = _record_status_at(embedded, moment)
    return verdict
def verify_key_trust(capsule_json: dict, public_key_id: str, trusted_public_keys: Mapping[str, Any] | None = None,) -> str:
    """Return the signing key's trust status *at the capsule's own generatedAt*."""
    anchors = load_trusted_keys(trusted_public_keys) if trusted_public_keys is not None else None
    return key_status_at_moment(capsule_json, public_key_id, _parse_ts(capsule_json.get("generatedAt")), anchors)
def _compute_record_hash(*, record_uuid: str, workspace_id: str, file_path: str, inserted_code: str | None, model_name: str | None, prompt_sha256: str | None, timestamp_iso: str, prev_hash: str | None,) -> str:
    """Re-implementation of app.services.integrity_service.compute_record_hash."""
    canonical = json.dumps({"uuid": record_uuid, "workspace_id": workspace_id, "file_path": file_path, "inserted_code": inserted_code or "", "model_name": model_name or "", "prompt_sha256": prompt_sha256 or "", "timestamp_iso": timestamp_iso, "prev_hash": prev_hash or "",}, sort_keys=True,)
    return hashlib.sha256(canonical.encode()).hexdigest()
def _event_problem(event: Mapping, rec: Mapping, expected_type: str, capsule_json: dict, trusted_keys: Mapping[str, Mapping] | None,) -> str | None:
    """Verify one lifecycle event against its record. None if valid, else why not."""
    statement = event.get("statement")
    if not isinstance(statement, Mapping):
        return "lifecycle event carries no signed statement"
    key_id = event.get("publicKeyId")
    if not isinstance(key_id, str):
        return "lifecycle event names no signing key"
    record, _embedded = _resolve_key(capsule_json, key_id, trusted_keys)
    if record is None or not isinstance(record.get("publicKeyHex"), str):
        return f"lifecycle event signing key {key_id!r} is not trusted/known"
    if not _verify_ed25519(_canonical_json(statement), str(event.get("signature")), record["publicKeyHex"]):
        return "lifecycle event signature does not verify"
    issued = _parse_ts(statement.get("issued_at"))
    key_state = key_status_at_moment(capsule_json, key_id, issued, trusted_keys)
    if key_state != "valid":
        return f"lifecycle event signing key was {key_state} when the event was issued"
    subject = statement.get("subject") if isinstance(statement.get("subject"), Mapping) else {}
    claims = statement.get("claims") if isinstance(statement.get("claims"), Mapping) else {}
    commitment = claims.get("commitment") if isinstance(claims.get("commitment"), Mapping) else {}
    column_commitment = event.get("contentCommitment") if isinstance(event.get("contentCommitment"), Mapping) else {}
    checks = {
        "subject id": subject.get("id") == rec.get("uuid"),
        "workspace": statement.get("workspace_id") == rec.get("workspaceId"),
        "chain hash": statement.get("prev_hash") == (rec.get("recordHash") or ""),
        "event type": claims.get("event_type") == expected_type and event.get("eventType") == expected_type,
        "prompt commitment": commitment.get("prompt_sha256") == rec.get("promptSha256")
        and column_commitment.get("prompt_sha256") == commitment.get("prompt_sha256"),
        "content commitment": commitment.get("content_sha256") == rec.get("contentSha256")
        and column_commitment.get("content_sha256") == commitment.get("content_sha256"),
    }
    bad = [name for name, ok in checks.items() if not ok]
    if bad:
        return "signed statement does not bind this record (" + ", ".join(bad) + ")"
    return None
def verify_chain(capsule_json: dict, trusted_keys: Mapping[str, Mapping] | None = None,) -> tuple[bool, bool, list[str], bool]:
    """Recompute the recordChain hash linkage."""
    records = capsule_json.get("recordChain") or []
    lifecycle_events = capsule_json.get("lifecycleEvents") or []
    scope = capsule_json.get("scope") if isinstance(capsule_json.get("scope"), Mapping) else {}
    partial_scope = bool(scope.get("recordUuids") or scope.get("dateFrom") or scope.get("dateTo"))
    problems: list[str] = []
    has_redactions = False
    incomplete = partial_scope
    ok = True
    prev_record: Mapping | None = None
    seen: set[str] = set()
    if not isinstance(records, list) or not isinstance(lifecycle_events, list):
        return False, False, ["recordChain / lifecycleEvents must be lists"], False
    for rec in records:
        try:
            uid = str(rec["uuid"])
            if uid in seen:
                ok = False
                problems.append(f"record {uid} appears twice in the chain")
            seen.add(uid)
            lifecycle_state = rec.get("lifecycleState", "active")
            if lifecycle_state in ("redacted", "deleted"):
                has_redactions = True
                expected_type = "deletion" if lifecycle_state == "deleted" else "redaction"
                matching = [e for e in lifecycle_events if isinstance(e, Mapping) and e.get("recordUuid") == uid and e.get("eventType") == expected_type]
                why = "no matching lifecycle event"
                if matching:
                    why = _event_problem(matching[-1], rec, expected_type, capsule_json, trusted_keys)
                if why is not None:
                    ok = False
                    problems.append(f"record {uid} is {lifecycle_state} but its lifecycle event is invalid ({why}) — possible tampering")
            if lifecycle_state != "deleted":
                expected_hash = _compute_record_hash(record_uuid=uid, workspace_id=rec["workspaceId"], file_path=rec["filePath"], inserted_code=rec.get("insertedCode"), model_name=rec.get("modelName"), prompt_sha256=rec.get("promptSha256"), timestamp_iso=rec["timestampIso"], prev_hash=rec.get("prevHash"),)
                if expected_hash != rec.get("recordHash"):
                    ok = False
                    problems.append(f"record {uid} hash mismatch — possible tampering")
            expected_prev = None if prev_record is None else prev_record.get("recordHash")
            if rec.get("prevHash") != expected_prev:
                if not partial_scope:
                    ok = False
                    problems.append(f"record {uid} chain break — prevHash does not link")
            prev_record = rec
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            ok = False
            problems.append(f"malformed record in recordChain ({type(exc).__name__}: {exc})")
            prev_record = rec if isinstance(rec, Mapping) else None
    return ok, has_redactions, problems, incomplete
def _finalize(*, manifest_ok: bool, chain_ok: bool, key_status: str, has_redactions: bool, incomplete: bool, anchored: bool,) -> str:
    """Status precedence: tampered > untrusted/expired key > incomplete >"""
    if not manifest_ok or not chain_ok:
        return STATUS_TAMPERED
    if key_status != "valid":
        return STATUS_EXPIRED_OR_COMPROMISED_KEY
    if incomplete:
        return STATUS_VALID_BUT_INCOMPLETE
    if not anchored:
        return STATUS_VALID_UNANCHORED
    return STATUS_VALID_WITH_REDACTIONS if has_redactions else STATUS_VALID
def verify_capsule(path: str, *, trusted_keys: Mapping[str, Any] | None = None,) -> VerificationResult:
    """Verify a capsule zip end-to-end, fully offline. Never raises."""
    try:
        anchors = load_trusted_keys(trusted_keys) if trusted_keys is not None else None
        return _verify_capsule(path, anchors)
    except Exception as exc:
        return VerificationResult(status=STATUS_UNVERIFIABLE, details=[f"verification error: {type(exc).__name__}: {exc}"])
def _verify_capsule(path: str, anchors: Mapping[str, Mapping] | None) -> VerificationResult:
    try:
        capsule_json, manifest_json, signature_hex, public_key_id, files = load_capsule(path)
    except Exception as exc:
        return VerificationResult(status=STATUS_UNVERIFIABLE, details=[f"failed to open capsule: {exc}"])
    anchored = anchors is not None
    schema_version = capsule_json.get("capsuleSchemaVersion")
    if schema_version not in SUPPORTED_CAPSULE_SCHEMA_VERSIONS:
        return VerificationResult(status=STATUS_UNSUPPORTED_SCHEMA, anchored=anchored, details=[f"capsuleSchemaVersion {schema_version!r} is not supported by verifier {VERIFIER_VERSION}"],)
    manifest_ok, manifest_problems = verify_manifest(files, manifest_json)
    key_record, _embedded = _resolve_key(capsule_json, public_key_id, anchors)
    if anchored and key_record is None:
        return VerificationResult(status=STATUS_UNTRUSTED_KEY, manifest_ok=manifest_ok, anchored=True, details=[*manifest_problems, f"signing key {public_key_id!r} is not in the supplied trust anchor " "(or its embedded copy disagrees with the anchor)",],)
    public_key_hex = key_record.get("publicKeyHex") if key_record is not None else None
    if not isinstance(public_key_hex, str):
        return VerificationResult(status=STATUS_UNVERIFIABLE, manifest_ok=manifest_ok, anchored=anchored, details=[*manifest_problems, f"signing key {public_key_id!r} not found in capsule's keyRegistry"],)
    signature_ok = verify_signature(capsule_json, signature_hex, public_key_hex)
    if not signature_ok:
        return VerificationResult(status=STATUS_TAMPERED, manifest_ok=manifest_ok, signature_ok=False, anchored=anchored, details=[*manifest_problems, "signature does not verify against capsule.json content"],)
    key_status = verify_key_trust(capsule_json, public_key_id, anchors)
    key_trust_ok = key_status == "valid"
    chain_ok, has_redactions, chain_problems, incomplete = verify_chain(capsule_json, anchors)
    details = [*manifest_problems, *chain_problems]
    if not key_trust_ok:
        details.append(f"signing key trust status at generation time: {key_status}")
    if incomplete:
        details.append("capsule is a partial scope: hash chain verified within the records present " "but is not contiguous with the rest of the workspace")
    if not anchored:
        details.append("UNANCHORED: integrity checks passed but no out-of-band trust anchor was supplied, " "so the signer's identity is NOT established (the capsule's embedded keyRegistry " "can be forged). Pass --trusted-keys <release key registry>.")
    if has_redactions:
        details.append("capsule contains redacted/deleted records with valid signed lifecycle events")
    return VerificationResult(status=_finalize(manifest_ok=manifest_ok, chain_ok=chain_ok, key_status=key_status, has_redactions=has_redactions, incomplete=incomplete, anchored=anchored,), manifest_ok=manifest_ok, signature_ok=signature_ok, chain_ok=chain_ok, key_trust_ok=key_trust_ok, anchored=anchored, details=details,)
@dataclass
class AibomVerification:
    status: str
    anchored: bool = False
    signature_ok: bool = False
    details: list[str] = field(default_factory=list)
def verify_aibom(doc: dict, *, trusted_keys: Mapping[str, Any] | None = None) -> AibomVerification:
    """Verify an AI-BOM's Ed25519 signature offline."""
    try:
        anchors = load_trusted_keys(trusted_keys) if trusted_keys is not None else None
        sig_block = doc.get("signature") or {}
        ed = sig_block.get("ed25519") or {}
        sig_hex, key_id = ed.get("value"), ed.get("publicKeyId")
        if not isinstance(sig_hex, str) or not isinstance(key_id, str):
            return AibomVerification(STATUS_UNVERIFIABLE, details=["document has no Ed25519 signature block"])
        if anchors is not None:
            anchor = anchors.get(key_id)
            embedded_hex = ed.get("publicKeyHex")
            if anchor is None or embedded_hex not in (None, anchor.get("publicKeyHex")):
                return AibomVerification(STATUS_UNTRUSTED_KEY, anchored=True, details=[f"signing key {key_id!r} is not in the trust anchor"])
            key_hex = anchor["publicKeyHex"]
        else:
            key_hex = ed.get("publicKeyHex")
            if not isinstance(key_hex, str):
                return AibomVerification(STATUS_UNVERIFIABLE, details=["no embedded public key and no trust anchor"])
        body = {k: v for k, v in doc.items() if k != "signature"}
        if not _verify_ed25519(_canonical_json(body), sig_hex, key_hex):
            return AibomVerification(STATUS_TAMPERED, anchored=anchors is not None, details=["Ed25519 signature does not verify"])
        if anchors is None:
            return AibomVerification(STATUS_VALID_UNANCHORED, signature_ok=True, details=["UNANCHORED: signature verifies against the embedded key only; signer identity not established"],)
        return AibomVerification(STATUS_VALID, anchored=True, signature_ok=True)
    except Exception as exc:
        return AibomVerification(STATUS_UNVERIFIABLE, details=[f"verification error: {type(exc).__name__}: {exc}"])
