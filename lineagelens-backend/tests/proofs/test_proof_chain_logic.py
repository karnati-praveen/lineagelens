"""Hash-chain walk: Z3 proofs of the control-flow + differential PBT against the real code.

Assumption A1 (SHA-256 collision resistance + canonical-encoding injectivity,
proved separately in test_proof_canonicalization.py): the chain hash H is
injective over (fields, prev_hash). Z3 models H as an uninterpreted function
with a left inverse, which is exactly "injective".

What is proved (for every chain length 1..N_MAX, by unrolling the loop in
`verify_chain_rows`, and by induction for all n — see the inductive-step test):

  P1  first-break soundness+completeness: the returned index is the LEAST index
      whose row is inconsistent with its actual predecessor; None iff all are
      consistent.
  P2  any change to any hashed field of an active/redacted row (record_hash
      held fixed) makes the walk fail at or before that row.
  P3  rewriting the stored record_hash of any non-final row, or of an
      active/redacted final row, is detected.
  P4  (counterexample, asserted as a fact) truncating the chain's TAIL is not
      detectable by the chain alone — it needs the external witness / TSA.
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

z3 = pytest.importorskip("z3")

from app.services.integrity_service import ChainRow, verify_chain_rows

N_MAX = 6
NONE = -1  # the Z3 encoding of prev_hash=None


# ── Z3 transcription of verify_chain_rows (prompt-commitment branch omitted:
#    it is a pure equality check, covered by PBT below) ─────────────────────

class Model:
    def __init__(self, n: int):
        self.n = n
        self.s = z3.Solver()
        I = z3.IntSort()
        self.H = z3.Function("H", I, I, I)  # (fields_blob, prev) -> hash
        self.Hf = z3.Function("Hf", I, I)  # left inverses => injectivity of H
        self.Hp = z3.Function("Hp", I, I)
        x, p = z3.Ints("ax ap")
        self.s.add(z3.ForAll([x, p], z3.And(self.Hf(self.H(x, p)) == x, self.Hp(self.H(x, p)) == p)))
        # hashes are never the None sentinel
        y, q = z3.Ints("ay aq")
        self.s.add(z3.ForAll([y, q], self.H(y, q) != NONE))
        self.fields = z3.IntVector("f", n)
        self.state = z3.IntVector("st", n)  # 0 active, 1 redacted, 2 deleted
        self.lv = z3.BoolVector("lv", n)  # lifecycle_valid(row)
        self.rh = z3.IntVector("rh", n)  # stored record_hash
        self.ph = z3.IntVector("ph", n)  # stored prev_hash
        for i in range(n):
            self.s.add(z3.And(self.state[i] >= 0, self.state[i] <= 2), self.rh[i] != NONE)

    def fail(self, i, prev):
        scrubbed = self.state[i] != 0
        f_life = z3.And(scrubbed, z3.Not(self.lv[i]))
        f_hash = z3.And(self.state[i] != 2, self.H(self.fields[i], prev) != self.rh[i])
        f_link = self.ph[i] != prev
        return z3.Or(f_life, f_hash, f_link)

    def result_index(self):
        """The loop: walk with prev := previous stored record_hash; stop at first fail."""
        res = z3.IntVal(-1)
        for i in reversed(range(self.n)):
            prev = z3.IntVal(NONE) if i == 0 else self.rh[i - 1]
            res = z3.If(self.fail(i, prev), z3.IntVal(i), res)
        return res

    def spec_first_inconsistent(self):
        """Independent spec: least i such that row i is inconsistent with its ACTUAL predecessor."""
        res = z3.IntVal(-1)
        for i in reversed(range(self.n)):
            pred = z3.IntVal(NONE) if i == 0 else self.rh[i - 1]
            consistent = z3.And(
                z3.Or(self.state[i] == 0, self.lv[i]),
                z3.Or(self.state[i] == 2, self.H(self.fields[i], pred) == self.rh[i]),
                self.ph[i] == pred,
            )
            res = z3.If(z3.Not(consistent), z3.IntVal(i), res)
        return res


def _prove(model: Model, claim) -> None:
    model.s.push()
    model.s.add(z3.Not(claim))
    verdict = model.s.check()
    model.s.pop()
    assert verdict == z3.unsat, f"claim refuted: {model.s.model() if verdict == z3.sat else verdict}"


@pytest.mark.parametrize("n", range(1, N_MAX + 1))
def test_P1_walk_returns_the_first_inconsistent_index(n):
    m = Model(n)
    _prove(m, m.result_index() == m.spec_first_inconsistent())


@pytest.mark.parametrize("n", range(1, N_MAX + 1))
def test_P1_walk_is_ok_iff_every_row_is_consistent(n):
    m = Model(n)
    all_consistent = z3.And(
        *[
            z3.And(
                z3.Or(m.state[i] == 0, m.lv[i]),
                z3.Or(m.state[i] == 2, m.H(m.fields[i], NONE if i == 0 else m.rh[i - 1]) == m.rh[i]),
                m.ph[i] == (NONE if i == 0 else m.rh[i - 1]),
            )
            for i in range(n)
        ]
    )
    _prove(m, (m.result_index() == -1) == all_consistent)


@pytest.mark.parametrize("n", range(1, N_MAX + 1))
def test_P2_changing_any_hashed_field_of_a_hashable_row_is_detected(n):
    """A valid chain (result None); mutate hashed fields of row k (record_hash fixed)."""
    for k in range(n):
        m = Model(n)
        m.s.add(m.result_index() == -1)  # chain valid before tampering
        m.s.add(m.state[k] != 2)  # active or redacted: the hash is recomputed
        new_fields = z3.Int("new_fields")
        m.s.add(new_fields != m.fields[k])  # tamper: some hashed field differs

        # same walk, row k's fields replaced
        res = z3.IntVal(-1)
        for i in reversed(range(n)):
            prev = z3.IntVal(NONE) if i == 0 else m.rh[i - 1]
            f = new_fields if i == k else m.fields[i]
            scrubbed = m.state[i] != 0
            fail = z3.Or(
                z3.And(scrubbed, z3.Not(m.lv[i])),
                z3.And(m.state[i] != 2, m.H(f, prev) != m.rh[i]),
                m.ph[i] != prev,
            )
            res = z3.If(fail, z3.IntVal(i), res)
        _prove(m, z3.And(res != -1, res <= k))


@pytest.mark.parametrize("n", range(1, N_MAX + 1))
def test_P3_rewriting_a_stored_record_hash_is_detected(n):
    for k in range(n):
        m = Model(n)
        m.s.add(m.result_index() == -1)
        new_rh = z3.Int("new_rh")
        m.s.add(new_rh != m.rh[k], new_rh != NONE)
        # Row k deleted AND last: the chain walk alone cannot see it (the signed
        # lifecycle event pins record_hash instead — see integrity_service docs).
        m.s.add(z3.Or(k != n - 1, m.state[k] != 2))

        rh2 = [new_rh if i == k else m.rh[i] for i in range(n)]
        res = z3.IntVal(-1)
        for i in reversed(range(n)):
            prev = z3.IntVal(NONE) if i == 0 else rh2[i - 1]
            fail = z3.Or(
                z3.And(m.state[i] != 0, z3.Not(m.lv[i])),
                z3.And(m.state[i] != 2, m.H(m.fields[i], prev) != rh2[i]),
                m.ph[i] != prev,
            )
            res = z3.If(fail, z3.IntVal(i), res)
        _prove(m, z3.And(res != -1, res <= k + 1))


def test_P3_inductive_step_covers_all_n():
    """Induction for unbounded n: if the walk reached row i with prev == the
    previous stored hash, it stops at i iff row i is inconsistent, else continues
    with prev == rows[i].record_hash — exactly the spec's predecessor for row i+1."""
    m = Model(1)
    prev, rh, ph, f = z3.Ints("prev rh ph f")
    st, lv = z3.Int("st"), z3.Bool("lv")
    fail = z3.Or(
        z3.And(st != 0, z3.Not(lv)),
        z3.And(st != 2, m.H(f, prev) != rh),
        ph != prev,
    )
    consistent = z3.And(z3.Or(st == 0, lv), z3.Or(st == 2, m.H(f, prev) == rh), ph == prev)
    m.s.add(z3.And(st >= 0, st <= 2))
    _prove(m, fail == z3.Not(consistent))


