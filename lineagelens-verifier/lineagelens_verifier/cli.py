from __future__ import annotations

import argparse
import json
import os
import sys

from .verify import (
    ANCHORED_OK_STATUSES,
    STATUS_VALID,
    STATUS_VALID_UNANCHORED,
    VERIFIER_VERSION,
    load_trusted_keys,
    verify_aibom,
    verify_capsule,
)

TRUSTED_KEYS_ENV = "LINEAGELENS_TRUSTED_KEYS"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_UNANCHORED = 2  # integrity verified, signer identity NOT established


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lineagelens-verify",
        description=(
            "Verify a LineageLens Evidence Capsule (or --aibom document) offline — no backend, "
            "network, database, or license required. Pass --trusted-keys (or set "
            f"{TRUSTED_KEYS_ENV}) with the vendor's release key registry to establish WHO signed it."
        ),
    )
    parser.add_argument("capsule", help="Path to the capsule .zip file (or the AI-BOM .json with --aibom)")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    parser.add_argument("--aibom", action="store_true", help="Treat the input as a standalone AI-BOM JSON document")
    parser.add_argument(
        "--trusted-keys",
        metavar="FILE",
        help=(
            "Out-of-band trust anchor: JSON key registry (release export, a list of records, or "
            f"{{publicKeyId: publicKeyHex}}). Defaults to the path in ${TRUSTED_KEYS_ENV}."
        ),
    )
    parser.add_argument(
        "--allow-unanchored",
        action="store_true",
        help=(
            "Exit 0 for 'valid_unanchored' (integrity ok, signer identity NOT established). "
            "Never use in a gate that must authenticate the vendor."
        ),
    )
    parser.add_argument("--version", action="version", version=f"lineagelens-verify {VERIFIER_VERSION}")
    args = parser.parse_args(argv)

    anchor_path = args.trusted_keys or os.environ.get(TRUSTED_KEYS_ENV) or None
    trusted = None
    if anchor_path:
        try:
            with open(anchor_path, "r", encoding="utf-8") as fh:
                trusted = load_trusted_keys(json.load(fh))
        except (OSError, ValueError) as exc:
            print(f"error: cannot load trust anchor {anchor_path!r}: {exc}", file=sys.stderr)
            return EXIT_FAILED

    if args.aibom:
        try:
            with open(args.capsule, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f"error: cannot read AI-BOM {args.capsule!r}: {exc}", file=sys.stderr)
            return EXIT_FAILED
        ares = verify_aibom(doc, trusted_keys=trusted)
        if args.json:
            print(json.dumps({"status": ares.status, "anchored": ares.anchored,
                              "signatureOk": ares.signature_ok, "details": ares.details}, indent=2))
        else:
            print(f"status: {ares.status}")
            print(f"anchored: {ares.anchored}")
            print(f"signature ok: {ares.signature_ok}")
            for line in ares.details:
                print(f"  - {line}")
        return _exit_code(ares.status, args.allow_unanchored)

    result = verify_capsule(args.capsule, trusted_keys=trusted)

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(f"status: {result.status}")
        if result.status == STATUS_VALID_UNANCHORED:
            print("WARNING: UNANCHORED — signer identity NOT established (no --trusted-keys supplied)")
        print(f"anchored: {result.anchored}")
        print(f"manifest ok: {result.manifest_ok}")
        print(f"signature ok: {result.signature_ok}")
        print(f"chain ok: {result.chain_ok}")
        print(f"key trust ok: {result.key_trust_ok}")
        if result.details:
            print("details:")
            for line in result.details:
                print(f"  - {line}")

    return _exit_code(result.status, args.allow_unanchored)


def _exit_code(status: str, allow_unanchored: bool) -> int:
    if status in ANCHORED_OK_STATUSES or status == STATUS_VALID:
        return EXIT_OK
    if status == STATUS_VALID_UNANCHORED:
        return EXIT_OK if allow_unanchored else EXIT_UNANCHORED
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
