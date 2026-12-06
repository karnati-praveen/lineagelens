"""Property tests derived from the bug-fix history of the trust-core paths.

    git log -i -E --grep='fix|bug|security|tamper|chain|redact|verif|correct' -- <owned paths>

Every test name carries the commit it guards (see PROOFS.md for the table).
"""
from __future__ import annotations

import asyncio
import io
import json
import uuid as _uuid
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.attestation import build_attestation, sign_attestation, sign_detached, verify_detached
from app.db.models import ProvenanceRecord, RecordEncryptionKey, RecordLifecycleEvent
from app.services import record_lifecycle_service as rls
from app.services.integrity_service import (
    BREAK_LIFECYCLE,
    BREAK_PROMPT_COMMITMENT,
    ChainRow,
    compute_content_sha256,
    compute_prompt_sha256,
    compute_record_hash,
    verify_chain_rows,
)
from proof_helpers import seed_chain, verify
from lineagelens_verifier import verify as V

text = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=12)
messages = st.lists(st.fixed_dictionaries({"role": st.sampled_from(["user", "assistant"]), "content": text}), min_size=1, max_size=3)


def _row(i, prev, *, prompt=None, code="x", state="active", ws="ws"):
    psha = compute_prompt_sha256(prompt)
    ts = f"2026-01-01T00:00:{i:02d}+00:00"
    h = compute_record_hash(record_uuid=f"u{i}", workspace_id=ws, file_path="f.py", inserted_code=code, model_name="m",
                            prompt_sha256=psha, timestamp_iso=ts, prev_hash=prev)
    return ChainRow(f"u{i}", ws, "f.py", code, "m", psha, prompt, ts, prev, h, state, compute_content_sha256(code))


def _event(row: ChainRow, event_type: str, *, sign=True):
    claims = {"event_type": event_type, "reason": None, "policy_ref": None, "authorized_by": "t",
              "commitment": {"prompt_sha256": row.prompt_sha256, "content_sha256": row.content_sha256, "fields_removed": []}}
    signed = sign_attestation(build_attestation("record_lifecycle", row.uuid, claims, workspace_id=row.workspace_id, prev_hash=row.record_hash))
    return SimpleNamespace(
        workspace_id=row.workspace_id, record_uuid=row.uuid, event_type=event_type,
        content_commitment=claims["commitment"], statement_json=json.dumps(signed.statement, sort_keys=True, default=str),
        signature=signed.signature if sign else "00" * 64, public_key_id=signed.public_key_id,
    )


# ── 2805678: prompt commitment ───────────────────────────────────────────────

@settings(max_examples=150, deadline=None)
@given(messages, messages)
def test_2805678_mutating_prompt_messages_in_place_is_detected(original, other):
    row = _row(0, None, prompt=original)
    assert verify_chain_rows([row], lambda r: True).ok
    mutated = ChainRow(**{**{f: getattr(row, f) for f in row.__dataclass_fields__}, "prompt_messages": other})
    verdict = verify_chain_rows([mutated], lambda r: True)
    assert verdict.ok == (compute_prompt_sha256(other) == compute_prompt_sha256(original))
    if not verdict.ok:
        assert verdict.reason == BREAK_PROMPT_COMMITMENT


# ── 2805678: scrub covers provenance_payload; crypto-shredding ───────────────

@settings(max_examples=100, deadline=None)
@given(st.dictionaries(text, text, max_size=4), text, text)
def test_2805678_scrub_leaves_no_plaintext_in_any_listed_field(payload, code, secret):
    def fresh():
        return SimpleNamespace(prompt_messages=[{"c": secret}], raw_model_response=secret, surrounding_context={"s": secret},
                               context_snapshot={"s": secret}, provenance_payload={**payload, "prompt": secret},
                               inserted_code=code, embeddings=[1], ast_snapshot={"a": secret}, embedding_vector=[0.1])

    red = fresh()
    rls._scrub(red, rls._REDACTION_FIELDS)
    assert red.provenance_payload == {} and red.prompt_messages is None and red.raw_model_response is None
    assert red.inserted_code == code, "redaction keeps the code reviewable"
    assert all(
        getattr(red, f) == ({} if f == "provenance_payload" else None)
        for f in rls._REDACTION_FIELDS
    )

    dele = fresh()
    rls._scrub(dele, rls._DELETION_FIELDS)
    assert dele.inserted_code == "" and dele.provenance_payload == {} and dele.embeddings is None
    assert all(
        getattr(dele, f) == ({} if f == "provenance_payload" else "" if f == "inserted_code" else None)
        for f in rls._DELETION_FIELDS
    )


