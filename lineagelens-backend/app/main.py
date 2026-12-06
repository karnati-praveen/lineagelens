from __future__ import annotations
import importlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp
from app.core.config import Settings, get_settings
from app.core.rate_limit import InMemoryRateLimiter
from app.db.session import create_engine_from_settings, create_session_factory, initialize_database
from app.services.neo4j_service import Neo4jLineageService
_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
_HTTP_RESPONSE_START = "http.response.start"
_SETUP_BYPASS_PREFIXES = ("/setup", "/health", "/auth/login", "/auth/register", "/auth/sso/callback", "/invite-accept", "/leads", "/connect/redeem")
_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "localhost", ""})
_TIER_LABELS = {"lite": "LineageLens Lite", "plus": "LineageLens Plus", "max": "LineageLens Max"}
_TIER_MCP = {"lite": False, "plus": True, "max": True}
_ROUTE_MODULES = (
    "auth", "ingest", "lineage", "provenance", "deletion", "search", "explain", "insights",
    "export", "team", "report", "webhooks", "workspaces", "ws_capture", "audit", "analytics",
    "bulk", "comments", "tags", "saved_queries", "retention", "policies", "permissions",
    "alert_config", "reviews", "developers", "api_keys", "diff", "github", "quality",
    "scheduled_reports", "sso", "setup", "integrity", "notary", "agent_trace", "agent_actions",
    "incidents", "recall", "trust", "attestation", "indemnity", "license_scan", "human_review",
    "leads", "key_registry", "capsule", "continuity_drill", "connect", "witness", "exposure",
)
logger = logging.getLogger(__name__)
DEFAULT_APP_TITLE = "AI Provenance Backend"
DEFAULT_APP_VERSION = "0.1.0"
class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"ts": time.time(), "level": record.levelname, "logger": record.name, "msg": record.getMessage()}
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry)
def get_runtime_settings(request: Request) -> Settings:
    s = getattr(request.app.state, "settings", None)
    return s if isinstance(s, Settings) else get_settings()
def get_client_ip(request: Request, settings: Settings | None = None) -> str | None:
    from app.core.security import get_client_ip as _get_client_ip
    return _get_client_ip(request, settings or get_runtime_settings(request))
class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        async def send_with_headers(message):
            if message["type"] == _HTTP_RESPONSE_START:
                headers = message.setdefault("headers", [])
                existing = {n.lower() for n, _ in headers}
                defaults = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cross-origin-opener-policy", b"same-origin"),
                    (b"cross-origin-resource-policy", b"same-site"),
                    (b"permissions-policy", b"geolocation=(), microphone=(), camera=(), payment=()"),
                    (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self';"),
                ]
                for name, val in defaults:
                    if name not in existing:
                        headers.append((name, val))
                app_state = scope.get("app").state if scope.get("app") is not None else None
                cs = getattr(app_state, "settings", None)
                if isinstance(cs, Settings) and cs.app_env.strip().lower() == "production" and b"strict-transport-security" not in existing:
                    headers.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
            await send(message)
        await self.app(scope, receive, send_with_headers)