def test_P4_tail_truncation_is_not_detectable_by_the_chain_alone():
    """Counterexample: a valid chain minus its last record is still a valid chain."""
    def mk(i, prev):
        h = f"h{i}"
        return ChainRow(f"u{i}", "ws", "f.py", "x", "m", None, None, "t", prev, h)

    free_hash = lambda **kw: f"h{kw['record_uuid'][1:]}"  # noqa: E731  (free-term model of H)
    full = [mk(0, None), mk(1, "h0"), mk(2, "h1")]
    assert verify_chain_rows(full, lambda r: True, hash_fn=free_hash).ok
    assert verify_chain_rows(full[:-1], lambda r: True, hash_fn=free_hash).ok  # tail dropped, undetected
    # ...whereas dropping a NON-final record is always caught:
    gap = [full[0], full[2]]
    verdict = verify_chain_rows(gap, lambda r: True, hash_fn=free_hash)
    assert not verdict.ok and verdict.first_break_index == 1


# ── Differential PBT: the REAL verify_chain_rows vs the independent spec ────

def _free_hash(**kw) -> str:
    """Free-term hash: injective by construction (it just records its arguments)."""
    return repr(sorted(kw.items()))


@st.composite
def chains(draw):
    n = draw(st.integers(1, 7))
    rows, prev = [], None
    for i in range(n):
        fields = dict(
            record_uuid=f"u{i}",
            workspace_id="ws",
            file_path=draw(st.text(max_size=5)),
            inserted_code=draw(st.none() | st.text(max_size=5)),
            model_name=draw(st.none() | st.text(max_size=3)),
            prompt_sha256=None,
            timestamp_iso=f"t{i}",
            prev_hash=prev,
        )
        h = _free_hash(**fields)
        state = draw(st.sampled_from(["active", "redacted", "deleted"]))
        rows.append(
            ChainRow(
                uuid=fields["record_uuid"], workspace_id="ws", file_path=fields["file_path"],
                inserted_code=fields["inserted_code"], model_name=fields["model_name"],
                prompt_sha256=None, prompt_messages=None, timestamp_iso=f"t{i}",
                prev_hash=prev, record_hash=h, lifecycle_state=state,
            )
        )
        prev = h
    return rows


