"""Merkle roots, capsule manifest set-equality, key-status interval logic.

Methods: CrossHair (symbolic execution, real code) · Z3 (SMT, transcription) ·
exhaustive finite check · Hypothesis. Each test says which.
"""
from __future__ import annotations

import hashlib
import io
import itertools
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

import proof_helpers  # noqa: F401  (prefer sibling lineagelens-verifier checkout)
from app.services.tsa_service import compute_merkle_root
from app.services.witness_service import compute_periodic_root
from lineagelens_verifier import verify as V

_HERE = Path(__file__).resolve().parent


# ═══ Merkle ═════════════════════════════════════════════════════════════════

def _h(i: int) -> str:
    return hashlib.sha256(str(i).encode()).hexdigest()


def test_C4_odd_node_duplication_makes_roots_ambiguous_so_duplicates_are_refused():
    """Counterexample (CVE-2012-2459 class): with last-node duplication
    [a,b,c] and [a,b,c,c] hash to the same root. Both implementations refuse
    duplicate leaves, which restores injectivity on the inputs they accept."""
    a, b, c = _h(1), _h(2), _h(3)
    # the ambiguity is real in the algorithm: pair (c, c) is what an odd node becomes
    left = hashlib.sha256((hashlib.sha256((a + b).encode()).hexdigest() + hashlib.sha256((c + c).encode()).hexdigest()).encode()).hexdigest()
    assert left == compute_merkle_root([a, b, c])
    with pytest.raises(ValueError):
        compute_merkle_root([a, b, c, c])
    with pytest.raises(ValueError):
        compute_periodic_root([a, b, c, c])


@settings(max_examples=300, deadline=None)
@given(st.lists(st.integers(0, 10**6), min_size=1, max_size=12, unique=True),
       st.lists(st.integers(0, 10**6), min_size=1, max_size=12, unique=True))
def test_merkle_roots_of_distinct_leaf_lists_are_distinct(xs, ys):
    """Hypothesis (relative to SHA-256 collision resistance, assumption A1)."""
    hx, hy = [_h(i) for i in xs], [_h(i) for i in ys]
    for fn in (compute_merkle_root, compute_periodic_root):
        assert (fn(hx) == fn(hy)) == (hx == hy), fn.__name__


# ═══ Manifest set-equality ══════════════════════════════════════════════════

def test_manifest_diff_proved_by_exhaustion_over_a_small_alphabet():
    """Exhaustive over all archives/manifests with <=2 files drawn from 2 paths x 2 digests x
    2 sizes: empty problem list  <=>  archive and manifest describe exactly the same files."""
    paths, shas, sizes = ("p0", "p1"), ("s0", "s1"), (0, 1)
    file_space = [(p, (s, n)) for p in paths for s in shas for n in sizes]
    archives = [dict()]
    for k in (1, 2):
        for combo in itertools.combinations(file_space, k):
            if len({p for p, _ in combo}) == k:
                archives.append(dict(combo))
    entry_space = [(p, s, n) for p in paths for s in shas for n in sizes]
    manifests = [[]] + [list(c) for k in (1, 2) for c in itertools.product(entry_space, repeat=k)]
    checked = 0
    for actual in archives:
        for entries in manifests:
            spec = set(actual) == {p for p, _s, _n in entries} and all(actual.get(p) == (s, n) for p, s, n in entries)
            assert (V.diff_manifest(actual, entries) == []) == spec, (actual, entries)
            checked += 1
    assert checked == len(archives) * len(manifests) == 1825


z3 = pytest.importorskip("z3")


@pytest.mark.parametrize("na,nm", [(a, m) for a in range(0, 4) for m in range(0, 4)])
def test_manifest_diff_z3_all_paths_digests_sizes(na, nm):
    """Z3 (unbounded values, bounded counts): problems==[] <=> exact match, for symbolic
    paths/digests/sizes. Transcribes diff_manifest's two loops; fidelity is pinned by the
    exhaustive test above, which runs the real function."""
    P = z3.IntVector("ap", na)
    S, N = z3.IntVector("as", na), z3.IntVector("an", na)
    EP, ES, EN = z3.IntVector("ep", nm), z3.IntVector("es", nm), z3.IntVector("en", nm)
    solver = z3.Solver()
    if na > 1:
        solver.add(z3.Distinct(*P))  # archive members have unique names (zip dup names are refused)

    def lookup(path, proj):  # actual.get(path)
        expr = z3.IntVal(-1)
        for j in reversed(range(na)):
            expr = z3.If(P[j] == path, proj(j), expr)
        return expr

    present = lambda path: z3.Or(*[P[j] == path for j in range(na)]) if na else z3.BoolVal(False)  # noqa: E731
    no_problems = z3.And(
        *[z3.And(present(EP[i]), lookup(EP[i], lambda j: S[j]) == ES[i], lookup(EP[i], lambda j: N[j]) == EN[i]) for i in range(nm)],
        *[z3.Or(*[P[j] == EP[i] for i in range(nm)]) if nm else z3.BoolVal(False) for j in range(na)],
    )
    exact = z3.And(
        z3.And(*[z3.Or(*[P[j] == EP[i] for j in range(na)]) if na else z3.BoolVal(False) for i in range(nm)]),
        z3.And(*[z3.Or(*[EP[i] == P[j] for i in range(nm)]) if nm else z3.BoolVal(False) for j in range(na)]),
        z3.And(*[z3.Implies(EP[i] == P[j], z3.And(S[j] == ES[i], N[j] == EN[i])) for i in range(nm) for j in range(na)]),
    )
    solver.add(no_problems != exact)
    assert solver.check() == z3.unsat


