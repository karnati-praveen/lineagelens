"""Offline license verification for LineageLens paid tiers."""
from __future__ import annotations
import base64
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from cryptography.hazmat.primitives.asymmetric.ed25519 import (Ed25519PrivateKey, Ed25519PublicKey,)
logger = logging.getLogger(__name__)
LICENSE_PUBLIC_KEY_HEX = "0" * 64
_PLACEHOLDER_PUBLIC_KEY = "0" * 64
_ISSUER = "lineagelens-license"
PLAN_RANK: dict[str, int] = {"lite": 0, "plus": 1, "max": 2}
FREE_PLAN = "lite"
_MODE_CEILING: dict[str, str] = {"solo": "lite", "team": "plus", "enterprise": "max"}
@dataclass(frozen=True, slots=True)
class Entitlement:
    """The verified result of a license check (or the free default)."""
    plan: str
    seats: int
    customer: str
    expires: str | None
    licensed: bool
    reason: str = ""
    perpetual: bool = False
    subscription_lapsed: bool = False
    def allows(self, min_plan: str) -> bool:
        """True if this entitlement's plan meets or exceeds *min_plan* (ignores topology)."""
        return PLAN_RANK.get(self.plan, -1) >= PLAN_RANK.get(min_plan, 99)
FREE_ENTITLEMENT = Entitlement(plan=FREE_PLAN, seats=1, customer="", expires=None, licensed=False, reason="no license configured",)
def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)
def _canonical(statement: dict) -> bytes:
    """Deterministic bytes for signing/verification (sorted keys, compact separators)."""
    return json.dumps(statement, sort_keys=True, separators=(",", ":")).encode("utf-8")
def issue_license(*, plan: str, private_key_b64: str, seats: int = 0, customer: str = "", expires: str | None = None, issued: date | None = None, perpetual: bool = False,) -> str:
    """Mint a signed license key. Requires the vendor's private key seed (base64, 32 bytes)."""
    if plan not in PLAN_RANK:
        raise ValueError(f"plan must be one of {sorted(PLAN_RANK)}, got {plan!r}")
    if expires is not None:
        date.fromisoformat(expires)
    seed = base64.b64decode(private_key_b64)
    if len(seed) != 32:
        raise ValueError(f"private key seed must be 32 bytes, got {len(seed)}")
    private_key = Ed25519PrivateKey.from_private_bytes(seed)
    statement = {"customer": customer, "exp": expires, "iat": (issued or datetime.now(tz=UTC).date()).isoformat(), "iss": _ISSUER, "perpetual": bool(perpetual), "plan": plan, "seats": int(seats),}
    payload = _canonical(statement)
    signature = private_key.sign(payload)
    return f"{_b64url_encode(payload)}.{_b64url_encode(signature)}"
def public_key_hex_for(private_key_b64: str) -> str:
    """Return the hex public key for a private seed — used by the keygen tool."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    seed = base64.b64decode(private_key_b64)
    private_key = Ed25519PrivateKey.from_private_bytes(seed)
    return private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
def _active_public_key_hex() -> str:
    return (os.environ.get("LINEAGELENS_LICENSE_PUBLIC_KEY") or LICENSE_PUBLIC_KEY_HEX).strip()
def _free(reason: str) -> Entitlement:
    return Entitlement(plan=FREE_PLAN, seats=1, customer="", expires=None, licensed=False, reason=reason)
def verify_license(key: str, *, public_key_hex: str | None = None, today: date | None = None,) -> Entitlement:
    """Verify *key* against the vendor public key. Never raises — returns the free tier"""
    pub_hex = (public_key_hex or _active_public_key_hex()).strip()
    if not pub_hex or pub_hex == _PLACEHOLDER_PUBLIC_KEY:
        return _free("licensing not configured (public key is a placeholder)")
    raw = (key or "").strip()
    if raw.count(".") != 1:
        return _free("malformed license key")
    payload_b64, sig_b64 = raw.split(".", 1)
    try:
        payload_bytes = _b64url_decode(payload_b64)
        signature = _b64url_decode(sig_b64)
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
        public_key.verify(signature, payload_bytes)
        statement = json.loads(payload_bytes)
    except Exception:
        return _free("invalid license signature")
    if statement.get("iss") != _ISSUER:
        return _free("unknown license issuer")
    plan = statement.get("plan")
    if plan not in PLAN_RANK:
        return _free(f"unknown plan {plan!r}")
    perpetual = bool(statement.get("perpetual", False))
    expires = statement.get("exp")
    if expires:
        try:
            exp_date = date.fromisoformat(expires)
        except (TypeError, ValueError):
            return _free("malformed expiry date")
        if (today or datetime.now(tz=UTC).date()) > exp_date:
            if perpetual:
                return Entitlement(plan=plan, seats=int(statement.get("seats", 0)), customer=str(statement.get("customer", "")), expires=expires, licensed=True, perpetual=True, subscription_lapsed=True, reason=f"subscription lapsed on {expires}; perpetual feature unlock honored",)
            return _free(f"license expired on {expires}")
    return Entitlement(plan=plan, seats=int(statement.get("seats", 0)), customer=str(statement.get("customer", "")), expires=expires, licensed=True, perpetual=perpetual, reason="",)
@lru_cache(maxsize=1)
def load_entitlement() -> Entitlement:
    """Load and verify the active license from the environment (cached)."""
    key = os.environ.get("LINEAGELENS_LICENSE", "").strip()
    if not key:
        path = os.environ.get("LINEAGELENS_LICENSE_FILE", "").strip()
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    key = handle.read().strip()
            except OSError as exc:
                logger.warning("Could not read LINEAGELENS_LICENSE_FILE %s: %s", path, exc)
    if not key:
        return FREE_ENTITLEMENT
    entitlement = verify_license(key)
    if not entitlement.licensed:
        logger.warning("LineageLens license present but not valid: %s", entitlement.reason)
    else:
        logger.info("LineageLens %s license active (customer=%s, expires=%s)", entitlement.plan, entitlement.customer or "n/a", entitlement.expires or "perpetual",)
    return entitlement
def effective_plan(entitlement: Entitlement, backend_mode: str) -> str:
    """The lesser of the licensed plan and what the deployed infrastructure can run."""
    ceiling = _MODE_CEILING.get(backend_mode, "plus")
    if PLAN_RANK.get(entitlement.plan, 0) <= PLAN_RANK[ceiling]:
        return entitlement.plan
    return ceiling