def _spec_first_inconsistent(rows, lifecycle_ok):
    prev = None
    for i, r in enumerate(rows):
        scrubbed = r.lifecycle_state != "active"
        if scrubbed and not lifecycle_ok(r):
            return i
        if r.lifecycle_state != "deleted":
            exp = _free_hash(
                record_uuid=r.uuid, workspace_id=r.workspace_id, file_path=r.file_path,
                inserted_code=r.inserted_code, model_name=r.model_name, prompt_sha256=None,
                timestamp_iso=r.timestamp_iso, prev_hash=prev,
            )
            if exp != r.record_hash:
                return i
        if r.prev_hash != prev:
            return i
        prev = r.record_hash
    return None


@settings(max_examples=400, deadline=None)
@given(chains(), st.data())
def test_walk_matches_spec_under_random_tampering(rows, data):
    # randomly corrupt one stored field of one row
    k = data.draw(st.integers(0, len(rows) - 1))
    kind = data.draw(st.sampled_from(["none", "file_path", "code", "model", "record_hash", "prev_hash", "state"]))
    r = rows[k]
    mutated = {
        "none": r,
        "file_path": ChainRow(**{**_as_kwargs(r), "file_path": r.file_path + "!"}),
        "code": ChainRow(**{**_as_kwargs(r), "inserted_code": (r.inserted_code or "") + "!"}),
        "model": ChainRow(**{**_as_kwargs(r), "model_name": (r.model_name or "") + "!"}),
        "record_hash": ChainRow(**{**_as_kwargs(r), "record_hash": "forged"}),
        "prev_hash": ChainRow(**{**_as_kwargs(r), "prev_hash": "forged"}),
        "state": ChainRow(**{**_as_kwargs(r), "lifecycle_state": "deleted"}),
    }[kind]
    rows = [*rows[:k], mutated, *rows[k + 1 :]]
    lifecycle_ok = data.draw(st.booleans())
    verdict = verify_chain_rows(rows, lambda row: lifecycle_ok, hash_fn=_free_hash)
    assert verdict.first_break_index == _spec_first_inconsistent(rows, lambda row: lifecycle_ok)
    assert verdict.ok == (verdict.first_break_index is None)
    if not verdict.ok:
        assert verdict.first_break_uuid == rows[verdict.first_break_index].uuid
        assert verdict.records_checked == verdict.first_break_index + 1


def _as_kwargs(r: ChainRow) -> dict:
    return {f: getattr(r, f) for f in r.__dataclass_fields__}


# ── Non-vacuity: the proofs depend on their assumption (injective H) ──
# (Consistency of the axiom is witnessed by the free-term hash `_free_hash`, which
#  is injective by construction and drives the differential test above.)

def test_P2_needs_injectivity_of_H():
    """Drop the injectivity axiom and the tamper-detection claim is refuted — a hash
    with collisions (e.g. a broken canonical encoding) really would hide tampering."""
    m = Model(2)
    m.s.reset()  # no axioms
    I = z3.IntSort()
    H = z3.Function("H2", I, I, I)
    f0, f1, new_f, p0 = z3.Ints("f0 f1 new_f p0")
    rh0 = H(f0, NONE)
    m.s.add(new_f != f0, H(new_f, NONE) == rh0)  # a collision
    assert m.s.check() == z3.sat
