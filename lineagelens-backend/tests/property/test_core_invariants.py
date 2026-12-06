"""Property-based tests for core algorithmic, serialization, and crypto invariants.

Covers:
  - Normalizer totality (normalize_ingest_payload)
  - Confidence score in [0, 1] & evidence weights sum to 1.0
  - Risk score bounds [0, 100] & monotonicity
  - Encryption round-trip (AES-256-GCM + seal_fields / reveal_record + scrubbing)
  - Agent Trace export/import round-trip
  - OpenVEX v0.2.0 and OSV 1.6.0 schema validity
"""
from __future__ import annotations

import json
import uuid as uuid_pkg
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from hypothesis import given, settings as hyp_settings, strategies as st

from app.api.routes.agent_trace import _record_uuid_for
from app.core.evidence import CLAIM_CLASSES, classify_record_claims
from app.schemas.agent_trace import AgentTraceDocument, SPEC_VERSION
from app.schemas.exposure import (
    OPENVEX_CONTEXT,
    OSV_SCHEMA_VERSION,
    OSVAffected,
    OSVAffectedPackage,
    OSVDocument,
    OSVReference,
    OpenVexDocument,
    OpenVexStatement,
    OpenVexVulnerability,
)
from app.services.agent_trace_service import (
    agent_trace_to_provenance_payload,
    compute_import_hash,
    record_to_agent_trace,
)
from app.services.confidence_service import (
    ConfidenceInputs,
    compute_confidence,
    trigram_jaccard,
)
from app.services.encryption_service import decrypt_payload, encrypt_payload, generate_key
from app.services.ingest_normalizer import normalize_ingest_payload
from app.services.record_crypto import (
    CIPHERTEXT_FIELD,
    apply_revealed,
    reveal_record,
    scrub_provenance_payload,
    seal_fields,
)
from app.services.risk_service import (
    RISK_LEVEL_FLOORS,
    RISK_LEVEL_RANGES,
    compute_risk_from_record,
    compute_risk_score,
    risk_level_for_score,
)


# ─── Shared strategies ────────────────────────────────────────────────────────

_JSON_PRIMITIVES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10**9, max_value=10**9),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    st.text(max_size=60),
)

_JSON_VALUES = st.recursive(
    _JSON_PRIMITIVES,
    lambda children: st.one_of(
        st.lists(children, max_size=5),
        st.dictionaries(st.text(min_size=1, max_size=20), children, max_size=5),
    ),
    max_leaves=20,
)

_CAPTURE_STATUSES = st.sampled_from(
    ["full", "metadata_only", "tunnel_only", "file_diff", "unavailable", "unknown_custom"]
)

_AWARE_DT = st.datetimes(
    min_value=datetime(2020, 1, 1),
    max_value=datetime(2030, 12, 31),
).map(lambda dt: dt.replace(tzinfo=UTC))


# ─── 1. Normalizer totality ───────────────────────────────────────────────────

@hyp_settings(max_examples=50, deadline=None)
@given(
    file_path=st.text(min_size=1, max_size=80).filter(lambda s: bool(s.strip())),
    payload=st.dictionaries(
        keys=st.one_of(
            st.sampled_from([
                "id", "uuid", "requestUuid", "workspaceId", "insertedText",
                "insertedCode", "model", "modelName", "timestampIso", "prompt",
                "surroundingContext", "contextSnapshot", "captureStatus", "records",
            ]),
            st.text(min_size=1, max_size=20),
        ),
        values=_JSON_VALUES,
        max_size=10,
    ),
    workspace_id=st.text(min_size=1, max_size=40).filter(lambda s: bool(s.strip())),
)
def test_normalizer_totality_with_file_path(file_path: str, payload: dict, workspace_id: str):
    """normalize_ingest_payload must normalize any dict with a filePath without unhandled crashes."""
    full_payload = {**payload, "filePath": file_path}
    try:
        out = normalize_ingest_payload(full_payload, workspace_id=workspace_id)
    except ValueError:
        return
    assert isinstance(out.record_uuid, uuid_pkg.UUID)
    assert out.timestamp_iso.tzinfo is not None
    assert isinstance(out.file_path, str) and len(out.file_path) >= 1
    assert isinstance(out.inserted_text, str)
    assert out.net_added_lines >= 0
    assert out.workspace_id == workspace_id
    assert out.confidence_breakdown is not None
    assert len(out.confidence_breakdown) == 5


