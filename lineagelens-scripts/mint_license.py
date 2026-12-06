#!/usr/bin/env python3
"""Vendor-side LineageLens license tool (keygen | mint | verify)."""
from __future__ import annotations
import argparse, base64, os, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
DEFAULT_LICENSE_DAYS = 30
_BACKEND = Path(__file__).resolve().parent.parent / "lineagelens-backend"
if str(_BACKEND) not in sys.path: sys.path.insert(0, str(_BACKEND))
from app.core.license import issue_license, public_key_hex_for, verify_license  # noqa: E402
def _resolve_private_key(arg_key: str | None) -> str:
    key = (arg_key or os.environ.get("LICENSE_SIGNING_KEY") or "").strip()
    if not key: sys.exit("No private key. Set LICENSE_SIGNING_KEY or pass --key.")
    return key
def cmd_keygen(_: argparse.Namespace) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    pk = Ed25519PrivateKey.generate()
    seed = pk.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub = pk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    print("# LineageLens license keypair", datetime.now(tz=UTC).isoformat())
    print("PRIVATE KEY:", base64.b64encode(seed).decode(), "\nPUBLIC KEY:", pub.hex())
def cmd_mint(args: argparse.Namespace) -> None:
    pk = _resolve_private_key(args.key)
    expires = args.exp or ((datetime.now(tz=UTC).date() + timedelta(days=args.days)).isoformat() if args.days else None)
    key = issue_license(plan=args.plan, seats=args.seats, customer=args.customer, expires=expires, private_key_b64=pk)
    ent = verify_license(key, public_key_hex=public_key_hex_for(pk))
    print(f"# Minted verified={ent.licensed} plan={ent.plan} seats={ent.seats or 'unlimited'} customer={ent.customer or 'n/a'} expires={ent.expires or 'perpetual'}\n{key}")
def cmd_verify(args: argparse.Namespace) -> None:
    ent = verify_license(args.key, public_key_hex=args.public_key)
    print(f"licensed={ent.licensed} plan={ent.plan} seats={ent.seats or 'unlimited'} customer={ent.customer or 'n/a'} expires={ent.expires or 'perpetual'}")
    if not ent.licensed: print(f"reason={ent.reason}"); sys.exit(1)
def main() -> None:
    p = argparse.ArgumentParser(description="LineageLens vendor license tool.")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("keygen", help="Generate Ed25519 keypair.").set_defaults(func=cmd_keygen)
    m = sub.add_parser("mint", help="Mint signed license key."); m.set_defaults(func=cmd_mint)
    m.add_argument("--plan", required=True, choices=["lite", "plus", "max"]); m.add_argument("--seats", type=int, default=0)
    m.add_argument("--customer", default=""); m.add_argument("--days", type=int, default=DEFAULT_LICENSE_DAYS)
    m.add_argument("--exp", default=""); m.add_argument("--key", default="")
    v = sub.add_parser("verify", help="Verify license key."); v.set_defaults(func=cmd_verify)
    v.add_argument("--key", required=True); v.add_argument("--public-key", default=None)
    args = p.parse_args(); args.func(args)
if __name__ == "__main__": main()
