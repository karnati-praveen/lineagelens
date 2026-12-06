from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import uuid
from dataclasses import dataclass, replace as dc_replace
from datetime import UTC, datetime, timedelta
from uuid import UUID as PyUUID

from fastapi import Depends, HTTPException, Request, WebSocket, status
from fastapi.security import OAuth2PasswordBearer
import jwt
from jwt import ExpiredSignatureError, PyJWTError as JWTError
from sqlalchemy import Text, cast, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.session import get_db_session


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)
_PBKDF2_SCHEME = "pbkdf2_sha256"
_PBKDF2_ITERATIONS = 600000
_INVALID_TOKEN_SUBJECT = "Invalid token subject."


def get_client_ip(request: Request, settings: Settings | None = None) -> str | None:
    """Return the real client IP, only trusting X-Forwarded-For from allowlisted proxies.

    This is the canonical implementation — import from here, not from app.main.
    """
    from app.core.rate_limit import effective_client_ip

    trusted_proxy_ips = getattr(settings, "trusted_proxy_ips", None) if settings is not None else None
    peer_host = request.client.host if request.client else None
    return effective_client_ip(
        peer_host,
        request.headers.get("x-forwarded-for", ""),
        request.headers.get("x-real-ip", ""),
        trusted_proxy_ips,
    ) or None


@dataclass(slots=True)
class AuthContext:
    subject: str
    workspace_id: str
    scopes: set[str]
    token_type: str
    token_payload: dict[str, object]


class AuthError(Exception):
    pass


class TokenExpiredError(AuthError):
    pass


# Throttle for ApiKey.last_used_at writes: persisting it on every request turned
# each authenticated call into a write transaction.
_API_KEY_TOUCH_INTERVAL = timedelta(seconds=60)


async def load_active_api_key(
    session: AsyncSession,
    raw_key: str,
    *,
    any_of_scopes: set[str] | frozenset[str] | None = None,
    allow_empty_scopes: bool = False,
):
    """Resolve and validate a static ``llk_`` API key (single implementation).

    Rejects unknown/revoked/expired keys, keys without any of ``any_of_scopes``
    (when given), keys with no scopes at all (unless ``allow_empty_scopes``, used
    by the scope-less ``X-API-Key`` CI gates which never required one), and keys
    whose owning user is missing or deactivated — deactivating a user must also
    kill the keys they minted.
    """
    from app.db.models import ApiKey, UserAccount  # local import: avoid circular dependency

    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    result = await session.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))
    ak = result.scalar_one_or_none()
    if ak is None or not ak.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked API key.")
    now = datetime.now(UTC)
    if ak.expires_at is not None:
        expires_at = ak.expires_at if ak.expires_at.tzinfo else ak.expires_at.replace(tzinfo=UTC)
        if expires_at <= now:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key has expired.")
    key_scopes = set(ak.scopes or [])
    if not key_scopes and not allow_empty_scopes:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key has no assigned scopes.")
    if any_of_scopes is not None and not key_scopes.intersection(any_of_scopes):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API key is missing a required scope: " + " or ".join(sorted(any_of_scopes)) + ".",
        )
    try:
        owner_id = PyUUID(str(ak.user_id))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key owner is invalid.")
    owner_active = await session.scalar(select(UserAccount.is_active).where(UserAccount.id == owner_id))
    if not owner_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key owner is inactive.")

    last_used = ak.last_used_at
    if last_used is not None and last_used.tzinfo is None:
        last_used = last_used.replace(tzinfo=UTC)
    if last_used is None or now - last_used >= _API_KEY_TOUCH_INTERVAL:
        ak.last_used_at = now
        await session.commit()
    return ak