@hyp_settings(max_examples=50, deadline=None)
@given(
    payload=st.dictionaries(st.text(min_size=1, max_size=20), _JSON_VALUES, max_size=8),
    workspace_id=st.text(min_size=1, max_size=40).filter(lambda s: bool(s.strip())),
)
def test_normalizer_totality_on_arbitrary_dicts(payload: dict, workspace_id: str):
    """normalize_ingest_payload on arbitrary dicts only returns NormalizedIngestPayload or raises ValueError."""
    try:
        out = normalize_ingest_payload(payload, workspace_id=workspace_id)
        assert isinstance(out.record_uuid, uuid_pkg.UUID)
        assert out.timestamp_iso.tzinfo is not None
    except ValueError:
        pass


@hyp_settings(max_examples=25, deadline=None)
@given(bad=st.one_of(st.none(), st.integers(), st.text(), st.lists(st.integers()), st.booleans()))
def test_normalizer_rejects_non_dicts_with_value_error(bad):
    with pytest.raises(ValueError):
        normalize_ingest_payload(bad, workspace_id="ws-prop")


# ─── 2. Confidence score bounds & weight sum ──────────────────────────────────

@hyp_settings(max_examples=60, deadline=None)
@given(
    capture_status=_CAPTURE_STATUSES,
    req_present=st.booleans(),
    req_matches=st.booleans(),
    prompt_ts=st.one_of(st.none(), _AWARE_DT),
    insert_ts=_AWARE_DT,
    raw_resp=st.one_of(st.none(), st.text(max_size=200)),
    inserted=st.text(max_size=200),
    tool_name=st.one_of(st.none(), st.sampled_from(["cursor", "claude-code", "copilot", "aider", "custom-ide"])),
    user_agent=st.one_of(st.none(), st.text(max_size=40)),
    provider=st.one_of(st.none(), st.sampled_from(["anthropic", "openai", "google", "ollama"])),
)
def test_confidence_bounds_and_weights_sum_to_one(
    capture_status,
    req_present,
    req_matches,
    prompt_ts,
    insert_ts,
    raw_resp,
    inserted,
    tool_name,
    user_agent,
    provider,
):
    inputs = ConfidenceInputs(
        capture_status=capture_status,
        request_uuid_present=req_present,
        request_uuid_matches_capture=req_matches,
        prompt_timestamp=prompt_ts,
        insertion_timestamp=insert_ts,
        raw_model_response=raw_resp,
        inserted_text=inserted,
        tool_name=tool_name,
        user_agent=user_agent,
        provider=provider,
    )
    res = compute_confidence(inputs)
    assert 0.0 <= res.value <= 1.0
    assert res.method == "weighted_evidence_v1"
    assert len(res.evidence) == 5
    assert sum(e.weight for e in res.evidence) == pytest.approx(1.0, abs=1e-9)
    for item in res.evidence:
        assert 0.0 <= item.contribution <= item.weight + 1e-9
    assert res.level in {"very_high", "high", "medium", "low", "very_low"}


@hyp_settings(max_examples=40, deadline=None)
@given(a=st.text(max_size=120), b=st.text(max_size=120))
def test_trigram_jaccard_bounds_and_symmetry(a: str, b: str):
    jab = trigram_jaccard(a, b)
    jba = trigram_jaccard(b, a)
    assert 0.0 <= jab <= 1.0
    assert jab == pytest.approx(jba, abs=1e-12)


# ─── 3. Risk score bounds & monotonicity ──────────────────────────────────────

@hyp_settings(max_examples=60, deadline=None)
@given(
    code=st.text(max_size=500),
    prompt=st.one_of(st.none(), st.lists(st.dictionaries(st.text(max_size=10), st.text(max_size=20)), max_size=3)),
    model=st.one_of(st.none(), st.text(max_size=40)),
    file_path=st.one_of(st.none(), st.text(max_size=120)),
)
def test_risk_score_bounds_and_level_partition(code, prompt, model, file_path):
    score, reasons, categories = compute_risk_score(code, prompt, model, file_path)
    assert 0 <= score <= 100
    assert reasons == sorted(set(reasons))
    assert categories == sorted(set(categories))
    level = risk_level_for_score(score)
    lo, hi = RISK_LEVEL_RANGES[level]
    assert lo <= score <= hi