class SetupGuardMiddleware:
    """Redirect all traffic to /setup until the first admin account exists."""
    def __init__(self, app: ASGIApp):
        self.app = app
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "/")
        if path.startswith(_SETUP_BYPASS_PREFIXES):
            await self.app(scope, receive, send)
            return
        app_state = scope.get("app").state if scope.get("app") is not None else None
        if app_state is None or getattr(app_state, "setup_complete", False):
            await self.app(scope, receive, send)
            return
        try:
            session_factory = getattr(app_state, "db_session_factory", None)
            if session_factory is not None:
                from sqlalchemy import func, select
                from app.db.models import UserAccount
                async with session_factory() as session:
                    count = (await session.execute(select(func.count()).select_from(UserAccount))).scalar_one() or 0
                if count > 0:
                    app_state.setup_complete = True
                    await self.app(scope, receive, send)
                    return
        except Exception:
            logger.warning("Setup guard DB check failed; redirecting to /setup.", exc_info=True)
        await send({"type": _HTTP_RESPONSE_START, "status": 302, "headers": [(b"location", b"/setup"), (b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
class RequestGuardsMiddleware(BaseHTTPMiddleware):
    MAX_QUERY_PARAMS = 100
    async def dispatch(self, request: Request, call_next):
        cs = get_runtime_settings(request)
        if len(request.query_params.multi_items()) > self.MAX_QUERY_PARAMS:
            return JSONResponse(status_code=422, content={"detail": "Too many query parameters."})
        if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            cl = request.headers.get("content-length")
            if cl:
                try:
                    if int(cl) > cs.http_max_body_bytes:
                        return JSONResponse(status_code=413, content={"detail": "Request body too large."})
                except ValueError:
                    return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header."})
        if not cs.rate_limit_enabled or request.url.path == "/health":
            return await call_next(request)
        limiter = request.app.state.rate_limiter
        client_ip = get_client_ip(request, cs)
        key = f"http:{client_ip}"
        try:
            decision = await limiter.acheck(key=key, limit=cs.rate_limit_max_requests, window_seconds=cs.rate_limit_window_seconds)
        except Exception as exc:
            if isinstance(limiter, InMemoryRateLimiter):
                raise
            logger.warning("HTTP rate limiter unavailable, switching to in-memory fallback: %s", exc)
            limiter = InMemoryRateLimiter(cs.rate_limit_max_tracked_keys)
            request.app.state.rate_limiter = limiter
            decision = await limiter.acheck(key=key, limit=cs.rate_limit_max_requests, window_seconds=cs.rate_limit_window_seconds)
        if not decision.allowed:
            logger.warning("HTTP rate limit exceeded: client=%s path=%s", client_ip, request.url.path)
            return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded.", "retryAfterSeconds": decision.retry_after_seconds}, headers={"Retry-After": str(decision.retry_after_seconds), "X-RateLimit-Limit": str(decision.limit), "X-RateLimit-Remaining": "0"},)
        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(decision.limit)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
        return response
class StreamingBodyLimitMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or str(scope.get("method", "")).upper() in {"GET", "HEAD", "OPTIONS"}:
            await self.app(scope, receive, send)
            return
        app_state = scope.get("app").state if scope.get("app") is not None else None
        cs = getattr(app_state, "settings", None)
        max_bytes = cs.http_max_body_bytes if isinstance(cs, Settings) else get_settings().http_max_body_bytes
        seen_bytes, rejected, rejection_sent = 0, False, False
        async def send_rejection() -> None:
            nonlocal rejection_sent
            if rejection_sent:
                return
            rejection_sent = True
            await send({"type": _HTTP_RESPONSE_START, "status": 413, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"detail":"Request body too large."}', "more_body": False})
        async def receive_with_limit():
            nonlocal seen_bytes, rejected
            if rejected:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] != "http.request":
                return message
            seen_bytes += len(message.get("body", b""))
            if seen_bytes > max_bytes:
                rejected = True
                await send_rejection()
                return {"type": "http.disconnect"}
            return message
        async def send_unless_rejected(message):
            if not rejected:
                await send(message)
        await self.app(scope, receive_with_limit, send_unless_rejected)
async def _seed_admin_user(session_factory, settings: Settings) -> None:
    username = (settings.admin_seed_username or "").strip().lower()
    password = (settings.admin_seed_password or "").strip()
    if not username or not password:
        return
    from sqlalchemy import func, select
    from app.core.security import hash_password
    from app.db.models import UserAccount, Workspace
    from app.services.default_questions import seed_default_questions
    async with session_factory() as session:
        if (await session.scalar(select(func.count()).select_from(UserAccount)) or 0) > 0:
            logger.info("Admin seed: users already exist, skipping.")
            return
        workspace_id = (settings.admin_seed_workspace_id or "").strip().lower() or username
        user = UserAccount(username=username, password_hash=hash_password(password), workspace_id=workspace_id, role="admin", is_active=True)
        workspace = Workspace(id=workspace_id, name=workspace_id)
        session.add_all([workspace, user])
        await session.flush()
        await session.refresh(user)
        workspace.owner_id = str(user.id)
        await seed_default_questions(session, workspace_id)
        await session.commit()
        logger.info("Admin seed: created admin user '%s' in workspace '%s'.", username, workspace_id)
@asynccontextmanager
async def lifespan(app: FastAPI):
    if os.environ.get("LOG_FORMAT", "").strip().lower() == "json":
        root_logger = logging.getLogger()
        for h in root_logger.handlers:
            h.setFormatter(JsonLogFormatter())
        if not root_logger.handlers:
            h = logging.StreamHandler()
            h.setFormatter(JsonLogFormatter())
            root_logger.addHandler(h)
        logger.info("JSON log format enabled.")
    settings = get_settings()
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    app.state.settings, app.state.db_engine, app.state.db_session_factory = settings, engine, session_factory
    app.title, app.version = settings.app_title, settings.app_version
    from app.core.redis_store import RedisStore
    from app.services.report_scheduler import start_scheduler, stop_scheduler
    redis_client = None
    rate_limiter = InMemoryRateLimiter(settings.rate_limit_max_tracked_keys)
    if settings.redis_url:
        try:
            import redis.asyncio as aioredis
            from app.core.rate_limit_redis import RedisRateLimiter
            redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
            await redis_client.ping()
            rate_limiter = RedisRateLimiter(settings.redis_url, key_prefix=settings.rate_limit_key_prefix)
            logger.info("Redis KV store connected and rate limiter initialised.")
        except Exception as exc:
            logger.warning("Redis unavailable, using in-process fallback: %s", exc)
            if redis_client is not None:
                await redis_client.aclose()
            redis_client = None
    app.state.rate_limiter, app.state.kv_store = rate_limiter, RedisStore(redis_client)
    neo4j_service: Neo4jLineageService | None = None
    app.state.neo4j_service = None
    try:
        await initialize_database(engine)
        await _seed_admin_user(session_factory, settings)
        neo4j_service = await initialize_neo4j_service(settings)
        app.state.neo4j_service = neo4j_service
        start_scheduler(session_factory)
        yield
    finally:
        await stop_scheduler()
        if neo4j_service is not None:
            await neo4j_service.close()
        if hasattr(rate_limiter, "close"):
            await rate_limiter.close()
        if redis_client is not None:
            await redis_client.aclose()
        await engine.dispose()
_docs_enabled = get_settings().app_env.strip().lower() != "production"
app = FastAPI(title=DEFAULT_APP_TITLE, version=DEFAULT_APP_VERSION, lifespan=lifespan, docs_url="/docs" if _docs_enabled else None, redoc_url="/redoc" if _docs_enabled else None, openapi_url="/openapi.json" if _docs_enabled else None,)
@app.exception_handler(Exception)
async def _global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error. Check the server logs."})
_startup_settings = get_settings()
_allowed_hosts, _cors_origins = _startup_settings.trusted_hosts, _startup_settings.cors_origins
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(SetupGuardMiddleware)
app.add_middleware(StreamingBodyLimitMiddleware)
app.add_middleware(RequestGuardsMiddleware)
if _allowed_hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts)
app.add_middleware(CORSMiddleware, allow_origins=_cors_origins, allow_origin_regex=None, allow_credentials=bool(_cors_origins) and "*" not in _cors_origins, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Authorization", "Content-Type", "X-Requested-With", "X-API-Version", "X-Trace-ID", "X-Idempotency-Key"], max_age=600,)
for _mod in _ROUTE_MODULES:
    app.include_router(importlib.import_module(f"app.api.routes.{_mod}").router)
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")
@app.get("/dashboard", include_in_schema=False)
async def dashboard() -> FileResponse:
    return FileResponse(os.path.join(_STATIC_DIR, "dashboard.html"), media_type="text/html")
@app.get("/connect", include_in_schema=False)
async def connect_page() -> FileResponse:
    return FileResponse(os.path.join(_STATIC_DIR, "connect.html"), media_type="text/html")
@app.get("/health")
async def health(request: Request) -> dict[str, object]:
    cs = get_runtime_settings(request)
    pm = cs.product_mode
    body: dict[str, object] = {"status": "ok", "app": cs.app_title, "version": cs.app_version, "productMode": pm, "tierLabel": _TIER_LABELS.get(pm, pm), "mcp": _TIER_MCP.get(pm, False),}
    client_ip = get_client_ip(request, cs) or ""
    if cs.app_env.strip().lower() != "production" and client_ip in _LOOPBACK_IPS:
        body.update({"environment": cs.app_env, "backendMode": cs.backend_mode, "features": {"neo4j": cs.neo4j_enabled, "vectorSearch": cs.vector_search_enabled, "lineageStrictMode": cs.lineage_strict_mode, "mcp": _TIER_MCP.get(pm, False), "provenanceIntegrity": not cs.is_solo_mode, "aiBomExport": not cs.is_solo_mode,},})
    return body
async def initialize_neo4j_service(settings: Settings) -> Neo4jLineageService | None:
    if not settings.neo4j_enabled:
        logger.info("Neo4j is disabled; starting backend without graph lineage.")
        return None
    neo4j_service: Neo4jLineageService | None = None
    try:
        neo4j_service = Neo4jLineageService(settings)
        await neo4j_service.ensure_constraints()
        logger.info("Neo4j lineage initialized successfully.")
        return neo4j_service
    except Exception as error:
        if neo4j_service is not None:
            try:
                await neo4j_service.close()
            except Exception:
                logger.debug("Failed to close partially initialized Neo4j service.")
        if settings.lineage_strict_mode:
            logger.exception("Neo4j initialization failed in strict lineage mode.")
            raise
        logger.warning("Neo4j is unavailable; continuing without lineage: %s", error)
        return None