@pytest.mark.parametrize("event_type,route", [("redaction", "patch"), ("deletion", "delete")])
def test_2805678_lifecycle_event_destroys_the_record_encryption_key(client, make_user, db_query, event_type, route):
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 1)
    uid = chain[0]["uuid"]

    async def _add(session):
        session.add(RecordEncryptionKey(record_uuid=uid, encryption_key="k"))
        await session.commit()

    db_query(_add)
    url = f"/provenance/{uid}" + ("/redact" if route == "patch" else "")
    assert getattr(client, route)(url, headers=admin.auth_headers).status_code in (200, 204)

    async def _keys(session):
        return list((await session.execute(select(RecordEncryptionKey))).scalars().all())

    assert db_query(_keys) == []


# ── 2805678: verifier decompression caps + generatedAt + anchors ─────────────

def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in members.items():
            zf.writestr(n, b)
    return buf.getvalue()


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.integers(0, 5), st.integers(0, 400), st.integers(1, 8), st.integers(1, 300), st.integers(1, 3000))
def test_2805678_caps_refuse_exactly_what_exceeds_them(tmp_path, extra_files, size, max_files, max_file_bytes, max_total):
    members = {
        "capsule.json": b"{}",
        "capsule.json.sig": b'{"signature":"a","publicKeyId":"b"}',
        "manifest.json": b"{}",
    }
    members.update({f"x{i}.bin": b"\0" * size for i in range(extra_files)})
    p = tmp_path / "c.zip"
    p.write_bytes(_zip(members))
    declared = [len(b) for b in members.values()]
    over = len(members) > max_files or max(declared) > max_file_bytes or sum(declared) > max_total
    with mock.patch.object(V, "_MAX_CAPSULE_FILES", max_files), mock.patch.object(V, "_MAX_CAPSULE_FILE_BYTES", max_file_bytes), \
            mock.patch.object(V, "_MAX_CAPSULE_TOTAL_BYTES", max_total):
        if over:
            with pytest.raises(ValueError):
                V.load_capsule(str(p))
        else:
            V.load_capsule(str(p))  # structurally fine (may fail later on content, not on caps)


@settings(max_examples=200, deadline=None)
@given(st.sampled_from([None, "", "not-a-date", 12345]), st.sampled_from(["active", "retired", "compromised"]))
def test_2805678_missing_generatedAt_is_unknown_never_now(generated_at, status):
    doc = {"generatedAt": generated_at, "keyRegistry": [{"publicKeyId": "k", "publicKeyHex": "aa" * 32, "status": status}]}
    assert V.verify_key_trust(doc, "k") == "unknown_key"


@settings(max_examples=200, deadline=None)
@given(st.binary(min_size=32, max_size=32), st.binary(min_size=32, max_size=32))
def test_2805678_embedded_key_must_equal_anchor(embedded, anchor):
    doc = {"generatedAt": "2026-01-01T00:00:00+00:00", "keyRegistry": [{"publicKeyId": "k", "publicKeyHex": embedded.hex(), "status": "active"}]}
    got = V.verify_key_trust(doc, "k", {"k": anchor.hex()})
    assert (got == "valid") == (embedded == anchor)
    assert got in ("valid", "unknown_key")


# ── 3a995fc: redaction/deletion must never read as 'tampered' ────────────────

@settings(max_examples=120, deadline=None)
@given(st.lists(st.sampled_from(["active", "redacted", "deleted"]), min_size=1, max_size=6), st.lists(messages, min_size=6, max_size=6))
def test_3a995fc_validly_scrubbed_chains_verify_and_unsigned_scrubs_do_not(plan, prompts):
    rows, events, prev = [], {}, None
    for i, state in enumerate(plan):
        full = _row(i, prev, prompt=prompts[i], code=f"code{i}")
        prev = full.record_hash
        if state == "active":
            rows.append(full)
            continue
        scrubbed = ChainRow(**{**{f: getattr(full, f) for f in full.__dataclass_fields__},
                               "prompt_messages": None, "lifecycle_state": state,
                               "inserted_code": full.inserted_code if state == "redacted" else ""})
        rows.append(scrubbed)
        events[full.uuid] = _event(full, "redaction" if state == "redacted" else "deletion")

    def valid(row):
        ev = events.get(row.uuid)
        if ev is None or not rls.verify_event_signature(ev):
            return False
        view = SimpleNamespace(uuid=row.uuid, workspace_id=row.workspace_id, record_hash=row.record_hash,
                               prompt_sha256=row.prompt_sha256, content_sha256=row.content_sha256)
        return rls.event_binds_record(ev, view, "deletion" if row.lifecycle_state == "deleted" else "redaction")

    verdict = verify_chain_rows(rows, valid)
    assert verdict.ok, verdict
    assert verdict.states == {"active": plan.count("active"), "validly_redacted": plan.count("redacted"),
                              "validly_deleted": plan.count("deleted")}

    scrubbed_idx = [i for i, s in enumerate(plan) if s != "active"]
    if scrubbed_idx:  # drop the signature of the first scrubbed record: that is the tamper signal
        first = scrubbed_idx[0]
        bad_events = {**events, rows[first].uuid: _event(rows[first], "deletion" if plan[first] == "deleted" else "redaction", sign=False)}
        events_backup, events = events, bad_events
        broken = verify_chain_rows(rows, valid)
        events = events_backup
        assert not broken.ok and broken.first_break_index == first and broken.reason == BREAK_LIFECYCLE