@hyp_settings(max_examples=50, deadline=None)
@given(
    base_code=st.text(alphabet=st.characters(whitelist_categories=("Ll", "Nd", "Zs")), max_size=200),
    risky_snippet=st.sampled_from([
        "\nsubprocess.run(cmd, shell=True)\n",
        "\nresult = eval(user_input)\n",
        "\nAPI_KEY = 'sk-secret-1234567890'\n",
        "\nelement.innerHTML = data\n",
        "\nSELECT * FROM users\n",
    ]),
    file_path=st.one_of(st.none(), st.text(max_size=60)),
)
def test_risk_score_monotonicity(base_code: str, risky_snippet: str, file_path: str | None):
    """Adding a risky snippet, dropping the prompt, or adding security path never lowers risk."""
    prompt = [{"role": "user", "content": "write safe code"}]
    s_base, _, _ = compute_risk_score(base_code, prompt, "gpt-4o", file_path)
    s_risky, _, _ = compute_risk_score(base_code + risky_snippet, prompt, "gpt-4o", file_path)
    s_no_prompt, _, _ = compute_risk_score(base_code, None, "gpt-4o", file_path)
    assert s_risky >= s_base
    assert s_no_prompt >= s_base


@hyp_settings(max_examples=40, deadline=None)
@given(
    code=st.text(max_size=300),
    prompt_status=st.sampled_from(["captured", "missing", "unavailable", ""]),
    confidence=st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0, allow_nan=False)),
)
def test_insights_risk_agentic_monotonicity(code, prompt_status, confidence):
    rec = {
        "insertedCode": code,
        "promptStatus": prompt_status,
        "filePath": "/src/auth/login.py",
        "confidence": {"correlation": confidence} if confidence is not None else {},
    }
    s_non_agentic, _, _ = compute_risk_from_record(rec, is_agentic=False)
    s_agentic, _, _ = compute_risk_from_record(rec, is_agentic=True)
    assert s_non_agentic >= 0
    assert s_agentic >= s_non_agentic


# ─── 4. Encryption round-trip & scrubbing ─────────────────────────────────────

@hyp_settings(max_examples=40, deadline=None)
@given(obj=_JSON_VALUES)
def test_aes_gcm_encrypt_decrypt_roundtrip(obj):
    key = generate_key()
    if obj is None:
        assert encrypt_payload(key, obj) is None
        return
    ct = encrypt_payload(key, obj)
    assert isinstance(ct, str)
    pt = decrypt_payload(key, ct)
    assert pt == obj


@hyp_settings(max_examples=30, deadline=None)
@given(
    prompt_msgs=st.one_of(st.none(), st.lists(st.dictionaries(st.text(min_size=1, max_size=10), st.text(max_size=40), max_size=3), max_size=3)),
    surr_ctx=st.one_of(st.none(), st.dictionaries(st.sampled_from(["before", "after"]), st.text(max_size=50), max_size=2)),
    ctx_snap=st.one_of(st.none(), st.dictionaries(st.sampled_from(["agentTool", "gitUser"]), st.text(max_size=40), max_size=2)),
    raw_resp=st.one_of(st.none(), st.text(max_size=100)),
)
def test_seal_and_reveal_record_roundtrip_and_wrong_key_fail_closed(
    prompt_msgs, surr_ctx, ctx_snap, raw_resp
):
    sealed = seal_fields(
        prompt_messages=prompt_msgs,
        surrounding_context=surr_ctx,
        context_snapshot=ctx_snap,
        raw_model_response=raw_resp,
    )
    if prompt_msgs is not None:
        assert CIPHERTEXT_FIELD in sealed.prompt_messages
    if surr_ctx is not None:
        assert CIPHERTEXT_FIELD in sealed.surrounding_context
    if ctx_snap is not None:
        assert CIPHERTEXT_FIELD in sealed.context_snapshot

    rec = SimpleNamespace(
        uuid=uuid_pkg.uuid4(),
        is_encrypted=True,
        prompt_messages=sealed.prompt_messages,
        surrounding_context=sealed.surrounding_context,
        context_snapshot=sealed.context_snapshot,
        raw_model_response=sealed.raw_model_response,
    )
    rev = reveal_record(rec, sealed.key)
    assert rev.available is True
    assert rev.prompt_messages == prompt_msgs
    assert rev.surrounding_context == surr_ctx
    assert rev.context_snapshot == ctx_snap
    assert rev.raw_model_response == raw_resp

    # Missing key fails closed
    assert reveal_record(rec, None).available is False
    # Wrong key fails closed without raising if any sealed field is non-None
    if any(x is not None for x in (prompt_msgs, surr_ctx, ctx_snap, raw_resp)):
        other_key = generate_key()
        assert reveal_record(rec, other_key).available is False

    # apply_revealed with unavailable wipes sensitive fields
    payload = {"promptMessages": "leak", "surroundingContext": "leak", "rawModelResponse": "leak", "contextSnapshot": "leak"}
    apply_revealed(payload, reveal_record(rec, None))
    assert payload["promptMessages"] is None
    assert payload["surroundingContext"] is None
    assert payload["rawModelResponse"] is None
    assert payload["contextSnapshot"] is None


