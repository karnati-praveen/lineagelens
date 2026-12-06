"""Tests for the dynamic routing policy endpoints."""
from __future__ import annotations
import os
import uuid
from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient

BACKEND_TOKEN = "test-ingest-token-abc123"
_VALID_UPSERT_BODY = {"workspaceId": "ws-test", "provider": "anthropic", "mappings": {"simple": "claude-haiku-4-5-20251001", "standard": "claude-sonnet-4-6", "complex": "claude-opus-4-7"}, "enabled": True}

@pytest.fixture(scope="module", autouse=True)
def set_backend_token():
    from app.core.config import get_settings
    os.environ["BACKEND_INGEST_TOKEN"] = BACKEND_TOKEN; get_settings.cache_clear()
    yield
    os.environ.pop("BACKEND_INGEST_TOKEN", None); get_settings.cache_clear()

@pytest.fixture(scope="module")
def app():
    try: import aiosqlite  # noqa: F401
    except ModuleNotFoundError: pytest.skip("aiosqlite not installed")
    from app.main import app as _app
    return _app

@pytest.fixture(scope="module")
def client(app):
    with TestClient(app) as c: yield c

def _make_tok(client, user, role=None):
    body = {"username": user, "password": "Password123!", "workspaceId": "ws-test", **({"role": role} if role else {})}
    client.post("/auth/setup", json=body)
    resp = client.post("/auth/token", data={"username": user, "password": "Password123!"})
    tok = resp.json().get("access_token") if resp.status_code == 200 else None
    if not tok: pytest.skip("Could not obtain token")
    return tok

@pytest.fixture
def admin_token(client): return _make_tok(client, "testadmin")
@pytest.fixture
def member_token(client): return _make_tok(client, "testmember", role="member")
def auth_header(token: str) -> dict: return {"Authorization": f"Bearer {token}"}

def test_model_schema_and_defaults():
    from app.api.routes.policies import PROVIDER_DEFAULT_MAPPINGS, RoutingPolicyUpsert, VALID_ROUTING_PROVIDERS, _serialize_routing_policy
    from app.db.models import ProvenanceRecord, RoutingPolicy
    p = RoutingPolicy(id=uuid.uuid4(), workspace_id="ws-abc", provider="anthropic", mappings={"simple": "haiku", "standard": "sonnet", "complex": "opus"}, enabled=True, created_by="user-1", created_at=datetime(2026, 1, 1, tzinfo=timezone.utc), updated_at=datetime(2026, 1, 2, tzinfo=timezone.utc))
    d = _serialize_routing_policy(p)
    assert (d["workspaceId"], d["provider"], d["mappings"]["simple"], d["enabled"], d["createdBy"]) == ("ws-abc", "anthropic", "haiku", True, "user-1") and "createdAt" in d and "updatedAt" in d
    assert "uq_routing_policy_workspace_provider" in {c.name for c in RoutingPolicy.__table__.constraints}
    assert "ix_routing_policy_workspace" in {i.name for i in RoutingPolicy.__table__.indexes}
    assert "routing_decision" in {c.name for c in ProvenanceRecord.__table__.columns}
    assert RoutingPolicyUpsert(workspaceId="ws-1", provider="openai", mappings={}, enabled=False).workspace_id == RoutingPolicyUpsert(workspace_id="ws-1", provider="openai", mappings={}, enabled=False).workspace_id == "ws-1"
    assert VALID_ROUTING_PROVIDERS == {"anthropic", "openai", "gemini"}
    for prov, family in (("anthropic", "claude"), ("openai", "gpt"), ("gemini", "gemini")):
        m = PROVIDER_DEFAULT_MAPPINGS[prov]
        assert all(isinstance(m[t], str) and family in m[t].lower() for t in ("simple", "standard", "complex"))
    eff = RoutingPolicyUpsert(workspaceId="ws-1", provider="openai", mappings={}, enabled=True).mappings or PROVIDER_DEFAULT_MAPPINGS["openai"]
    assert eff["simple"] == "gpt-4o-mini" and eff["complex"] == "gpt-4o"

class TestRoutingPolicyHTTP:
    @pytest.fixture(autouse=True)
    def _require_api_mode(self, client):
        try: client.post("/auth/token", data={"username": "__probe__", "password": "__probe__"}).json()
        except Exception: pytest.skip("App is in setup-wizard mode")

    def test_routing_http_crud_rbac_and_internal(self, client, admin_token, member_token):
        empty = client.get("/policies/routing", headers=auth_header(admin_token))
        assert empty.status_code == 200 and "results" in empty.json() and "count" in empty.json()
        assert client.put("/policies/routing", json={**_VALID_UPSERT_BODY, "provider": "bad"}, headers=auth_header(admin_token)).status_code == 400
        assert client.put("/policies/routing", json=_VALID_UPSERT_BODY).status_code in (401, 403, 422)
        assert client.put("/policies/routing", json=_VALID_UPSERT_BODY, headers=auth_header(member_token)).status_code in (403, 422)
        for prov in ("anthropic", "openai", "gemini"):
            assert client.put("/policies/routing", json={**_VALID_UPSERT_BODY, "provider": prov}, headers=auth_header(admin_token)).status_code == 200
        res = client.get("/policies/routing", headers=auth_header(admin_token)).json()
        assert {"anthropic", "openai", "gemini"}.issubset({p["provider"] for p in res["results"]}) and res["count"] >= 3
        upd = client.put("/policies/routing", json={**_VALID_UPSERT_BODY, "enabled": False}, headers=auth_header(admin_token))
        assert upd.status_code == 200 and upd.json()["enabled"] is False
        assert client.get("/policies/routing/internal", headers={"X-Backend-Token": "wrong"}).status_code == 401
        intl = client.get("/policies/routing/internal", headers={"X-Backend-Token": BACKEND_TOKEN})
        assert intl.status_code == 200 and isinstance(intl.json()["policies"], list)
