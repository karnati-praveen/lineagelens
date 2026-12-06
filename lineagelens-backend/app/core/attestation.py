from __future__ import annotations
import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
logger = logging.getLogger(__name__)
_DERIVE_SALT = b"lineagelens-attestation-signing-v1"
_ISSUER = "lineagelens-attestation"
@dataclass(frozen=True, slots=True)
class SignedAttestation:
    statement: dict
    signature: str
    public_key_id: str
@lru_cache(maxsize=1)
def _load_private_key() -> Ed25519PrivateKey:
    """Load the Ed25519 private key from ATTESTATION_SIGNING_KEY or derive from JWT_SECRET_KEY."""
    raw_b64 = os.environ.get("ATTESTATION_SIGNING_KEY", "").strip()
    if raw_b64:
        try:
            seed = base64.b64decode(raw_b64)
            if len(seed) != 32:
                raise ValueError(f"Expected 32 raw bytes after base64 decode, got {len(seed)}")
            return Ed25519PrivateKey.from_private_bytes(seed)
        except Exception as exc:
            raise RuntimeError(f"ATTESTATION_SIGNING_KEY is invalid: {exc}") from exc
    jwt_secret = os.environ.get("JWT_SECRET_KEY", "").strip()
    if not jwt_secret:
        raise RuntimeError("ATTESTATION_SIGNING_KEY (or JWT_SECRET_KEY as fallback) must be set " "to enable attestation signing.")
    logger.warning("ATTESTATION_SIGNING_KEY is not set — deriving a deterministic dev key from " "JWT_SECRET_KEY. Set ATTESTATION_SIGNING_KEY explicitly in production.")
    seed = hashlib.pbkdf2_hmac("sha256", jwt_secret.encode(), _DERIVE_SALT, iterations=100_000, dklen=32,)
    return Ed25519PrivateKey.from_private_bytes(seed)
def _get_public_key_id(private_key: Ed25519PrivateKey) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    pub_bytes = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return hashlib.sha256(pub_bytes).hexdigest()[:16]
def get_public_key_hex() -> str:
    """Return the hex-encoded raw (32-byte) public key for external verification."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    pk = _load_private_key()
    return pk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
def get_current_public_key_id() -> str:
    """Return the public_key_id of the currently active signing key."""
    return _get_public_key_id(_load_private_key())
def sign_detached(data: bytes) -> tuple[str, str]:
    """Sign arbitrary bytes with the Ed25519 attestation key."""
    private_key = _load_private_key()
    sig = private_key.sign(data)
    return sig.hex(), _get_public_key_id(private_key)
def verify_detached(data: bytes, signature_hex: str, public_key_id: str | None = None, *, registry: dict[str, KeyRecord] | None = None, at: datetime | None = None,) -> bool:
    """Verify a detached Ed25519 signature over *data*. Returns False, never raises."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        if public_key_id is None:
            pub_key = _load_private_key().public_key()
        else:
            record = (registry if registry is not None else _registry()).get(public_key_id)
            if record is None or key_status_at(record, at) != "valid":
                return False
            pub_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(record.public_key_hex))
        pub_key.verify(bytes.fromhex(signature_hex), data)
        return True
    except Exception:
        return False
def build_attestation(subject_type: str, subject_id: str, claims: dict, *, workspace_id: str, prev_hash: str | None = None,) -> dict:
    """Build a canonical (unsigned) attestation statement."""
    return {"claims": claims, "issued_at": datetime.now(tz=UTC).isoformat(), "issuer": _ISSUER, "prev_hash": prev_hash or "", "subject": {"id": subject_id, "type": subject_type}, "workspace_id": workspace_id,}
def sign_attestation(statement: dict) -> SignedAttestation:
    """Sign *statement* with the loaded Ed25519 private key and return a SignedAttestation."""
    private_key = _load_private_key()
    canonical = json.dumps(statement, sort_keys=True, default=str).encode()
    sig_bytes = private_key.sign(canonical)
    return SignedAttestation(statement=statement, signature=sig_bytes.hex(), public_key_id=_get_public_key_id(private_key),)
@dataclass(frozen=True, slots=True)
class KeyRecord:
    public_key_id: str
    public_key_hex: str
    valid_from: str | None = None
    valid_until: str | None = None
    compromised_at: str | None = None
    status: str = "active"
def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
@lru_cache(maxsize=1)
def _registry() -> dict[str, KeyRecord]:
    """Public-key registry keyed by public_key_id (env + current active key)."""
    records: dict[str, KeyRecord] = {}
    raw = os.environ.get("ATTESTATION_KEY_REGISTRY", "").strip()
    if raw:
        try:
            for entry in json.loads(raw):
                rec = KeyRecord(public_key_id=str(entry["publicKeyId"]), public_key_hex=str(entry["publicKeyHex"]), valid_from=entry.get("validFrom"), valid_until=entry.get("validUntil"), compromised_at=entry.get("compromisedAt"), status=entry.get("status", "active"),)
                records[rec.public_key_id] = rec
        except Exception as exc:
            logger.error("Failed to parse ATTESTATION_KEY_REGISTRY: %s", exc)
    try:
        pk = _load_private_key()
        cur_id = _get_public_key_id(pk)
        records.setdefault(cur_id, KeyRecord(public_key_id=cur_id, public_key_hex=get_public_key_hex(), status="active"),)
    except Exception:
        pass
    return records