@hyp_settings(max_examples=30, deadline=None)
@given(
    secret=st.text(min_size=12, max_size=50, alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"))),
    keep_code=st.text(min_size=12, max_size=50, alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"))),
)
def test_scrub_provenance_payload_strips_secrets_keeps_code(secret: str, keep_code: str):
    if secret == keep_code:
        return
    payload = {
        "prompt": {"messages": [{"role": "user", "content": secret}], "body": secret},
        "custom": {"nestedCopy": secret},
        "insertedText": keep_code,
    }
    scrubbed = scrub_provenance_payload(payload, sealed_values=(secret,), keep=(keep_code,))
    dumped = json.dumps(scrubbed)
    assert secret not in dumped
    assert scrubbed["insertedText"] == keep_code


# ─── 5. Agent Trace export / import round-trip ────────────────────────────────

@hyp_settings(max_examples=40, deadline=None)
@given(
    rec_uuid=st.uuids(),
    workspace_id=st.text(min_size=1, max_size=24, alphabet=st.characters(whitelist_categories=("Ll", "Nd"))),
    file_path=st.text(min_size=1, max_size=80).filter(lambda s: bool(s.strip())),
    inserted_code=st.text(min_size=1, max_size=200),
    model_name=st.one_of(st.none(), st.sampled_from(["gpt-4o", "claude-sonnet-4", "llama-3.1-70b"])),
    cursor_line=st.one_of(st.none(), st.integers(min_value=0, max_value=5000)),
    net_lines=st.integers(min_value=1, max_value=200),
    conf_val=st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0, allow_nan=False)),
    tool_name=st.one_of(st.none(), st.sampled_from(["cursor", "claude-code", "copilot"])),
)
def test_agent_trace_export_import_roundtrip(
    rec_uuid, workspace_id, file_path, inserted_code, model_name, cursor_line, net_lines, conf_val, tool_name
):
    ts = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    rec = SimpleNamespace(
        uuid=rec_uuid,
        workspace_id=workspace_id,
        file_path=file_path,
        timestamp_iso=ts,
        inserted_code=inserted_code,
        content_sha256=None,
        model_name=model_name,
        cursor_line=cursor_line,
        provenance_payload={
            "normalizedEvent": {
                "source": {"toolName": tool_name},
                "confidence": {"value": conf_val, "level": "high" if conf_val and conf_val >= 0.65 else "low"},
                "diff": {"netAddedLines": net_lines},
            }
        },
    )
    doc = record_to_agent_trace(rec, exported_at=ts.isoformat())
    assert doc.version == SPEC_VERSION
    assert doc.id == str(rec_uuid)
    assert len(doc.files) == 1
    rng = doc.files[0].conversations[0].ranges[0]
    assert rng.start_line >= 1
    assert rng.end_line >= rng.start_line
    contrib = doc.files[0].conversations[0].contributor
    assert contrib.type in {"human", "ai", "mixed", "unknown"}

    # JSON round-trip through Pydantic schema
    raw_json = doc.model_dump_json()
    reloaded = AgentTraceDocument.model_validate_json(raw_json)
    assert reloaded == doc

    # Import payload builder preserves key attribution metadata
    imported = agent_trace_to_provenance_payload(reloaded, workspace_id, ts.isoformat())
    assert imported["uuid"] == str(rec_uuid)
    assert imported["workspaceId"] == workspace_id
    assert imported["filePath"] == file_path
    assert imported["normalizedEvent"]["model"]["name"] == model_name
    assert imported["normalizedEvent"]["source"]["toolName"] == tool_name
    assert imported["normalizedEvent"]["confidence"]["value"] == conf_val
    assert imported["normalizedEvent"]["diff"]["netAddedLines"] == net_lines

    # Import hash deterministic and first pair keeps original doc UUID
    assert _record_uuid_for(doc.id, 0, 0) == doc.id
    p_sha, r_hash = compute_import_hash(reloaded, prev_hash=None)
    assert isinstance(p_sha, str) and len(p_sha) == 64
    assert isinstance(r_hash, str) and len(r_hash) == 64


