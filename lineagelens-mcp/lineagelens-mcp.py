#!/usr/bin/env python3
"""LineageLens MCP Server"""
import json
import logging
import os
import re
import urllib.parse
from typing import Any
import httpx
from mcp.server.fastmcp import FastMCP
logger = logging.getLogger(__name__)
_BACKEND_URL_ENV: str = os.environ.get("LINEAGELENS_BACKEND_URL", "").strip().rstrip("/")
_API_KEY: str = os.environ.get("LINEAGELENS_API_KEY", "").strip()
_STATIC_TOKEN: str = os.environ.get("LINEAGELENS_ACCESS_TOKEN", "").strip()
_USERNAME: str = os.environ.get("LINEAGELENS_USERNAME", "").strip()
_PASSWORD: str = os.environ.get("LINEAGELENS_PASSWORD", "").strip()
SEARCH_ENDPOINT = "/search"
_DEFAULT_BACKEND_CANDIDATES = [os.environ.get("LINEAGELENS_BACKEND_URL", "http://localhost:8787"), "http://127.0.0.1:8787",]
BACKEND_URL: str = _BACKEND_URL_ENV or _DEFAULT_BACKEND_CANDIDATES[0]
mcp = FastMCP(
    "lineagelens-mcp",
    instructions=(
        "LineageLens MCP Server — AI code provenance query interface.\n\n"
        "RECOMMENDED SETUP (Plus / Max):\n"
        "  1. In the LineageLens dashboard go to Settings → API Keys and create a key.\n"
        "  2. Set LINEAGELENS_API_KEY=<key> and LINEAGELENS_BACKEND_URL=<url>.\n"
        "  Alternatively, set LINEAGELENS_ACCESS_TOKEN (a pre-obtained JWT) or\n"
        "  LINEAGELENS_USERNAME + LINEAGELENS_PASSWORD with a dedicated read-only member account.\n\n"
        "AUTH PRECEDENCE: LINEAGELENS_API_KEY > LINEAGELENS_ACCESS_TOKEN > username/password.\n\n"
        "TOKEN LIFECYCLE: JWT tokens are cached in memory and refreshed automatically on 401.\n"
        "If authentication fails persistently, restart the MCP server — it will re-login.\n\n"
        "BACKEND DISCOVERY: If LINEAGELENS_BACKEND_URL is not set, the server will\n"
        "auto-discover a local backend at http://localhost:8787."
    ),
)
_cached_token: str | None = None
_cached_refresh_token: str | None = None
_backend_discovered: bool = False
async def discover_backend_url(client: httpx.AsyncClient) -> str | None:
    """Try common local endpoints and return the first healthy one."""
    for url in _DEFAULT_BACKEND_CANDIDATES:
        try:
            resp = await client.get(f"{url}/health", timeout=2.0)
            if resp.status_code == 200:
                logger.info("MCP: Auto-discovered backend at %s", url)
                return url
        except Exception:
            continue
    return None
async def _ensure_backend_url(client: httpx.AsyncClient) -> None:
    """Set BACKEND_URL via auto-discovery if it was not provided via env."""
    global BACKEND_URL, _backend_discovered
    if _BACKEND_URL_ENV or _backend_discovered:
        return
    discovered = await discover_backend_url(client)
    if discovered:
        BACKEND_URL = discovered
    _backend_discovered = True
async def _login(client: httpx.AsyncClient) -> str:
    global _cached_refresh_token
    if not _USERNAME or not _PASSWORD:
        raise RuntimeError("Authentication required. Set LINEAGELENS_ACCESS_TOKEN or " "LINEAGELENS_USERNAME + LINEAGELENS_PASSWORD environment variables.")
    resp = await client.post(f"{BACKEND_URL}/auth/login", json={"username": _USERNAME, "password": _PASSWORD},)
    resp.raise_for_status()
    body = resp.json()
    _cached_refresh_token = body.get("refreshToken") or None
    return body["accessToken"]
