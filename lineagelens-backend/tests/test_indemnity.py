"""Tests for app.services.indemnity_service — eligibility evaluation + certificate issuance."""
from __future__ import annotations
import json as _json
import os
import uuid as uuid_pkg
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

for k, v in [("JWT_SECRET_KEY", "pytest-jwt-secret-key-abcdefghijklmnopqrstuvwxyz0123456789"), ("APP_ENV", "test"), ("BACKEND_MODE", "team"), ("BACKEND_CORS_ORIGINS", "http://localhost:3000")]:
    os.environ.setdefault(k, v)

@pytest.fixture(autouse=True)
def clear_attestation_cache():
    from app.core import attestation as att_mod
    att_mod._load_private_key.cache_clear(); yield; att_mod._load_private_key.cache_clear()

def _make_record(*, uuid=None, workspace_id="ws-test", risk_score=30, license_status="clean", license_match_license=None, model_name="claude-sonnet-4-6"):
    return MagicMock(uuid=uuid or uuid_pkg.uuid4(), workspace_id=workspace_id, risk_score=risk_score, license_status=license_status, license_match_license=license_match_license, model_name=model_name)

def _make_policy(*, id=1, workspace_id="ws-test", name="default", max_risk_score=70, require_license_clean=True, require_human_review=False, allowed_models=None, unknown_review_pass=False, cert_ttl_days=90):
    return MagicMock(id=id, workspace_id=workspace_id, name=name, rules_json={"max_risk_score": max_risk_score, "require_license_clean": require_license_clean, "require_human_review": require_human_review, "allowed_models": allowed_models or [], "unknown_review_pass": unknown_review_pass, "cert_ttl_days": cert_ttl_days})

class _FakeScalarResult:
    def __init__(self, value): self._value = value
    def scalar_one_or_none(self): return self._value
    def one_or_none(self): return (self._value,) if self._value is not None else None
    def scalars(self): return self
    def all(self): return [self._value] if self._value is not None else []

class _FakeSession:
    def __init__(self, record=None):
        self._record, self.added, self._id_counter = record, [], 100
    async def execute(self, stmt): return _FakeScalarResult(self._record)
    def add(self, obj):
        self.added.append(obj)
        if not getattr(obj, "id", None):
            object.__setattr__(obj, "id", self._id_counter); self._id_counter += 1
    async def flush(self):
        for obj in self.added:
            if not getattr(obj, "id", None):
                try: obj.id = self._id_counter; self._id_counter += 1
                except Exception: pass

@pytest.mark.asyncio
@pytest.mark.parametrize("rec_kw,pol_kw,records_override,expected,substr", [
    ({"risk_score": 90}, {"max_risk_score": 70}, None, False, "risk score"),
    ({"risk_score": 20, "license_status": "match", "license_match_license": "GPL-3.0"}, {"require_license_clean": True}, None, False, "license"),
    ({"risk_score": 20, "license_status": "clean"}, {"require_license_clean": True, "require_human_review": False}, None, True, None),
    ({"risk_score": 10, "license_status": "clean"}, {"require_human_review": True, "unknown_review_pass": False}, None, False, "unknown"),
    ({"risk_score": 10, "license_status": "clean"}, {"require_human_review": True, "unknown_review_pass": True}, None, True, None),
    ({}, {}, [], False, None),
])
async def test_evaluate_eligibility_cases(rec_kw, pol_kw, records_override, expected, substr):
    from app.services.indemnity_service import evaluate_eligibility
    record = _make_record(**rec_kw)
    policy = _make_policy(**pol_kw)
    fetched = [record] if records_override is None else records_override
    with patch("app.services.indemnity_service._fetch_records_for_scope", AsyncMock(return_value=fetched)), patch("app.services.indemnity_service._get_review_status", AsyncMock(return_value="unknown")):
        result = await evaluate_eligibility(_FakeSession(record), "ws-test", "record", str(record.uuid), policy)
    assert result["eligible"] is expected
    if substr: assert any(substr in r.lower() for r in result["reasons"])
    if records_override == []: assert result["records_evaluated"] == 0

@pytest.mark.asyncio
async def test_issue_certificate_signed_ineligible_expiry_audit_and_isolation():
    from app.core.attestation import SignedAttestation, verify_attestation
    from app.services.indemnity_service import evaluate_eligibility, issue_certificate
    rec_ok, pol_ok = _make_record(risk_score=10, license_status="clean"), _make_policy(cert_ttl_days=30)
    audit_calls = []
    async def _fake_audit(*args, **kwargs): audit_calls.append(kwargs)
    with patch("app.services.indemnity_service._fetch_records_for_scope", AsyncMock(return_value=[rec_ok])), patch("app.services.indemnity_service._get_review_status", AsyncMock(return_value="unknown")), patch("app.services.indemnity_service._get_chain_tip", AsyncMock(return_value="prev-hash-abc")), patch("app.services.indemnity_service.log_audit_event", side_effect=_fake_audit):
        cert, att = await issue_certificate(_FakeSession(rec_ok), workspace_id="ws-test", scope="record", scope_ref=str(rec_ok.uuid), policy=pol_ok, issued_by="user-1")
    assert cert.eligibility == "eligible" and att is not None and cert.expires_at and cert.expires_at > datetime.now(tz=UTC)
    assert verify_attestation(SignedAttestation(statement=_json.loads(att.statement_json), signature=att.signature, public_key_id=att.public_key_id)) is True
    assert audit_calls and audit_calls[0]["action"] == "indemnity_certificate_issued"
    rec_bad = _make_record(risk_score=95)
    with patch("app.services.indemnity_service._fetch_records_for_scope", AsyncMock(return_value=[rec_bad])), patch("app.services.indemnity_service._get_review_status", AsyncMock(return_value="unknown")), patch("app.services.indemnity_service._get_chain_tip", AsyncMock(return_value=None)), patch("app.services.indemnity_service.log_audit_event", AsyncMock()):
        cert_bad, att_bad = await issue_certificate(_FakeSession(rec_bad), workspace_id="ws-test", scope="record", scope_ref=str(rec_bad.uuid), policy=_make_policy(max_risk_score=70), issued_by="user-1")
    assert cert_bad.eligibility == "ineligible" and att_bad is None and cert_bad.attestation_id is None
    with patch("app.services.indemnity_service._fetch_records_for_scope", AsyncMock(return_value=[])):
        iso = await evaluate_eligibility(_FakeSession(), "ws-test", "record", str(_make_record(workspace_id="ws-other").uuid), _make_policy(workspace_id="ws-test"))
    assert iso["eligible"] is False and iso["records_evaluated"] == 0
