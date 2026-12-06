#!/usr/bin/env python3
"""Export DB-backed attestation key registry as a release asset."""
from __future__ import annotations
import argparse, asyncio, json, os, sys
from pathlib import Path
_BACKEND = Path(__file__).resolve().parent.parent / "lineagelens-backend"
if str(_BACKEND) not in sys.path: sys.path.insert(0, str(_BACKEND))
def format_registry_export(keys: list) -> dict:
    return {"schemaVersion": "1.0", "keys": [{"publicKeyId": k.public_key_id, "publicKeyHex": k.public_key_hex, "validFrom": k.valid_from.isoformat() if k.valid_from else None, "validUntil": k.valid_until.isoformat() if k.valid_until else None, "compromisedAt": k.compromised_at.isoformat() if k.compromised_at else None, "status": k.status, "label": k.label} for k in keys],}
async def _fetch_keys() -> list:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.db.models import AttestationKey
    engine = create_async_engine(os.environ.get("DATABASE_URL", "").strip())
    try:
        async with async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)() as session:
            return list((await session.execute(select(AttestationKey))).scalars().all())
    finally: await engine.dispose()
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__); p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    if not os.environ.get("DATABASE_URL", "").strip():
        print("key registry publish skipped: DATABASE_URL not configured", file=sys.stderr); return 0
    export = format_registry_export(asyncio.run(_fetch_keys()))
    Path(args.out).write_text(json.dumps(export, indent=2), encoding="utf-8")
    print(f"wrote {len(export['keys'])} key(s) to {args.out}"); return 0
if __name__ == "__main__": sys.exit(main())