@settings(max_examples=150, deadline=None)
@given(st.data())
def test_manifest_every_add_remove_modify_of_a_zip_member_is_caught_end_to_end(data):
    """Hypothesis on the real loader+verifier: build a manifest-consistent zip, apply ONE
    random add / remove / modify, require manifest_ok False. (Unmodified => True.)"""
    names = data.draw(st.lists(st.sampled_from(["a.py", "b/c.py", "d.txt", "e.json"]), min_size=1, max_size=4, unique=True))
    blobs = {n: data.draw(st.binary(max_size=40)) for n in names}
    entries = [{"path": n, "sha256": hashlib.sha256(b).hexdigest(), "sizeBytes": len(b)} for n, b in blobs.items()]
    assert V.verify_manifest(blobs, {"entries": entries})[0] is True

    op = data.draw(st.sampled_from(["add", "remove", "modify", "resize"]))
    files = dict(blobs)
    if op == "add":
        files["zzz-extra.bin"] = data.draw(st.binary(max_size=10))
    elif op == "remove":
        del files[data.draw(st.sampled_from(sorted(files)))]
    else:
        tgt = data.draw(st.sampled_from(sorted(files)))
        files[tgt] = files[tgt] + b"\x00" if op == "resize" else (bytes([files[tgt][0] ^ 1]) + files[tgt][1:] if files[tgt] else b"\x01")
    assert V.verify_manifest(files, {"entries": entries})[0] is False


# ═══ Key status ═════════════════════════════════════════════════════════════

def _spec_valid(status, moment, comp, vf, vu):
    return (
        status != "retired"
        and not (status == "compromised" and comp is None)
        and (comp is None or moment < comp)
        and (vf is None or vf <= moment)
        and (vu is None or moment <= vu)
    )


def test_key_status_exhaustive_over_all_order_types():
    """The function only compares 4 timestamps, so every behaviour is witnessed by values in
    {0,1,2,3} (+None) — exhaustive over that domain covers EVERY order pattern (a proof, not a sample)."""
    from app.core.attestation import evaluate_key_status as backend

    vals = [None, 0, 1, 2, 3]
    n = 0
    for status in ("active", "retired", "compromised", "weird"):
        for moment in (0, 1, 2, 3):
            for comp, vf, vu in itertools.product(vals, vals, vals):
                b, v = backend(status, moment, comp, vf, vu), V.evaluate_key_status(status, moment, comp, vf, vu)
                assert b == v
                assert (b == "valid") == _spec_valid(status, moment, comp, vf, vu)
                n += 1
    assert n == 4 * 4 * 125


def test_key_status_boundaries_inclusive_closed_interval():
    from app.core.attestation import evaluate_key_status as ev

    assert ev("active", 5, None, 5, 9) == "valid"      # valid_from inclusive
    assert ev("active", 9, None, 5, 9) == "valid"      # valid_until inclusive
    assert ev("active", 4, None, 5, 9) == "not_yet_valid"
    assert ev("active", 10, None, 5, 9) == "expired"
    assert ev("active", 7, 7, 5, 9) == "compromised"   # compromised_at inclusive, beats the window
    assert ev("active", 6, 7, 5, 9) == "valid"


def _run_crosshair(target: str, timeout: int) -> str:
    env = dict(os.environ)
    root = _HERE.parents[1]
    env["PYTHONPATH"] = os.pathsep.join([str(root), str(root.parent / "lineagelens-verifier"), env.get("PYTHONPATH", "")])
    proc = subprocess.run(
        [sys.executable, "-m", "crosshair", "check", "--report_all", f"--per_condition_timeout={timeout}", target],
        cwd=_HERE, env=env, capture_output=True, text=True, timeout=timeout * 12 + 120,
    )
    return proc.stdout + proc.stderr


@pytest.mark.parametrize("fn", ["key_status_matches_spec", "key_status_backend_equals_verifier"])
def test_crosshair_confirms_key_status_over_all_paths(fn):
    pytest.importorskip("crosshair")
    out = _run_crosshair(f"crosshair_targets.{fn}", 120)
    assert "error" not in out.lower(), out
    confirmed = out.count("Confirmed over all paths")
    assert confirmed >= 1 and "Not confirmed" not in out, f"not fully proved:\n{out}"


def test_crosshair_finds_no_counterexample_for_manifest_diff():
    """CrossHair does not exhaust this one (symbolic dict keys): reported as 'no counterexample
    within the budget', NOT as a proof. The proof is the exhaustive + Z3 tests above."""
    pytest.importorskip("crosshair")
    out = _run_crosshair("crosshair_targets.manifest_ok_iff_exact_match", 25)
    assert "error" not in out.lower(), out