def api_key_header_auth(*any_of_scopes: str):
    """Dependency factory for CI callers authenticating with ``X-API-Key``.

    Returns ``(workspace_id, user_id)``. Replaces the copies that lived in
    routes/github.py and routes/human_review.py.
    """
    from fastapi import Header

    # No scopes named => scope-less CI gate (legacy contract: any active key of an
    # active user). Naming scopes makes them mandatory.
    required = frozenset(any_of_scopes) or None

    async def _dep(
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        session: AsyncSession = Depends(get_db_session),
    ) -> tuple[str, str]:
        if not x_api_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="X-API-Key header required for CI/CD authentication.",
            )
        ak = await load_active_api_key(
            session, x_api_key, any_of_scopes=required, allow_empty_scopes=required is None
        )
        return ak.workspace_id, ak.user_id

    return _dep


async def get_current_auth_context(
    token: str | None = Depends(oauth2_scheme),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> AuthContext:
    from app.db.models import UserAccount  # local import to avoid circular dependency at module load

    if token is None or token.strip() == "":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token.",
        )

    token = token.strip()

    # Static API keys (llk_...) minted via /api-keys or pairing codes authenticate
    # as their owning user with the key's scopes. Same required-scope rule as JWTs.
    if token.startswith("llk_"):
        ak = await load_active_api_key(session, token)
        return AuthContext(
            subject=ak.user_id,
            workspace_id=ak.workspace_id,
            scopes=set(ak.scopes or []),
            token_type="api_key",
            token_payload={},
        )

    try:
        auth = decode_token(
            token.strip(),
            settings,
            expected_token_type="access",
            require_scopes=True,
            use_refresh_secret=False,
        )
    except AuthError as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(error),
        ) from error

    # Verify token_version to prevent use of tokens revoked on logout or password change.
    # All tokens issued by this backend include token_version; absence means a crafted token.
    try:
        token_version_claim = int(auth.token_payload.get("token_version", -1))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed token_version claim.",
        )
    if token_version_claim < 0:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is missing version claim.",
        )
    try:
        user_id = PyUUID(auth.subject)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_INVALID_TOKEN_SUBJECT)

    result = await session.execute(
        select(UserAccount.token_version, UserAccount.is_active).where(UserAccount.id == user_id)
    )
    row = result.one_or_none()
    if row is None or row.token_version != token_version_claim:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has been revoked.")
    if not row.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is inactive.")

    return auth


async def get_ingest_auth_context(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> AuthContext:
    # SECURITY: The proxy static token path is infrastructure-privileged.
    # A valid PROXY_STATIC_TOKEN bypasses per-user auth and grants cross-workspace
    # ingest access (the workspace_id comes from the request body, not a JWT).
    # This token must be treated like a root credential: rotate it if leaked,
    # keep it out of client-side code, and prefer network-level isolation over
    # relying solely on token secrecy.
    static = (settings.proxy_static_token or "").strip()
    tok = (token or "").strip()
    if static and tok and hmac.compare_digest(tok, static):
        try:
            body_bytes = await request.body()
            data = json.loads(body_bytes)
            workspace_id = str(
                data.get("workspaceId") or data.get("workspace_id") or ""
            ).strip()
        except Exception:
            workspace_id = ""
        if not workspace_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Proxy ingest payload must include workspaceId.",
            )
        pinned_workspace = (settings.proxy_static_workspace or "").strip()
        if pinned_workspace and workspace_id != pinned_workspace:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Proxy token is not authorized for this workspace.",
            )
        return AuthContext(
            subject="proxy",
            workspace_id=workspace_id,
            scopes=settings.required_scopes_set,
            token_type="proxy",
            token_payload={},
        )
    auth = await get_current_auth_context(token=token, settings=settings, session=session)
    validate_scopes(
        auth.scopes,
        {"provenance:write", "write"},
        any_of=True,
        error_prefix="API key missing required scope(s): ",
    )
    return auth


def authenticate_websocket(websocket: WebSocket, settings: Settings) -> AuthContext:
    token = extract_websocket_token(websocket)

    if not token:
        raise AuthError("Missing websocket bearer token.")

    return decode_token(
        token,
        settings,
        expected_token_type="access",
        require_scopes=True,
        use_refresh_secret=False,
    )