# ─── 6. OpenVEX / OSV schema validity ─────────────────────────────────────────

@hyp_settings(max_examples=40, deadline=None)
@given(
    workspace_id=st.text(min_size=1, max_size=24, alphabet=st.characters(whitelist_categories=("Ll", "Nd"))),
    campaign_id=st.integers(min_value=1, max_value=10**6),
    status_val=st.sampled_from(["open", "closed"]),
    member_uuids=st.lists(st.uuids().map(str), max_size=5),
)
def test_openvex_and_osv_schema_validity(workspace_id, campaign_id, status_val, member_uuids):
    vex_status = "fixed" if status_val == "closed" else "affected"
    products = [f"pkg:lineagelens/{workspace_id}/record@{u}" for u in member_uuids] or [
        f"pkg:lineagelens/{workspace_id}#campaign-{campaign_id}"
    ]
    vex_doc = OpenVexDocument(
        context=OPENVEX_CONTEXT,
        id=f"https://lineagelens.local/exposure/openvex/{workspace_id}/abc",
        timestamp="2026-12-06T00:00:00+00:00",
        statements=[
            OpenVexStatement(
                vulnerability=OpenVexVulnerability(name=f"LL-RECALL-{campaign_id}"),
                products=products,
                status=vex_status,
            )
        ],
    )
    vex_dumped = vex_doc.model_dump(by_alias=True)
    assert vex_dumped["@context"] == OPENVEX_CONTEXT
    assert OpenVexDocument.model_validate(vex_dumped) == vex_doc

    affected = [
        OSVAffected(
            package=OSVAffectedPackage(
                ecosystem="LineageLens",
                name=f"provenance-{u}",
                purl=f"pkg:lineagelens/{workspace_id}/record@{u}",
            ),
            versions=[u],
        )
        for u in member_uuids
    ] or [
        OSVAffected(
            package=OSVAffectedPackage(
                ecosystem="LineageLens",
                name=f"workspace-{workspace_id}",
                purl=f"pkg:lineagelens/{workspace_id}",
            )
        )
    ]
    osv_doc = OSVDocument(
        schema_version=OSV_SCHEMA_VERSION,
        id=f"LL-ADV-{workspace_id[:8].upper()}-{campaign_id}",
        modified="2026-12-06T00:00:00+00:00",
        published="2026-12-06T00:00:00+00:00",
        summary=f"AI Provenance Recall Campaign #{campaign_id} ({status_val})",
        details="Details",
        affected=affected,
        references=[OSVReference(type="ADVISORY", url=f"/recall/{campaign_id}")],
    )
    osv_dumped = osv_doc.model_dump(by_alias=True)
    assert osv_dumped["schemaVersion"] == OSV_SCHEMA_VERSION
    assert OSVDocument.model_validate(osv_dumped) == osv_doc


def test_evidence_claim_classes_total():
    rec = SimpleNamespace(
        file_path="a.py",
        inserted_code="x=1",
        model_name=None,
        prompt_messages=None,
        prompt_sha256=None,
        record_hash=None,
        lifecycle_state="active",
        risk_score=10,
        license_status="not_configured",
    )
    claims = classify_record_claims(rec)
    assert all(c["claimClass"] in CLAIM_CLASSES for c in claims)