def _registry_clear_cache() -> None:
    _registry.cache_clear()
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
def key_status_at(record: KeyRecord, at: datetime | None) -> str:
    """Return the key's trust status at time *at*: valid | not_yet_valid | expired | compromised | retired."""
    moment = at or datetime.now(tz=UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return evaluate_key_status(record.status, moment, _parse_ts(record.compromised_at), _parse_ts(record.valid_from), _parse_ts(record.valid_until),)
def verify_attestation_detailed(signed: SignedAttestation, *, at: datetime | None = None, registry_override: dict[str, KeyRecord] | None = None,) -> dict:
    """Verify signature + key trust state. Returns a dict; never raises."""
    canonical = json.dumps(signed.statement, sort_keys=True, default=str).encode()
    moment = at or _parse_ts((signed.statement or {}).get("issued_at"))
    registry = registry_override if registry_override is not None else _registry()
    record = registry.get(signed.public_key_id)
    if record is not None:
        pub_hex = record.public_key_hex
    else:
        try:
            pub_hex = get_public_key_hex()
        except Exception:
            return {"valid": False, "signatureValid": False, "keyStatus": "unknown_key", "publicKeyId": signed.public_key_id, "reason": "no key available"}
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
        pub.verify(bytes.fromhex(signed.signature), canonical)
        signature_valid = True
    except Exception:
        signature_valid = False
    if not signature_valid:
        return {"valid": False, "signatureValid": False, "keyStatus": "n/a", "publicKeyId": signed.public_key_id, "reason": "signature mismatch"}
    status = key_status_at(record, moment) if record is not None else "valid"
    valid = status == "valid"
    return {"valid": valid, "signatureValid": True, "keyStatus": status, "publicKeyId": signed.public_key_id, "reason": "" if valid else f"key status: {status}",}
def verify_attestation(signed: SignedAttestation, *, at: datetime | None = None) -> bool:
    """Verify the Ed25519 signature *and* key trust state. False (never raises) on failure."""
    return verify_attestation_detailed(signed, at=at)["valid"]
def _key_record_from_row(row: object) -> KeyRecord:
    return KeyRecord(public_key_id=row.public_key_id, public_key_hex=row.public_key_hex, valid_from=row.valid_from.isoformat() if row.valid_from else None, valid_until=row.valid_until.isoformat() if row.valid_until else None, compromised_at=row.compromised_at.isoformat() if row.compromised_at else None, status=row.status,)
async def load_registry_from_db(session) -> dict[str, KeyRecord]:
    """Return the merged (DB + env + current key) registry."""
    from sqlalchemy import select
    from app.db.models import AttestationKey
    merged = dict(_registry())
    result = await session.execute(select(AttestationKey))
    for row in result.scalars().all():
        merged[row.public_key_id] = _key_record_from_row(row)
    return merged
async def register_key(
    session,
    *,
    public_key_id: str,
    public_key_hex: str,
    valid_from: datetime | None = None,
    label: str | None = None,
) -> "AttestationKey":  # noqa: F821 - forward ref, imported lazily below
    """Register a new signing key for rotation. Returns the created row."""
    from app.db.models import AttestationKey
    row = AttestationKey(public_key_id=public_key_id, public_key_hex=public_key_hex, valid_from=valid_from, label=label, status="active",)
    session.add(row)
    await session.flush()
    return row
async def revoke_key(
    session,
    public_key_id: str,
    *,
    reason: str,
    revoked_by: str,
) -> "AttestationKey":  # noqa: F821
    """Mark a key compromised at the current time. Raises ValueError if unknown."""
    from sqlalchemy import select
    from app.db.models import AttestationKey
    result = await session.execute(select(AttestationKey).where(AttestationKey.public_key_id == public_key_id))
    row = result.scalar_one_or_none()
    if row is None:
        raise ValueError(f"Unknown public_key_id: {public_key_id!r}")
    row.status = "compromised"
    row.compromised_at = datetime.now(tz=UTC)
    row.revocation_reason = reason
    row.revoked_by = revoked_by
    await session.flush()
    return row
async def verify_attestation_with_db_registry(session, signed: SignedAttestation, *, at: datetime | None = None,) -> dict:
    """Verify *signed* against the merged DB + env + current-key registry."""
    registry = await load_registry_from_db(session)
    detail = verify_attestation_detailed(signed, at=at, registry_override=registry)
    record = registry.get(signed.public_key_id)
    try:
        detail["publicKeyHex"] = record.public_key_hex if record is not None else get_public_key_hex()
    except Exception:
        detail["publicKeyHex"] = None
    return detail
def verify_customer_countersignature(payload_canonical: bytes, customer_public_key_hex: str, customer_signature_hex: str,) -> bool:
    """Verify a customer-supplied Ed25519 countersignature. False, never raises."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(customer_public_key_hex))
        pub.verify(bytes.fromhex(customer_signature_hex), payload_canonical)
        return True
    except Exception:
        return False