def create_access_token(
    *,
    subject: str,
    workspace_id: str,
    scopes: list[str] | set[str] | tuple[str, ...],
    settings: Settings,
    extra_claims: dict[str, object] | None = None,
) -> tuple[str, datetime]:
    expires_at = datetime.now(tz=UTC) + timedelta(minutes=settings.jwt_access_token_ttl_minutes)

    payload: dict[str, object] = {
        "sub": subject,
        "workspace_id": workspace_id,
        "scopes": sorted({scope.strip() for scope in scopes if scope.strip()}),
        "token_type": "access",
        "iat": int(datetime.now(tz=UTC).timestamp()),
        "exp": int(expires_at.timestamp()),
    }

    if settings.jwt_audience:
        payload["aud"] = settings.jwt_audience

    if settings.jwt_issuer:
        payload["iss"] = settings.jwt_issuer

    if extra_claims:
        payload.update(extra_claims)

    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return token, expires_at


def create_refresh_token(
    *,
    subject: str,
    workspace_id: str,
    settings: Settings,
    extra_claims: dict[str, object] | None = None,
) -> tuple[str, datetime]:
    expires_at = datetime.now(tz=UTC) + timedelta(minutes=settings.jwt_refresh_token_ttl_minutes)

    payload: dict[str, object] = {
        "sub": subject,
        "workspace_id": workspace_id,
        "scopes": [],
        "token_type": "refresh",
        "jti": str(uuid.uuid4()),
        "iat": int(datetime.now(tz=UTC).timestamp()),
        "exp": int(expires_at.timestamp()),
    }

    if settings.jwt_audience:
        payload["aud"] = settings.jwt_audience

    if settings.jwt_issuer:
        payload["iss"] = settings.jwt_issuer

    if extra_claims:
        payload.update(extra_claims)

    token = jwt.encode(payload, settings.refresh_secret_key, algorithm=settings.jwt_algorithm)
    return token, expires_at


def decode_token(
    token: str,
    settings: Settings,
    *,
    expected_token_type: str = "access",
    require_scopes: bool = True,
    use_refresh_secret: bool = False,
) -> AuthContext:
    decode_kwargs: dict[str, object] = {
        "algorithms": [settings.jwt_algorithm],
        "options": {
            "verify_aud": True,
            "verify_iss": True,
            "require": ["exp", "iat", "aud", "iss"],
        },
        "audience": settings.jwt_audience,
        "issuer": settings.jwt_issuer,
    }

    secret_key = settings.refresh_secret_key if use_refresh_secret else settings.jwt_secret_key

    try:
        payload = jwt.decode(token, secret_key, **decode_kwargs)
    except ExpiredSignatureError as error:
        raise TokenExpiredError("Token has expired.") from error
    except JWTError as error:
        raise AuthError("Invalid bearer token.") from error

    if not isinstance(payload, dict):
        raise AuthError("Malformed token payload.")

    subject = str(payload.get("sub", "")).strip()
    workspace_id = str(payload.get("workspace_id") or payload.get("workspaceId") or payload.get("workspace") or "").strip()
    token_type = str(payload.get("token_type") or "access").strip().lower()

    if not subject:
        raise AuthError("Token is missing subject.")

    if not workspace_id:
        raise AuthError("Token is missing workspace scope.")

    if token_type != expected_token_type:
        raise AuthError("Token type mismatch.")

    token_scopes = parse_scopes(payload.get("scopes") or payload.get("scope"))
    missing_scopes = settings.required_scopes_set.difference(token_scopes)

    if require_scopes and missing_scopes:
        raise AuthError(
            "Token missing required scope(s): " + ", ".join(sorted(missing_scopes))
        )

    return AuthContext(
        subject=subject,
        workspace_id=workspace_id,
        scopes=token_scopes,
        token_type=token_type,
        token_payload=payload,
    )


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        _PBKDF2_ITERATIONS,
    )

    return "$".join(
        [
            _PBKDF2_SCHEME,
            str(_PBKDF2_ITERATIONS),
            base64.urlsafe_b64encode(salt).decode("ascii"),
            base64.urlsafe_b64encode(digest).decode("ascii"),
        ]
    )


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, iterations_str, salt_b64, digest_b64 = stored_hash.split("$", 3)
    except ValueError:
        return False

    if scheme != _PBKDF2_SCHEME:
        return False

    try:
        iterations = int(iterations_str)
        salt = base64.urlsafe_b64decode(_pad_base64(salt_b64))
        expected_digest = base64.urlsafe_b64decode(_pad_base64(digest_b64))
    except Exception:
        return False

    actual_digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )

    return hmac.compare_digest(actual_digest, expected_digest)