async def _refresh_access_token(client: httpx.AsyncClient) -> str | None:
    """Try to get a new access token using the cached refresh token."""
    global _cached_refresh_token, _cached_token
    if not _cached_refresh_token:
        return None
    try:
        resp = await client.post(f"{BACKEND_URL}/auth/refresh", json={"refreshToken": _cached_refresh_token},)
        if not resp.is_success:
            _cached_refresh_token = None
            return None
        body = resp.json()
        new_access = body.get("accessToken")
        if not new_access:
            _cached_refresh_token = None
            return None
        _cached_refresh_token = body.get("refreshToken") or _cached_refresh_token
        return new_access
    except Exception:
        logger.exception("MCP: Token refresh request failed")
        _cached_refresh_token = None
        return None
async def _get_valid_token(client: httpx.AsyncClient) -> str | None:
    global _cached_token
    if _STATIC_TOKEN:
        return _STATIC_TOKEN
    if _cached_token:
        return _cached_token
    try:
        token = await _login(client)
        _cached_token = token
        return token
    except Exception:
        logger.exception("MCP: Failed to authenticate with backend")
        return None
async def _get_token() -> str:
    async with httpx.AsyncClient(timeout=12.0) as client:
        await _ensure_backend_url(client)
        token = await _get_valid_token(client)
    if token is None:
        raise RuntimeError("Cannot authenticate with LineageLens backend. " "Check LINEAGELENS_USERNAME/PASSWORD and that the backend is running.")
    return token
_AUTH_ERROR_MSG = ("Authentication failed. To fix:\n" "1. Ensure LINEAGELENS_USERNAME and LINEAGELENS_PASSWORD are set\n" "2. Check the backend is running: curl http://localhost:8787/health\n" "3. Verify the user exists: lineagelens status")
_BACKEND_UNREACHABLE_MSG = ("Error: LineageLens backend is unreachable at {url}. " "Start it with  lineagelens start  and verify it is healthy at {url}/health.")
_NEO4J_UNAVAILABLE_MSG = ("Lineage graph is disabled on this instance. Enable Neo4j to use this feature.\n" "See: lineagelens start --mode max")
def _handle_status_error(status_code: int, detail: str, url: str) -> str | None:
    """Return a user-friendly message for known HTTP error codes, or None to raise."""
    if status_code == 403:
        detail_lower = detail.lower()
        if "lite" in detail_lower or "not available" in detail_lower or "upgrade" in detail_lower:
            return f"Error: {detail}"
        return _AUTH_ERROR_MSG
    if status_code == 401:
        return _AUTH_ERROR_MSG
    if status_code == 503 and "neo4j" in detail.lower():
        return _NEO4J_UNAVAILABLE_MSG
    return None