def test_3a995fc_aibom_keeps_the_committed_prompt_digest_after_redaction(client, make_user, db_query):
    from app.services.aibom_service import generate_aibom

    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 2)
    assert client.patch(f"/provenance/{chain[0]['uuid']}/redact", headers=admin.auth_headers).status_code == 200

    async def _gen(session):
        return await generate_aibom(session, admin.workspace_id)

    doc = db_query(_gen)
    entry = next(e for e in doc["records"] if e["uuid"] == chain[0]["uuid"])
    assert entry["prompt_sha256"] == compute_prompt_sha256([{"role": "user", "content": "prompt 0"}])
    assert entry["lifecycle_state"] == "redacted"
    assert doc["summary"]["disclosure_coverage_pct"] == 100.0
    assert doc["summary"]["chain_verified"] is True


@settings(max_examples=150, deadline=None)
@given(st.binary(max_size=200), st.integers(0, 199))
def test_3a995fc_ed25519_detached_signature_binds_every_byte(data, pos):
    sig, key_id = sign_detached(data)
    assert verify_detached(data, sig, key_id)
    assert verify_detached(data, sig)  # legacy no-id form still verifies against the loaded key
    if data:
        flipped = bytearray(data)
        flipped[pos % len(data)] ^= 1
        assert not verify_detached(bytes(flipped), sig, key_id)
    assert not verify_detached(data, sig, "unknown-key-id")


# ── 91d6c35 / c392264 / 116c4e9 / d7068ed: deletion paths ────────────────────

def _factory(client):
    from conftest import _engine_for

    engine = _engine_for(client.database_url)
    return engine, async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)


def test_91d6c35_retention_windows_never_conflict_and_leave_a_verifiable_chain(client, make_user, db_query):
    """redact_after < age < retain: redacted; age > retain: deleted (tombstoned, never both
    raising InvalidRequestError for a pending-delete instance); newer: untouched."""
    from app.services.retention_service import run_retention_cleanup, upsert_retention_policy

    admin = make_user(role="admin")
    ages = [200.0, 150.0, 80.0, 50.0, 10.0, 1.0]  # oldest first
    chain = seed_chain(db_query, admin.workspace_id, len(ages), ages_days=ages)

    async def _policy(session):
        await upsert_retention_policy(session, admin.workspace_id, retain_days=100, redact_after_days=30, enabled=True)
        await session.commit()

    db_query(_policy)

    async def _run():
        engine, factory = _factory(client)
        try:
            return await run_retention_cleanup(factory, admin.workspace_id)
        finally:
            await engine.dispose()

    result = asyncio.run(_run())
    assert result == {"deleted": 2, "redacted": 2}

    async def _states(session):
        rows = (await session.execute(select(ProvenanceRecord).where(ProvenanceRecord.workspace_id == admin.workspace_id).order_by(ProvenanceRecord.id))).scalars().all()
        n_events = len((await session.execute(select(RecordLifecycleEvent))).scalars().all())
        return [r.lifecycle_state for r in rows], n_events

    states, n_events = db_query(_states)
    assert states == ["deleted", "deleted", "redacted", "redacted", "active", "active"]
    assert n_events == 4
    assert verify(client, admin)["ok"] is True

    assert asyncio.run(_run()) == {"deleted": 0, "redacted": 0}  # idempotent: no re-signing


@pytest.mark.parametrize("n", [1, 5, 20])
def test_c392264_116c4e9_d7068ed_bulk_and_single_delete_never_drop_rows(client, make_user, db_query, n):
    """Those commits fixed `await session.delete(...)` / `session.delete(...)` misuse; the
    invariant they were after is 'delete never fails and never silently skips'. Rows are now
    tombstoned, so the row count is invariant and every id ends up deleted."""
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, n)
    single, rest = chain[0]["uuid"], [c["uuid"] for c in chain[1:]]
    assert client.delete(f"/provenance/{single}", headers=admin.auth_headers).status_code == 204
    if rest:
        body = client.post("/bulk/delete", json={"uuids": rest, "workspaceId": admin.workspace_id}, headers=admin.auth_headers).json()
        assert body["deleted"] == len(rest) and body["not_found"] == []

    async def _all(session):
        rows = (await session.execute(select(ProvenanceRecord).where(ProvenanceRecord.workspace_id == admin.workspace_id))).scalars().all()
        return [(r.lifecycle_state, r.inserted_code) for r in rows]

    out = db_query(_all)
    assert len(out) == n and all(s == "deleted" and c == "" for s, c in out)
    assert verify(client, admin)["ok"] is True