def extract_websocket_token(websocket: WebSocket) -> str | None:
    auth_header = websocket.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token

    settings = getattr(websocket.app.state, "settings", None)
    if isinstance(settings, Settings) and settings.ws_allow_subprotocol_token:
        protocol_token = extract_token_from_subprotocol_header(
            websocket.headers.get("sec-websocket-protocol", "")
        )
        if protocol_token:
            return protocol_token

    return None


def extract_token_from_subprotocol_header(raw_subprotocols: str) -> str | None:
    if not raw_subprotocols:
        return None

    protocols = [entry.strip() for entry in raw_subprotocols.split(",") if entry.strip()]
    if not protocols:
        return None

    for index, protocol in enumerate(protocols):
        token = _match_protocol_to_token(protocol, index, protocols)
        if token:
            return token

    return None


def _match_protocol_to_token(protocol: str, index: int, protocols: list[str]) -> str | None:
    normalized = protocol.strip()
    lower = normalized.lower()

    for prefix, offset in (("bearer ", 7), ("bearer.", 7), ("token.", 6), ("jwt.", 4)):
        if lower.startswith(prefix) and len(normalized) > offset:
            return normalized[offset:].strip()

    if lower == "bearer" and index + 1 < len(protocols):
        fallback_token = protocols[index + 1].strip()
        return fallback_token if fallback_token else None

    return None


def require_role(*roles: str):
    """Dependency factory that accepts a list of allowed roles and raises 403 if user role is not in the list.

    Valid roles: "admin", "member", "reviewer", "viewer"
    "admin" implicitly satisfies any role requirement.

    Usage:
        @router.delete("/...", dependencies=[Depends(require_role("admin"))])
        async def handler(auth: AuthContext = Depends(require_role("admin", "reviewer"))): ...
    """
    allowed = set(roles)

    async def _check(
        auth: AuthContext = Depends(get_current_auth_context),
        session: AsyncSession = Depends(get_db_session),
    ) -> AuthContext:
        try:
            user_id = PyUUID(auth.subject)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_INVALID_TOKEN_SUBJECT)

        from app.db.models import UserAccount  # local import to avoid circular dependency

        result = await session.execute(
            select(UserAccount.role, UserAccount.is_active).where(UserAccount.id == user_id)
        )
        row = result.one_or_none()
        if row is None or not row.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account not found or inactive.",
            )
        if row.role != "admin" and row.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Required role(s): {', '.join(sorted(allowed))}. Your role: {row.role}.",
            )
        # Return a new AuthContext carrying the DB-verified role so handlers
        # always see live role state, not a potentially stale JWT claim.
        return dc_replace(auth, token_payload={**auth.token_payload, "role": row.role})

    return _check


# Thin wrapper: require_admin is equivalent to require_role("admin") but
# kept as a named dependency for readability and backward compatibility.
require_admin = require_role("admin")


def validate_scopes(
    granted_scopes: set[str] | list[str] | tuple[str, ...],
    required_scopes: set[str] | list[str] | tuple[str, ...],
    *,
    any_of: bool = False,
    error_prefix: str = "Missing required scope(s): ",
) -> None:
    """Validate that granted_scopes satisfy required_scopes.

    - If any_of=False: all required scopes must be present.
    - If any_of=True: at least one required scope must be present.

    Raises HTTPException(403 FORBIDDEN) so developers and clients can see the issue directly.
    """
    granted = set(granted_scopes or [])
    required = set(required_scopes or [])
    if any_of:
        if not granted.intersection(required):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"{error_prefix}" + " or ".join(sorted(required)) + ".",
            )
    else:
        missing = required.difference(granted)
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"{error_prefix}" + ", ".join(sorted(missing)) + ".",
            )


