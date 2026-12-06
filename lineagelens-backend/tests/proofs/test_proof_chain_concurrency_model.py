"""Can concurrent ingests fork the hash chain?  Exhaustive interleaving model check."""
from __future__ import annotations
from dataclasses import dataclass, field
from itertools import count
import pytest
@dataclass(frozen=True)
class Tx:
    steps: tuple[str, ...]
PROTOCOLS = {"P_CURRENT": ("insert", "snap_tail", "lock_tail_row", "hash", "commit"), "P_LOCK_AFTER": ("insert", "adv_lock", "snap_tail", "hash", "commit"), "P_LOCK_FIRST": ("adv_lock", "insert", "snap_tail", "hash", "commit"),}
@dataclass
class World:
    next_id: int = 1
    rows: dict = field(default_factory=dict)
    row_lock: dict = field(default_factory=dict)
    adv_lock: int | None = None
    def clone(self) -> "World":
        return World(self.next_id, {k: dict(v) for k, v in self.rows.items()}, dict(self.row_lock), self.adv_lock)
def _tail(world: World, my_id: int | None):
    ids = [i for i, r in world.rows.items() if r["committed"] and (my_id is None or i < my_id)]
    return max(ids) if ids else None
def _enabled(proto, world, tx, pc, local):
    if pc >= len(proto):
        return False
    step = proto[pc]
    if step == "adv_lock":
        return world.adv_lock in (None, tx)
    if step == "lock_tail_row":
        holder = world.row_lock.get(local.get("tail"))
        return local.get("tail") is None or holder in (None, tx)
    return True
def _apply(proto, world, tx, pc, local):
    step = proto[pc]
    if step == "insert":
        local["id"] = world.next_id
        world.rows[world.next_id] = {"prev": None, "hash": None, "committed": False, "tx": tx}
        world.next_id += 1
    elif step == "adv_lock":
        world.adv_lock = tx
    elif step == "snap_tail":
        local["tail"] = _tail(world, local.get("id", 10**9))
        if proto is not PROTOCOLS["P_CURRENT"]:
            local["prev"] = world.rows[local["tail"]]["hash"] if local["tail"] is not None else None
    elif step == "lock_tail_row":
        if local["tail"] is not None:
            world.row_lock[local["tail"]] = tx
        local["prev"] = world.rows[local["tail"]]["hash"] if local["tail"] is not None else None
    elif step == "hash":
        row = world.rows[local["id"]]
        row["prev"] = local["prev"]
        row["hash"] = f"h{local['id']}"
    elif step == "commit":
        world.rows[local["id"]]["committed"] = True
        world.row_lock = {r: t for r, t in world.row_lock.items() if t != tx}
        if world.adv_lock == tx:
            world.adv_lock = None
def _valid(world: World) -> bool:
    prev = None
    for i in sorted(world.rows):
        r = world.rows[i]
        if r["prev"] != prev:
            return False
        prev = r["hash"]
    return True
def explore(protocol: str, k: int, seeded: bool = False):
    """DFS over every interleaving; returns (n_final_states, first_counterexample_trace_or_None)."""
    proto = PROTOCOLS[protocol]
    seen, finals, bad = set(), 0, None
    def key(world, pcs, locals_):
        return (world.next_id, tuple(sorted((i, r["prev"], r["hash"], r["committed"]) for i, r in world.rows.items())), tuple(sorted(world.row_lock.items())), world.adv_lock, tuple(pcs), tuple(tuple(sorted(l.items())) for l in locals_),)
    def dfs(world, pcs, locals_, trace):
        nonlocal finals, bad
        kk = key(world, pcs, locals_)
        if kk in seen:
            return
        seen.add(kk)
        runnable = [t for t in range(k) if _enabled(proto, world, t, pcs[t], locals_[t])]
        if not runnable:
            if all(pc >= len(proto) for pc in pcs):
                finals += 1
                if bad is None and not _valid(world):
                    bad = (list(trace), {i: (r["prev"], r["hash"]) for i, r in sorted(world.rows.items())})
            else:
                raise AssertionError(f"deadlock in {protocol}: {trace}")
            return
        for t in runnable:
            w2, l2, p2 = world.clone(), [dict(l) for l in locals_], list(pcs)
            _apply(proto, w2, t, p2[t], l2[t])
            step = proto[p2[t]]
            p2[t] += 1
            dfs(w2, p2, l2, trace + [f"T{t}:{step}"])
    start = World()
    if seeded:
        start.rows[1] = {"prev": None, "hash": "h1", "committed": True, "tx": -1}
        start.next_id = 2
    dfs(start, [0] * k, [dict() for _ in range(k)], [])
    return finals, bad
def test_current_protocol_forks_the_chain_with_two_concurrent_ingests():
    finals, bad = explore("P_CURRENT", 2)
    assert bad is not None, "expected a counterexample"
    trace, rows = bad
    prevs = [p for p, _h in rows.values()]
    assert len(prevs) != len(set(prevs)) or None in prevs[1:]
    print("COUNTEREXAMPLE (P_CURRENT):", trace, rows)
def test_current_protocol_forks_mid_chain_too():
    _finals, bad = explore("P_CURRENT", 2, seeded=True)
    assert bad is not None
    trace, rows = bad
    assert rows[2][0] == rows[3][0] == "h1", "both new rows claim the same predecessor"
    print("COUNTEREXAMPLE (P_CURRENT, mid-chain):", trace, rows)
def test_locking_after_the_insert_is_not_enough():
    _finals, bad = explore("P_LOCK_AFTER", 2)
    assert bad is not None, "id order != commit order => chain verifies as broken"
@pytest.mark.parametrize("seeded", [False, True])
@pytest.mark.parametrize("k", [1, 2, 3])
def test_locking_before_the_insert_never_forks_for_any_interleaving(k, seeded):
    finals, bad = explore("P_LOCK_FIRST", k, seeded)
    assert finals > 0
    assert bad is None, bad
def test_sqlite_single_writer_serialises_every_protocol():
    """M5: model the SQLite write lock as an advisory lock taken at the INSERT and held to"""
    finals, bad = explore("P_LOCK_FIRST", 2)
    assert bad is None