async def _req(method: str, path: str, **kwargs: Any) -> Any:
    global _cached_token
    full_url = f"{BACKEND_URL}{path}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        await _ensure_backend_url(client)
        if _API_KEY:
            headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {_API_KEY}"}
            try:
                resp = await client.request(method, full_url, headers=headers, **kwargs)
            except httpx.ConnectError:
                raise RuntimeError(_BACKEND_UNREACHABLE_MSG.format(url=BACKEND_URL))
            except httpx.TimeoutException:
                raise RuntimeError(f"Error: Request to LineageLens backend timed out ({full_url}). " "The backend may be overloaded or unresponsive.")
            if resp.status_code == 401:
                raise RuntimeError(f"API key was rejected by {path}. " "Verify LINEAGELENS_API_KEY is active, unrevoked, and has the required scopes.")
        else:
            token = await _get_valid_token(client)
            if token is None:
                return _AUTH_ERROR_MSG
            headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {token}"}
            try:
                resp = await client.request(method, full_url, headers=headers, **kwargs)
            except httpx.ConnectError:
                raise RuntimeError(_BACKEND_UNREACHABLE_MSG.format(url=BACKEND_URL))
            except httpx.TimeoutException:
                raise RuntimeError(f"Error: Request to LineageLens backend timed out ({full_url}). " "The backend may be overloaded or unresponsive.")
            if resp.status_code == 401 and not _STATIC_TOKEN:
                _cached_token = None
                try:
                    token = await _refresh_access_token(client) or await _login(client)
                    _cached_token = token
                except Exception as exc:
                    logger.exception("MCP: Re-authentication failed")
                    raise RuntimeError(_AUTH_ERROR_MSG) from exc
                headers["Authorization"] = f"Bearer {token}"
                try:
                    resp = await client.request(method, full_url, headers=headers, **kwargs)
                except httpx.ConnectError:
                    raise RuntimeError(_BACKEND_UNREACHABLE_MSG.format(url=BACKEND_URL))
    if not resp.is_success:
        ct = resp.headers.get("content-type", "")
        if "application/json" in ct:
            try:
                detail = str(resp.json().get("detail", ""))[:300] or resp.text[:300]
            except Exception:
                detail = resp.text[:300]
        else:
            detail = resp.text[:300]
        friendly = _handle_status_error(resp.status_code, detail, BACKEND_URL)
        if friendly:
            raise RuntimeError(friendly)
        raise RuntimeError(f"Backend returned {resp.status_code}: {detail}")
    try:
        return resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        body_preview = resp.text[:300] if resp.text else ""
        raise RuntimeError(f"Backend returned non-JSON response. Preview: {body_preview!r}") from exc
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE,)
def _validate_uuid(raw: str) -> str | None:
    """Return the normalized UUID if valid, else None."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not _UUID_RE.match(cleaned):
        return None
    return cleaned
def _format_tool_error(exc: Exception) -> str:
    """Return a tool-result-safe error string from an exception."""
    msg = str(exc)
    if msg.startswith("Error:") or msg.startswith("Authentication failed") or msg.startswith("Lineage graph"):
        return msg
    return f"Error: {msg}"
@mcp.tool()
async def search_provenance(query: str, file_path: str = "", model: str = "", model_family: str = "", category: str = "", review_status: str = "", date_from: str = "", date_to: str = "", limit: int = 10,) -> str:
    """Search LineageLens for AI-generated code by natural language query."""
    try:
        body: dict[str, Any] = {"query": query, "limit": min(max(1, limit), 50)}
        if file_path:
            body["filePath"] = file_path
        if model:
            body["model"] = model
        if model_family:
            body["modelFamily"] = model_family
        if category:
            body["category"] = category
        if review_status:
            body["reviewStatus"] = review_status
        if date_from:
            body["dateFrom"] = date_from
        if date_to:
            body["dateTo"] = date_to
        data = await _req("POST", SEARCH_ENDPOINT, json=body)
        if isinstance(data, str):
            return data
        results = data.get("results", [])
        warnings = data.get("warnings", [])
        if not results:
            msg = "No matching provenance records found."
            if warnings:
                msg += "\nWarnings: " + "; ".join(warnings)
            return msg
        lines = [f"Found {data.get('count', len(results))} result(s):\n"]
        for i, r in enumerate(results, 1):
            lines.extend(_format_search_result(i, r))
        if warnings:
            lines.append("Warnings: " + "; ".join(warnings))
        return "\n".join(lines)
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def get_record(uuid: str) -> str:
    """Fetch the full provenance record for an AI-generated code event."""
    try:
        normalized = _validate_uuid(uuid)
        if normalized is None:
            return f"Error: invalid UUID format. Expected 8-4-4-4-12 hex (e.g. 1a2b3c4d-...), got {uuid!r}."
        data = await _req("GET", f"/provenance/{normalized}")
        if isinstance(data, str):
            return data
        record = data.get("record", data)
        try:
            return json.dumps(record, indent=2, default=str)
        except (TypeError, ValueError) as exc:
            return f"Error: record contains non-serializable data: {exc}"
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def get_insights() -> str:
    """Get the LineageLens governance dashboard for your workspace."""
    try:
        data = await _req("POST", "/insights/dashboard", json={})
        if isinstance(data, str):
            return data
        gs = data.get("summary", {})
        controls = data.get("complianceControls", [])
        high_risk = data.get("highRiskRecords", [])
        lines = ["=== LineageLens Governance Dashboard ===\n"]
        lines.append(f"Total Records:    {gs.get('totalRecords', '—')}")
        lines.append(f"Prompt Capture:   {_pct(gs.get('promptCaptureRate'))}")
        lines.append(f"Avg Risk Score:   {_pct(gs.get('avgRiskScore'))}")
        lines.append(f"High Risk:        {gs.get('highRiskRecords', '—')}")
        lines.append(f"Critical:         {gs.get('criticalRecords', '—')}")
        lines.append(f"Unique Files:     {gs.get('uniqueFiles', '—')}")
        lines.append(f"Unique Models:    {gs.get('uniqueModels', '—')}")
        lines.append(f"AI Lines Added:   {gs.get('totalNetAddedLines', '—')}")
        lines.append(f"Agent Sessions:   {gs.get('uniqueAgentSessions', '—')}")
        lines.append(f"Team Members:     {len(data.get('memberStats', []))}")
        if controls:
            lines.append("\nCompliance Controls:")
            lines.extend(_format_compliance_controls(controls))
        if high_risk:
            lines.append(f"\nTop High-Risk Records ({len(high_risk)} shown):")
            lines.extend(_format_high_risk_records(high_risk[:8]))
        return "\n".join(lines)
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def explain_record(uuid: str) -> str:
    """Generate a plain-English explanation of an AI-generated code provenance record."""
    try:
        normalized = _validate_uuid(uuid)
        if normalized is None:
            return f"Error: invalid UUID format. Expected 8-4-4-4-12 hex, got {uuid!r}."
        data = await _req("POST", "/explain", json={"uuid": normalized})
        if isinstance(data, str):
            return data
        explanation = data.get("explanation", "No explanation returned.")
        model = data.get("model", "unknown")
        source = data.get("source", "")
        return f"[Explained by {model} via {source}]\n\n{explanation}"
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def list_recent(limit: int = 10, file_path: str = "") -> str:
    """List the most recently captured AI code insertions in your workspace."""
    try:
        body: dict[str, Any] = {"limit": min(max(1, limit), 50)}
        if file_path:
            body["filePath"] = file_path
        data = await _req("POST", SEARCH_ENDPOINT, json=body)
        if isinstance(data, str):
            return data
        results = data.get("results", [])
        if not results:
            return "No recent provenance records found."
        lines = [f"Recent AI captures ({data.get('count', len(results))} record(s)):\n"]
        for i, r in enumerate(results, 1):
            ts = (r.get("timestampIso") or "")[:19] or "—"
            fp = r.get("filePath") or "—"
            mdl = r.get("model") or "—"
            uid = (r.get("uuid") or "?")[:8]
            lines.append(f"[{i:02}] {ts}  {fp}")
            lines.append(f"      model={mdl}  uuid={uid}…")
            snippet = (r.get("snippet") or "").strip()
            if snippet:
                flat = snippet[:120].replace("\n", " ")
                lines.append(f"      {flat}")
            lines.append("")
        return "\n".join(lines)
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def check_file_risk(file_path: str) -> str:
    """Check the AI risk profile for a specific file in your workspace."""
    try:
        data = await _req("POST", SEARCH_ENDPOINT, json={"filePath": file_path, "limit": 50})
    except Exception as exc:
        return _format_tool_error(exc)
    if isinstance(data, str):
        return data
    results = data.get("results", [])
    if not results:
        return f"No AI provenance records found for '{file_path}'."
    risk_counts: dict[str, int] = {"critical": 0, "high": 0, "medium": 0, "low": 0, "unknown": 0}
    models: dict[str, int] = {}
    total = len(results)
    for r in results:
        mdl = r.get("model") or "unknown"
        models[mdl] = models.get(mdl, 0) + 1
        lvl = "unknown"
        try:
            rec = r.get("record") or {}
            ra = rec.get("riskAssessment") or {}
            risk_score = (ra.get("score") or rec.get("riskScore") or rec.get("risk_score") or 0)
            risk_label = ra.get("level") or ra.get("label") or ""
            if risk_label:
                lvl = risk_label.lower()
            elif isinstance(risk_score, (int, float)):
                score = float(risk_score)
                if score >= 85:
                    lvl = "critical"
                elif score >= 65:
                    lvl = "high"
                elif score >= 35:
                    lvl = "medium"
                else:
                    lvl = "low"
        except Exception:
            pass
        risk_counts[lvl if lvl in risk_counts else "unknown"] += 1
    lines = [f"AI risk profile for: {file_path}\n"]
    lines.append(f"Total AI insertions: {total}")
    lines.append("\nRisk breakdown:")
    for lvl, count in risk_counts.items():
        if count > 0:
            bar = "█" * count
            lines.append(f"  {lvl.upper():8} {count:3}  {bar}")
    lines.append("\nModels used:")
    for mdl, count in sorted(models.items(), key=lambda x: -x[1]):
        lines.append(f"  {mdl}: {count}")
    lines.append("\nTop records by UUID:")
    for r in results[:5]:
        uid = (r.get("uuid") or "?")[:8]
        ts = (r.get("timestampIso") or "")[:19]
        lines.append(f"  {uid}…  {ts}")
    return "\n".join(lines)
@mcp.tool()
async def usage_report(date_from: str = "", date_to: str = "") -> str:
    """Generate an AI usage report for the workspace — the CEO summary."""
    try:
        params: dict[str, str] = {}
        if date_from:
            params["dateFrom"] = date_from
        if date_to:
            params["dateTo"] = date_to
        query_string = urllib.parse.urlencode(params)
        path = f"/report/usage?{query_string}" if query_string else "/report/usage"
        data = await _req("GET", path)
        if isinstance(data, str):
            return data
        s = data.get("summary", {})
        lines = ["=== LineageLens AI Usage Report ===\n"]
        period_from = (data.get("period") or {}).get("from") or "all time"
        period_to = (data.get("period") or {}).get("to") or "now"
        lines.append(f"Period:          {period_from} → {period_to}")
        lines.append(f"Workspace:       {data.get('workspace', '—')}")
        lines.append(f"Generated:       {(data.get('generatedAt') or '')[:19]}\n")
        lines.append("── Summary ────────────────────────────")
        lines.append(f"Total AI Insertions: {s.get('totalInsertions', '—')}")
        lines.append(f"Total AI Lines:      {s.get('totalAiLines', '—')}")
        lines.append(f"Unique Files:        {s.get('uniqueFiles', '—')}")
        lines.append(f"Unique Models:       {s.get('uniqueModels', '—')}")
        lines.append(f"Agent Sessions:      {s.get('agentSessions', '—')}")
        lines.append(f"Team Members:        {s.get('teamMembers', '—')}")
        lines.append(f"Prompt Capture:      {_pct(s.get('promptCaptureRate'))}")
        lines.append(f"Avg Risk Score:      {_pct(s.get('avgRiskScore'))}")
        rd = data.get("riskDistribution", {})
        if rd:
            lines.append("\n── Risk Distribution ──────────────────")
            lines.extend(_format_risk_distribution(rd))
        model_usage = data.get("modelUsage", [])
        if model_usage:
            lines.append("\n── Model Usage ────────────────────────")
            lines.extend(_format_model_usage(model_usage))
        risky_files = data.get("topRiskyFiles", [])
        if risky_files:
            lines.append("\n── Top Risky Files ────────────────────")
            lines.extend(_format_risky_files(risky_files))
        devs = data.get("developerBreakdown", [])
        if devs:
            lines.append("\n── Developer Breakdown ────────────────")
            lines.extend(_format_developer_breakdown(devs))
        compliance = data.get("complianceStatus", [])
        if compliance:
            lines.append("\n── Compliance Controls ────────────────")
            lines.extend(_format_report_compliance(compliance))
        warnings = data.get("warnings", [])
        if warnings:
            lines.append("\nWarnings: " + "; ".join(warnings))
        return "\n".join(lines)
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def list_workspaces() -> str:
    """List all workspaces accessible to the current user."""
    try:
        data = await _req("GET", "/workspaces/me")
        if isinstance(data, str):
            return data
        workspaces = data if isinstance(data, list) else data.get("workspaces", [data])
        if not workspaces:
            return "No workspaces found for the current user."
        lines = [f"Workspaces ({len(workspaces)}):\n"]
        for i, ws in enumerate(workspaces, 1):
            ws_id = ws.get("workspaceId") or ws.get("id") or "?"
            name = ws.get("name") or ws.get("username") or "?"
            role = ws.get("role") or ""
            members = ws.get("memberCount") or ws.get("members") or "?"
            created = (ws.get("accountCreatedAt") or ws.get("createdAt") or "")[:10] or "?"
            lines.append(f"[{i}] {name}{(' (' + role + ')') if role else ''}")
            lines.append(f"    ID:       {ws_id}")
            lines.append(f"    Members:  {members}")
            lines.append(f"    Created:  {created}")
            lines.append("")
        return "\n".join(lines)
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def list_incidents(limit: int = 10) -> str:
    """List recent production incidents tracked in LineageLens."""
    try:
        data = await _req("GET", f"/incidents?limit={min(max(1, limit), 100)}")
        if isinstance(data, str):
            return data
        items = data.get("items", [])
        if not items:
            return "No production incidents found."
        lines = [f"Production incidents ({len(items)}):\n"]
        for i, inc in enumerate(items, 1):
            lines.extend(_format_incident(i, inc))
        return "\n".join(lines)
    except Exception as exc:
        return _format_tool_error(exc)
@mcp.tool()
async def get_incident_provenance(incident_uuid: str = "", window_days: int = 90,) -> str:
    """Show AI-generated code involved in a production incident."""
    try:
        uuid_to_use = (incident_uuid or "").strip()
        if not uuid_to_use:
            list_data = await _req("GET", "/incidents?limit=1")
            if isinstance(list_data, str):
                return list_data
            items = list_data.get("items", [])
            if not items:
                return "No production incidents found. Create one via POST /incidents or the webhook."
            uuid_to_use = items[0].get("uuid", "")
        normalized = _validate_uuid(uuid_to_use)
        if normalized is None:
            return (f"Error: invalid UUID format. Expected 8-4-4-4-12 hex, got {uuid_to_use!r}.\n" "Tip: leave incident_uuid empty to use the most recent incident automatically.")
        try:
            data = await _req("GET", f"/incidents/{normalized}/provenance?windowDays={window_days}",)
        except RuntimeError as exc:
            msg = str(exc)
            if "404" in msg:
                return f"Incident {normalized!r} not found — it may have been deleted or belong to a different workspace."
            raise
        if isinstance(data, str):
            return data
        inc = data.get("incident", {})
        items = data.get("items", [])
        total = data.get("total", len(items))
        resolved = inc.get("resolvedAt")
        status_str = f"resolved {resolved[:19]}" if resolved else "open"
        lines = [f"Incident: {inc.get('title', '?')}", f"Started:  {(inc.get('startedAt') or '')[:19]}", f"Status:   {status_str}", f"Files:    {len(inc.get('affectedFiles') or [])} affected", f"Window:   {window_days} days before incident start", f"AI provenance records: {total}\n",]
        if not items:
            lines.append("No AI provenance records found for the affected files in this window.\n" "This means either no AI code was written to those files recently,\n" "or the provenance data predates the capture window.")
            return "\n".join(lines)
        for i, r in enumerate(items, 1):
            lines.extend(_format_incident_provenance_item(i, r))
        return "\n".join(lines)
    except Exception as exc:
        return _format_tool_error(exc)
def _format_search_result(index: int, r: dict) -> list[str]:
    """Format a single search result record into display lines."""
    lines = []
    lines.append(f"[{index}] UUID:      {r.get('uuid', '?')}")
    lines.append(f"    File:      {r.get('filePath') or '—'}")
    lines.append(f"    Model:     {r.get('model') or '—'}")
    lines.append(f"    Timestamp: {(r.get('timestampIso') or '')[:19] or '—'}")
    score = r.get("score")
    if score is not None:
        lines.append(f"    Score:     {score:.3f}")
    snippet = (r.get("snippet") or "").strip()
    if snippet:
        indented = snippet[:300].replace("\n", "\n      ")
        lines.append(f"    Snippet:\n      {indented}")
    lines.append("")
    return lines
def _format_incident(index: int, inc: dict) -> list[str]:
    """Format a single incident into compact display lines."""
    lines = []
    title = inc.get("title") or "?"
    ext_ref = inc.get("externalRef") or ""
    ref_suffix = f" ({ext_ref})" if ext_ref else ""
    lines.append(f"[{index}] {title}{ref_suffix}")
    started = (inc.get("startedAt") or "")[:19] or "—"
    lines.append(f"    Started:  {started}")
    resolved = inc.get("resolvedAt")
    status = f"resolved {resolved[:19]}" if resolved else "open"
    lines.append(f"    Status:   {status}")
    files = inc.get("affectedFiles") or []
    lines.append(f"    Files:    {len(files)} affected")
    uid = (inc.get("uuid") or "?")[:8]
    lines.append(f"    UUID:     {uid}…")
    lines.append("")
    return lines
def _format_incident_provenance_item(index: int, r: dict) -> list[str]:
    """Format a single incident provenance record into display lines."""
    lines = []
    fp = r.get("filePath") or "?"
    ts = (r.get("timestampIso") or "")[:16] or "—"
    model = r.get("modelName") or "—"
    risk = r.get("riskScore")
    risk_str = str(risk) if risk is not None else "—"
    lines.append(f"[{index}] {fp}")
    lines.append(f"    Inserted: {ts}  model={model}  risk={risk_str}")
    tags = r.get("tags") or []
    if tags:
        lines.append(f"    Tags:     {', '.join(tags)}")
    preview = (r.get("insertedCodePreview") or "").strip()
    if preview:
        flat = preview[:120].replace("\n", " ")
        lines.append(f"    Preview:  {flat}")
    lines.append("")
    return lines
def _format_compliance_controls(controls: list) -> list[str]:
    """Format compliance control entries for the governance dashboard."""
    lines = []
    for c in controls:
        status_label = (c.get("status") or "?").upper().ljust(7)
        name = c.get("name") or "?"
        metric = c.get("metric") or ""
        summary = c.get("summary") or ""
        lines.append(f"  [{status_label}] {name}")
        if metric:
            lines.append(f"           metric:  {metric}")
        if summary:
            lines.append(f"           detail:  {summary}")
    return lines
def _format_high_risk_records(records: list) -> list[str]:
    """Format high-risk record entries for the governance dashboard."""
    lines = []
    for r in records:
        ra = r.get("riskAssessment") or {}
        lvl = (ra.get("level") or "?").upper().ljust(8)
        fp = r.get("filePath") or "?"
        uid = (r.get("uuid") or "?")[:8]
        lines.append(f"  [{lvl}] {fp}  ({uid}…)")
    return lines
def _format_risk_distribution(rd: dict) -> list[str]:
    """Format risk distribution breakdown for the usage report."""
    lines = []
    for lvl in ("critical", "high", "medium", "low"):
        count = rd.get(lvl, 0)
        if count:
            lines.append(f"  {lvl.upper():8} {count}")
    return lines
def _format_model_usage(model_usage: list) -> list[str]:
    """Format model usage section for the usage report."""
    lines = []
    for m in model_usage:
        lines.append(f"  {m.get('model', '—'):40}  {m.get('insertions', 0)} insertions" f"  {m.get('linesAdded', 0)} lines  risk={_pct(m.get('avgRisk'))}")
    return lines
def _format_risky_files(risky_files: list) -> list[str]:
    """Format top risky files section for the usage report."""
    lines = []
    for f in risky_files:
        lvl = (f.get("riskLevel") or "?").upper()
        lines.append(f"  [{lvl:8}] {f.get('filePath', '—')}  ({f.get('insertions', 0)} insertions)")
    return lines
def _format_developer_breakdown(devs: list) -> list[str]:
    """Format developer breakdown section for the usage report."""
    lines = []
    for d in devs:
        share = f"{d.get('aiShare', 0) * 100:.1f}%"
        lines.append(f"  {d.get('username', '—'):20}  {d.get('insertions', 0)} insertions" f"  {d.get('linesAdded', 0)} lines  AI share: {share}")
    return lines
def _format_report_compliance(compliance: list) -> list[str]:
    """Format compliance controls section for the usage report."""
    lines = []
    for c in compliance:
        status = (c.get("status") or "?").upper().ljust(7)
        lines.append(f"  [{status}] {c.get('control', '—')}  {c.get('metric', '')}")
    return lines
def _pct(v: Any) -> str:
    if v is None:
        return "—"
    try:
        n = float(v)
        return f"{(n * 100 if n <= 1 else n):.1f}%"
    except (TypeError, ValueError):
        return str(v)
if __name__ == "__main__":
    mcp.run()