def require_scopes(*scopes: str, any_of: bool = False):
    """Reusable FastAPI dependency factory for scope enforcement.

    Mirrors require_role(*roles) so scope requirements can be declared cleanly
    at router or endpoint level.

    Usage:
        @router.post("/records", dependencies=[Depends(require_scopes("provenance:write"))])
        async def create_record(auth: AuthContext = Depends(require_scopes("provenance:write"))):
            ...
    """
    required = set(scopes)

    async def _check(
        auth: AuthContext = Depends(get_current_auth_context),
    ) -> AuthContext:
        validate_scopes(auth.scopes, required, any_of=any_of)
        return auth

    return _check


async def get_verified_user_role(session: AsyncSession, auth: AuthContext) -> str:
    try:
        user_id = PyUUID(auth.subject)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_INVALID_TOKEN_SUBJECT)

    from app.db.models import UserAccount  # local import to avoid circular dependency

    result = await session.execute(
        select(UserAccount.role, UserAccount.is_active).where(UserAccount.id == user_id)
    )
    row = result.one_or_none()
    if row is None or not row.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account not found or inactive.")
    return row.role


def build_record_visibility_clause(
    record_uuid_column,
    *,
    workspace_id: str,
    user_id: str,
    is_admin: bool,
):
    from app.db.models import ResourcePermission
    from app.db.sql_helpers import dashless

    if is_admin:
        return literal(True)

    # Strip dashes from both sides: ProvenanceRecord.uuid is stored dashless
    # on SQLite (Uuid) while ResourcePermission.record_uuid is dashed text.
    rec_key = func.replace(cast(record_uuid_column, Text), "-", "")
    perm_key = dashless(ResourcePermission.record_uuid)

    user_permission_exists = exists(
        select(ResourcePermission.id).where(
            ResourcePermission.workspace_id == workspace_id,
            perm_key == rec_key,
            ResourcePermission.user_id == user_id,
            ResourcePermission.can_view.is_(True),
        )
    )
    any_permission_exists = exists(
        select(ResourcePermission.id).where(
            ResourcePermission.workspace_id == workspace_id,
            perm_key == rec_key,
        )
    )
    return or_(user_permission_exists, ~any_permission_exists)


async def require_auth_rate_limit(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """FastAPI dependency: strict per-IP rate limit for authentication endpoints.

    Applies AUTH_RATE_LIMIT_MAX_REQUESTS / AUTH_RATE_LIMIT_WINDOW_SECONDS (default
    10 req / 60 s) per client IP, independent of the global HTTP rate limit.
    This limits password-guessing attacks without affecting normal API traffic.
    """
    if not settings.rate_limit_enabled:
        return
    limiter = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        return
    client_ip = get_client_ip(request, settings) or "unknown"
    key = f"auth:{client_ip}"
    decision = await limiter.acheck(
        key=key,
        limit=settings.auth_rate_limit_max_requests,
        window_seconds=settings.auth_rate_limit_window_seconds,
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many authentication attempts. Please try again later.",
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )


def ensure_workspace_scope(auth: AuthContext, workspace_id: str | None) -> None:
    if workspace_id is not None and workspace_id != auth.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace mismatch: cannot access a different workspace.",
        )


def parse_scopes(raw_scopes: object) -> set[str]:
    if isinstance(raw_scopes, str):
        return {scope.strip() for scope in raw_scopes.split() if scope.strip()}

    if isinstance(raw_scopes, (list, tuple, set)):
        return {str(scope).strip() for scope in raw_scopes if str(scope).strip()}

    return set()


def _pad_base64(value: str) -> str:
    remainder = len(value) % 4
    if remainder == 0:
        return value

    return value + ("=" * (4 - remainder))
