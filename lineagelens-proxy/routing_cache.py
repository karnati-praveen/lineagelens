"""
Routing policy cache for the LineageLens proxy.

Fetches workspace routing policies from the backend and holds them in
an in-memory dict keyed by (workspace_id, provider).  A background task
refreshes the cache every ROUTING_CACHE_TTL_SECONDS seconds.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

from config import BACKEND_URL, INGEST_TOKEN

logger = logging.getLogger("lineagelens-proxy.routing_cache")

ROUTING_CACHE_TTL_SECONDS = int(os.environ.get("ROUTING_CACHE_TTL_SECONDS", "60"))

# (workspace_id, provider) -> {"policy": dict, "fetched_at": float}
_cache: dict[tuple[str, str], dict] = {}
_cache_lock = asyncio.Lock()

_refresh_task: asyncio.Task | None = None
_refresh_in_flight = False
_routing_http_client: httpx.AsyncClient | None = None


def _get_routing_client() -> httpx.AsyncClient:
    global _routing_http_client
    if _routing_http_client is None:
        _routing_http_client = httpx.AsyncClient(timeout=10.0)
    return _routing_http_client


async def close_routing_client() -> None:
    """Close the shared routing-cache HTTP client on shutdown."""
    global _routing_http_client
    if _routing_http_client is not None:
        await _routing_http_client.aclose()
        _routing_http_client = None


async def _fetch_all_policies() -> list[dict]:
    """Call GET /policies/routing/internal and return a list of policy dicts."""
    if not INGEST_TOKEN:
        logger.debug("BACKEND_INGEST_TOKEN not configured — skipping routing policy fetch")
        return []
    try:
        resp = await _get_routing_client().get(
            f"{BACKEND_URL}/policies/routing/internal",
            headers={"X-Backend-Token": INGEST_TOKEN},
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()
        return data.get("policies", []) if isinstance(data, dict) else []
    except Exception as exc:
        logger.warning("routing cache: failed to fetch policies from backend: %s", exc)
        return []


async def refresh_all() -> None:
    """Fetch all enabled routing policies and update the cache."""
    global _refresh_in_flight
    if _refresh_in_flight:
        return
    _refresh_in_flight = True
    try:
        policies = await _fetch_all_policies()
        now = time.monotonic()
        async with _cache_lock:
            for p in policies:
                workspace_id = p.get("workspaceId") or p.get("workspace_id", "")
                provider = p.get("provider", "")
                if workspace_id and provider:
                    _cache[(workspace_id, provider)] = {"policy": p, "fetched_at": now}
        logger.debug("routing cache: refreshed %d policies", len(policies))
    finally:
        _refresh_in_flight = False


async def _refresh_loop() -> None:
    """Background task: refresh the routing policy cache every TTL seconds."""
    while True:
        await asyncio.sleep(ROUTING_CACHE_TTL_SECONDS)
        try:
            await refresh_all()
        except Exception as exc:
            logger.warning("routing cache refresh loop error: %s", exc)


async def init_routing_cache() -> None:
    """Load policies once at startup and start the background refresh loop."""
    global _refresh_task
    await refresh_all()
    _refresh_task = asyncio.create_task(_refresh_loop())
    _refresh_task.add_done_callback(
        lambda t: logger.warning("routing cache refresh loop exited: %s", t.exception())
        if not t.cancelled() and t.exception() else None
    )
    logger.info("routing cache initialised (TTL=%ds)", ROUTING_CACHE_TTL_SECONDS)


async def get_policy(workspace_id: str, provider: str) -> dict | None:
    """Return the cached routing policy for (workspace_id, provider), or None."""
    if not workspace_id or not provider:
        return None

    key = (workspace_id, provider)
    now = time.monotonic()

    # Lock-free read: entries are replaced atomically, never mutated in place.
    entry = _cache.get(key)

    if entry is None:
        try:
            resp = await _get_routing_client().get(
                f"{BACKEND_URL}/policies/routing/internal",
                params={"workspace_id": workspace_id, "provider": provider},
                headers={"X-Backend-Token": INGEST_TOKEN},
                timeout=5.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                policies = data.get("policies", []) if isinstance(data, dict) else []
                fetched = time.monotonic()
                async with _cache_lock:
                    for p in policies:
                        ws = p.get("workspaceId") or p.get("workspace_id", "")
                        pv = p.get("provider", "")
                        if ws and pv:
                            _cache[(ws, pv)] = {"policy": p, "fetched_at": fetched}
                    entry = _cache.get(key)
        except Exception as exc:
            logger.debug("routing cache: per-workspace fetch failed: %s", exc)

    if entry is None:
        return None

    # Trigger background refresh if stale without spawning duplicate tasks.
    if not _refresh_in_flight and (now - entry["fetched_at"]) > ROUTING_CACHE_TTL_SECONDS:
        asyncio.create_task(refresh_all())

    policy = entry["policy"]
    return policy if policy.get("enabled") else None


def cancel_refresh_loop() -> None:
    """Cancel the background refresh task (called on app shutdown)."""
    if _refresh_task and not _refresh_task.done():
        _refresh_task.cancel()
