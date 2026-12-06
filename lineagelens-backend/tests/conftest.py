import os
os.environ["APP_ENV"] = "test"
os.environ["BACKEND_MODE"] = "team"
os.environ["NEO4J_ENABLED"] = "false"
os.environ["VECTOR_SEARCH_ENABLED"] = "false"
os.environ["LINEAGE_STRICT_MODE"] = "false"
os.environ["BACKEND_CORS_ORIGINS"] = "http://localhost:3000"
os.environ["JWT_SECRET_KEY"] = "pytest-jwt-secret-key-abcdefghijklmnopqrstuvwxyz0123456789"
os.environ["JWT_REFRESH_SECRET_KEY"] = "pytest-refresh-secret-key-0123456789abcdefghijklmnopqrstuvwxyz"
import uuid as _uuid
from dataclasses import dataclass
import pytest
_DEFAULT_TEST_PASSWORD = "Sup3rSecretTestPw!1"
def _engine_for(database_url: str):
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import StaticPool
    return create_async_engine(database_url, connect_args={"check_same_thread": False, "timeout": 30}, poolclass=StaticPool,)
def _seed_users(database_url: str, users: list[dict]) -> None:
    """Create the schema (idempotent) plus the given workspaces and user rows."""
    import asyncio
    async def _run() -> None:
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
        from app.core.security import hash_password
        from app.db.base import Base
        from app.db.models import UserAccount, Workspace
        engine = _engine_for(database_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
            async with factory() as session:
                seen_ws: set[str] = set()
                for user in users:
                    workspace_id = user["workspace_id"]
                    if workspace_id in seen_ws:
                        continue
                    seen_ws.add(workspace_id)
                    if await session.get(Workspace, workspace_id) is None:
                        session.add(Workspace(id=workspace_id, name=workspace_id))
                for user in users:
                    session.add(UserAccount(id=_uuid.UUID(user["id"]), username=user["username"], password_hash=hash_password(_DEFAULT_TEST_PASSWORD), workspace_id=user["workspace_id"], role=user["role"], is_active=user.get("is_active", True), token_version=0,))
                await session.commit()
        finally:
            await engine.dispose()
    asyncio.run(_run())
@dataclass
class SeededUser:
    id: str
    username: str
    role: str
    workspace_id: str
    token: str
    @property
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}
@pytest.fixture()
def client(tmp_path, monkeypatch):
    """A TestClient bound to a fresh, isolated SQLite database for one test."""
    db_file = tmp_path / "api_test.db"
    database_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("REGISTRATION_ENABLED", "true")
    monkeypatch.setenv("HTTP_MAX_BODY_BYTES", "8192")
    from app.core.config import get_settings
    get_settings.cache_clear()
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as test_client:
        test_client.database_url = database_url  # type: ignore[attr-defined]
        _seed_users(database_url, [{"id": str(_uuid.uuid4()), "username": f"setup-admin-{_uuid.uuid4().hex[:8]}", "role": "admin", "workspace_id": f"setup-ws-{_uuid.uuid4().hex[:8]}",}],)
        yield test_client
    get_settings.cache_clear()
@pytest.fixture()
def make_user(client):
    """Factory: seed a user with a given role/workspace and return it with a token."""
    def _make(role: str = "member", workspace_id: str | None = None, username: str | None = None) -> SeededUser:
        from app.core.config import get_settings
        from app.core.security import create_access_token
        settings = get_settings()
        user_id = str(_uuid.uuid4())
        workspace = workspace_id or f"ws-{_uuid.uuid4().hex[:8]}"
        name = username or f"user-{user_id[:8]}"
        _seed_users(client.database_url, [{"id": user_id, "username": name, "role": role, "workspace_id": workspace}],)
        token, _ = create_access_token(subject=user_id, workspace_id=workspace, scopes=sorted(settings.required_scopes_set), settings=settings, extra_claims={"token_version": 0, "role": role},)
        return SeededUser(id=user_id, username=name, role=role, workspace_id=workspace, token=token)
    return _make
@pytest.fixture()
def db_query(client):
    """Run async fn(session) against the test DB and return its result."""
    import asyncio
    def _run(async_fn):
        async def _wrap():
            from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
            engine = _engine_for(client.database_url)
            try:
                async with async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)() as session:
                    return await async_fn(session)
            finally:
                await engine.dispose()
        return asyncio.run(_wrap())
    return _run

@pytest.fixture()
def seed_record(db_query):
    """Seed a ProvenanceRecord and return its UUID string."""
    def _seed(workspace_id: str, *, model_name: str = "gpt-4o", ts_offset_hours: float = -1.0, file_path: str = "/app/main.py", inserted_code: str = "x = 1") -> str:
        from datetime import UTC, datetime, timedelta
        from app.db.models import ProvenanceRecord
        rec_uuid = _uuid.uuid4()
        async def _ins(session):
            ts = datetime.now(UTC) + timedelta(hours=ts_offset_hours)
            session.add(ProvenanceRecord(uuid=rec_uuid, workspace_id=workspace_id, file_path=file_path, timestamp_iso=ts, inserted_code=inserted_code, model_name=model_name, provenance_payload={}))
            await session.commit()
        db_query(_ins)
        return str(rec_uuid)
    return _seed
