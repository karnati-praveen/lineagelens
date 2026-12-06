"""Contracts checked by CrossHair (symbolic execution + SMT) — see PROOFS.md.

Every function here calls the REAL production code; the docstring contracts
(`pre:` / `post:`) are the specification. Run with:

    python -m crosshair check --report_all --per_condition_timeout=60 tests/proofs/crosshair_targets.py

CrossHair reports "Confirmed over all paths" only when it exhausted every
execution path (a proof for that function); otherwise it reports that no
counterexample was found within the budget (not a proof).
"""
from __future__ import annotations

from typing import Optional

from app.core.attestation import evaluate_key_status as backend_status
from lineagelens_verifier.verify import diff_manifest, evaluate_key_status as verifier_status

def _spec_valid(status, moment, compromised_at, valid_from, valid_until) -> bool:
    """Independent statement of 'the key is trusted at `moment`'.

    * ``retired`` is absorbing (no moment is trusted);
    * a ``compromised`` key is trusted only *before* its compromise timestamp,
      and — fail closed — never when the timestamp is missing;
    * otherwise the closed interval [valid_from, valid_until] applies."""
    return (
        status != "retired"
        and not (status == "compromised" and compromised_at is None)
        and (compromised_at is None or moment < compromised_at)
        and (valid_from is None or valid_from <= moment)
        and (valid_until is None or moment <= valid_until)
    )


def _spec_manifest_exact(actual, entries) -> bool:
    """Archive members and manifest describe exactly the same files, digests and sizes."""
    return set(actual.keys()) == {p for (p, _s, _n) in entries} and all(
        actual[p] == (s, n) for (p, s, n) in entries
    )


def key_status_matches_spec(
    status: str,
    moment: int,
    compromised_at: Optional[int],
    valid_from: Optional[int],
    valid_until: Optional[int],
) -> str:
    """
    pre: status in ("active", "retired", "compromised", "weird")
    post: (__return__ == "valid") == _spec_valid(status, moment, compromised_at, valid_from, valid_until)
    post: __return__ in ("valid", "not_yet_valid", "expired", "compromised", "retired")
    post: (status == "retired") == (__return__ == "retired")
    post: (status == "compromised" and compromised_at is None) <= (__return__ == "compromised")
    post: (compromised_at is not None and moment >= compromised_at and status != "retired") <= (__return__ == "compromised")
    """
    return backend_status(status, moment, compromised_at, valid_from, valid_until)


def key_status_backend_equals_verifier(
    status: str,
    moment: int,
    compromised_at: Optional[int],
    valid_from: Optional[int],
    valid_until: Optional[int],
) -> bool:
    """
    post: __return__
    """
    return backend_status(status, moment, compromised_at, valid_from, valid_until) == verifier_status(
        status, moment, compromised_at, valid_from, valid_until
    )


def manifest_ok_iff_exact_match(
    actual: dict[int, tuple[int, int]],
    entries: list[tuple[int, int, int]],
) -> list[str]:
    """Paths and digests are modelled as ints: diff_manifest only ever compares
    them for equality / membership, so the proof transfers to str.

    pre: len(actual) <= 2 and len(entries) <= 2
    post: (len(__return__) == 0) == _spec_manifest_exact(actual, entries)
    """
    return diff_manifest(actual, entries)
