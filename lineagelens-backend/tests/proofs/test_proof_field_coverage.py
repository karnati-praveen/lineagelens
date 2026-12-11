"""Which ProvenanceRecord columns does the tamper-evident chain actually protect?

README claim: "tamper-evident hash chain". Reality (this file is the inventory):

  HASHED      mutated => /integrity/verify breaks at that row (proved on the pure walk
              + shown end-to-end below).
  COMMITTED   protected indirectly through a digest that IS hashed
              (prompt_messages -> prompt_sha256, inserted_code -> content_sha256 check).
  UNPROTECTED mutated => verify still answers ok. COUNTEREXAMPLES to "any single-field
              mutation of any record is detected": risk_score, provenance_payload,
              user_id, ... A DBA can rewrite these silently. Closing this needs a hash
              v2 that commits to them (schema/migration -> cross-area request).

The classification is exhaustive over the live model: adding a column without
classifying it fails `test_every_column_is_classified`.
"""
from __future__ import annotations

import uuid as _uuid

from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from app.db.models import ProvenanceRecord
from app.services.integrity_service import ChainRow, compute_record_hash, verify_chain_rows
from proof_helpers import seed_chain, verify

HASHED = {"uuid", "workspace_id", "file_path", "inserted_code", "model_name", "timestamp_iso",
          "prompt_sha256", "prev_hash", "record_hash"}
COMMITTED = {"prompt_messages", "content_sha256", "lifecycle_state"}
UNPROTECTED = {
    "id", "user_id", "request_uuid", "file_uri", "cursor_line", "cursor_column", "model_parameters",
    "raw_model_response", "surrounding_context", "context_snapshot", "embeddings", "ast_snapshot",
    "embedding_vector", "embedding_model", "risk_score", "token_count", "cost_usd", "is_redacted",
    "is_encrypted", "lineage_node_id", "routing_decision", "confidence_breakdown", "quarantine_status",
    "quarantine_reason", "quarantine_recall_id", "quarantined_at", "license_status",
    "license_match_license", "license_similarity", "provenance_payload", "created_at", "updated_at",
}


def test_every_column_is_classified():
    cols = {c.name for c in ProvenanceRecord.__table__.columns}
    classified = HASHED | COMMITTED | UNPROTECTED
    assert cols == classified, f"unclassified: {cols - classified}; stale: {classified - cols}"
    assert not (HASHED & COMMITTED or HASHED & UNPROTECTED or COMMITTED & UNPROTECTED)


def test_hash_function_covers_exactly_the_HASHED_inputs():
    import inspect

    params = set(inspect.signature(compute_record_hash).parameters)
    assert params == {"record_uuid", "workspace_id", "file_path", "inserted_code", "model_name",
                      "prompt_sha256", "timestamp_iso", "prev_hash"}


def _row(**kw) -> ChainRow:
    base = dict(uuid="u", workspace_id="w", file_path="f", inserted_code="c", model_name="m",
                prompt_sha256=None, prompt_messages=None, timestamp_iso="t", prev_hash=None, record_hash=None)
    base.update(kw)
    r = ChainRow(**base)
    h = compute_record_hash(record_uuid=r.uuid, workspace_id=r.workspace_id, file_path=r.file_path,
                            inserted_code=r.inserted_code, model_name=r.model_name,
                            prompt_sha256=r.prompt_sha256, timestamp_iso=r.timestamp_iso, prev_hash=r.prev_hash)
    return ChainRow(**{**{f: getattr(r, f) for f in r.__dataclass_fields__}, "record_hash": h})


@settings(max_examples=200, deadline=None)
@given(
    st.sampled_from(["uuid", "workspace_id", "file_path", "inserted_code", "model_name", "timestamp_iso", "prompt_sha256"]),
    st.text(min_size=1, max_size=6, alphabet=st.characters(blacklist_categories=("Cs",))),
)
def test_mutating_any_HASHED_field_breaks_the_walk(field, suffix):
    good = _row()
    assert verify_chain_rows([good], lambda r: True).ok
    old = getattr(good, field)
    bad = ChainRow(**{**{f: getattr(good, f) for f in good.__dataclass_fields__}, field: (old or "") + suffix})
    verdict = verify_chain_rows([bad], lambda r: True)
    assert not verdict.ok and verdict.first_break_index == 0


def test_COMMITTED_prompt_and_content_are_checked_against_their_digests():
    from app.services.integrity_service import compute_content_sha256, compute_prompt_sha256

    prompt = [{"role": "user", "content": "p"}]
    good = _row(prompt_sha256=compute_prompt_sha256(prompt), prompt_messages=prompt,
                content_sha256=compute_content_sha256("c"))
    assert verify_chain_rows([good], lambda r: True).ok
    base = {f: getattr(good, f) for f in good.__dataclass_fields__}
    assert not verify_chain_rows([ChainRow(**{**base, "prompt_messages": [{"role": "user", "content": "q"}]})], lambda r: True).ok
    assert not verify_chain_rows([ChainRow(**{**base, "content_sha256": "0" * 64})], lambda r: True).ok


def test_UNPROTECTED_columns_can_be_rewritten_without_detection(client, make_user, db_query):
    """COUNTEREXAMPLE (documented, not fixed here): these edits leave /integrity/verify green."""
    admin = make_user(role="admin")
    chain = seed_chain(db_query, admin.workspace_id, 2)

    async def _rewrite(session):
        rec = (await session.execute(select(ProvenanceRecord).where(ProvenanceRecord.uuid == _uuid.UUID(chain[0]["uuid"])))).scalar_one()
        rec.risk_score = 0
        rec.provenance_payload = {"metadata": {"riskAssessment": {"reasons": ["rewritten by a DBA"]}}}
        rec.user_id = _uuid.uuid4()
        rec.raw_model_response = "a different model response"
        await session.commit()

    db_query(_rewrite)
    assert verify(client, admin)["ok"] is True
