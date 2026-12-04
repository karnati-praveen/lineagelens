"""Anthropic tool_use / tool_result adapter for the LineageLens proxy."""
import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime

from adapters.common import (
    _background_tasks,
    _ensure_dict,
    _hash_session_key,
    _iter_sse_json_events,
    _looks_like_rejection,
    _resolve_pending_edits_by_id,
    _store_pending_edits_batch,
)
from adapters.contract import AdapterCapability

logger = logging.getLogger("lineagelens-proxy")

# PART 5 #54 — static capability/fidelity declaration for the provider-
# collapse adapter contract. MultiEdit gives multi-file/multi-hunk support;
# SSE assembly (_extract_anthropic_tool_uses_from_sse) gives streaming;
# tool_result blocks give resolution. Native tool_use blocks are structured
# (not text-heuristic), hence "full" fidelity.
CAPABILITY = AdapterCapability(
    provider="anthropic",
    supports_multi_edit=True,
    supports_streaming=True,
    supports_tool_results=True,
    fidelity="full",
)

# Claude Code's file-mutating tools (captured as code provenance).
# Includes both the display names Claude Code shows in its UI AND the real
# internal API tool names that appear in raw tool_use blocks on the wire.
# str_replace_based_edit_tool covers Edit (command=str_replace) and Write
# (command=create). notebook_edit_tool covers NotebookEdit.
_FILE_MUTATING_TOOLS = {
    "Edit", "Write", "MultiEdit", "NotebookEdit",   # display names (kept for mock/compat)
    "str_replace_based_edit_tool",                   # real Claude Code wire name for Edit/Write
    "notebook_edit_tool",                            # real Claude Code wire name for NotebookEdit
}

# Read-only tools that produce no side-effects — skip from action ledger.
_READ_ONLY_TOOLS = {
    "Read", "Glob", "Grep", "LS", "Find", "Search",
    "ReadFile", "ListDir", "ListFiles",
}

# Shell/bash execution tools.
_SHELL_TOOLS = {"Bash", "Shell", "bash", "shell", "Execute", "RunCommand", "execute_command"}

# File-deletion and move tools.
_FILE_DELETE_TOOLS = {"Remove", "Delete", "DeleteFile", "Trash", "Unlink"}

# Outbound network tools.
_NETWORK_TOOLS = {"WebFetch", "Fetch", "curl", "wget", "HttpRequest", "http_request"}

# Package/dependency install command fragments (matched against Bash commands).
_INSTALL_FRAGMENTS = (
    "npm install", "npm i ", "yarn add", "pnpm add",
    "pip install", "pip3 install", "uv add", "poetry add",
    "cargo install", "gem install", "go get",
    "apt install", "apt-get install", "brew install", "apk add",
)

# Max bytes for a single argument string value sent to the backend.
_ARG_VALUE_MAX = 1024


def _compute_prompt_context_id(prompt_context: dict) -> str:
    """Stable 32-char identifier for the originating prompt context.

    Hashes model name + system prompt prefix so it can link action rows back
    to the ProvenanceRecord chain without embedding raw prompt content.
    """
    canonical = json.dumps({
        "model": (prompt_context.get("model") or "")[:128],
        "system": (prompt_context.get("system") or "")[:512],
    }, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def _bound_arg(value: object) -> object:
    """Truncate long strings inside an argument value."""
    if isinstance(value, str):
        return value[:_ARG_VALUE_MAX]
    if isinstance(value, list):
        return [_bound_arg(v) for v in value]
    if isinstance(value, dict):
        return {k: _bound_arg(v) for k, v in value.items()}
    return value


def _sanitise_args(inp: dict) -> dict:
    """Redact secrets and size-bound all argument values."""
    from ingest import _redact_value  # local import avoids circular at module load

    bounded = {k: _bound_arg(v) for k, v in inp.items()}
    return _redact_value(bounded)


def _classify_agent_action_type(tool_name: str, inp: dict) -> str | None:
    """Return the action_type for this tool_use or None to skip it.

    None is returned for read-only tools (Read, Glob, Grep, …) which have no
    side-effects and would only add noise to the action ledger.
    """
    if tool_name in _READ_ONLY_TOOLS:
        return None

    # File-mutating tools are already ingested as code provenance; we still
    # record them in the action ledger so the session timeline is complete.
    if tool_name in _FILE_MUTATING_TOOLS:
        return "file_write"

    if tool_name in _FILE_DELETE_TOOLS:
        return "file_delete"

    if tool_name in _NETWORK_TOOLS:
        return "network"

    if tool_name in _SHELL_TOOLS:
        cmd = inp.get("command", "") or inp.get("cmd", "") or ""
        if isinstance(cmd, str):
            cmd_lower = cmd.lower()
            if any(frag in cmd_lower for frag in _INSTALL_FRAGMENTS):
                return "dependency_install"
        return "shell"

    # Everything else that is not a known read-only tool.
    return "other"


def _extract_anthropic_agent_actions(
    tool_uses: list[dict],
    prompt_context: dict,
    session_key: str,
) -> list[dict]:
    """Convert raw tool_use blocks into agent-action ingest dicts.

    Returns a list ready to POST to /agent-actions.  Read-only tools are
    silently dropped.  All argument values are size-bounded and run through
    secret redaction before being included.
    """
    now_iso = datetime.now(tz=UTC).isoformat()
    result: list[dict] = []

    for tool_use in tool_uses:
        tool_name = tool_use.get("name", "")
        if not tool_name:
            continue

        inp = tool_use.get("input") or {}
        if not isinstance(inp, dict):
            inp = {}

        action_type = _classify_agent_action_type(tool_name, inp)
        if action_type is None:
            continue

        try:
            safe_args = _sanitise_args(inp)
        except Exception:
            safe_args = {}

        result.append({
            "actionType": action_type,
            "toolName": tool_name,
            "argumentsJson": safe_args or None,
            "occurredAt": now_iso,
        })

    return result


def _session_key(body_dict: dict, headers: dict) -> str:
    """Stable per-session fingerprint from system prompt + auth prefix."""
    system = body_dict.get("system", "")
    if isinstance(system, list):
        system = "".join(
            (s.get("text", "") if isinstance(s, dict) else str(s)) for s in system
        )
    elif not isinstance(system, str):
        system = str(system)
    return _hash_session_key("", system, headers)


def _parse_anthropic_tool_use_to_edits(tool_use: dict) -> list[dict]:
    """Convert one Anthropic tool_use block into one or more edit records.

    Returns [] for non-file-mutating tools (Bash, Read, Glob, etc.).
    MultiEdit produces multiple records sharing the same tool_use_id.
    """
    name = tool_use.get("name", "")
    if name not in _FILE_MUTATING_TOOLS:
        return []

    tool_use_id = tool_use.get("id", "")
    inp = tool_use.get("input") or {}
    if not isinstance(inp, dict):
        return []

    if name == "Edit":
        return [{
            "tool_use_id": tool_use_id,
            "tool_name": "Edit",
            "edit_index": 0,
            "file_path": inp.get("file_path", ""),
            "old_string": inp.get("old_string", ""),
            "new_string": inp.get("new_string", ""),
        }]

    if name == "Write":
        return [{
            "tool_use_id": tool_use_id,
            "tool_name": "Write",
            "edit_index": 0,
            "file_path": inp.get("file_path", ""),
            "old_string": "",
            "new_string": inp.get("content", ""),
        }]

    if name == "MultiEdit":
        edits = inp.get("edits") or []
        if not isinstance(edits, list):
            return []
        records = []
        for idx, edit in enumerate(edits):
            if not isinstance(edit, dict):
                continue
            records.append({
                "tool_use_id": tool_use_id,
                "tool_name": "MultiEdit",
                "edit_index": idx,
                "file_path": inp.get("file_path", ""),
                "old_string": edit.get("old_string", ""),
                "new_string": edit.get("new_string", ""),
            })
        return records

    if name == "NotebookEdit":
        return [{
            "tool_use_id": tool_use_id,
            "tool_name": "NotebookEdit",
            "edit_index": 0,
            "file_path": inp.get("notebook_path", "") or inp.get("file_path", ""),
            "old_string": "",
            "new_string": inp.get("new_source", ""),
        }]

    # Real Claude Code wire names — parameter shapes differ from display names.
    # str_replace_based_edit_tool uses path/old_str/new_str and an optional
    # command field ("str_replace" = Edit, "create" = Write, "view" = skip).
    if name == "str_replace_based_edit_tool":
        command = inp.get("command", "str_replace")
        path = inp.get("path", "")
        if command == "create":
            return [{
                "tool_use_id": tool_use_id,
                "tool_name": "Write",
                "edit_index": 0,
                "file_path": path,
                "old_string": "",
                "new_string": inp.get("file_text", "") or inp.get("new_str", ""),
            }]
        if command in ("str_replace", "insert", ""):
            return [{
                "tool_use_id": tool_use_id,
                "tool_name": "Edit",
                "edit_index": 0,
                "file_path": path,
                "old_string": inp.get("old_str", ""),
                "new_string": inp.get("new_str", ""),
            }]
        # command="view" and future read-only sub-commands produce no edit record.
        return []

    if name == "notebook_edit_tool":
        return [{
            "tool_use_id": tool_use_id,
            "tool_name": "NotebookEdit",
            "edit_index": 0,
            "file_path": inp.get("notebook_path", "") or inp.get("path", ""),
            "old_string": "",
            "new_string": inp.get("new_source", ""),
        }]

    return []


def _extract_anthropic_tool_uses_from_body(body: bytes) -> list[dict]:
    """Extract all tool_use content blocks from a non-streaming Anthropic response."""
    try:
        data = json.loads(body)
    except Exception:
        return []
    content = data.get("content")
    if not isinstance(content, list):
        return []
    return [
        block for block in content
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]


def _extract_anthropic_tool_uses_from_sse(chunks: list[bytes]) -> list[dict]:
    """Assemble tool_use blocks from a stream of Anthropic SSE chunks."""
    tool_uses_by_index: dict[int, dict] = {}
    input_json_by_index: dict[int, list[str]] = {}

    for event in _iter_sse_json_events(chunks):
        etype = event.get("type", "")

        if etype == "content_block_start":
            idx = event.get("index", 0)
            block = event.get("content_block") or {}
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_uses_by_index[idx] = {
                    "type": "tool_use",
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "input": {},
                }
                input_json_by_index[idx] = []

        elif etype == "content_block_delta":
            idx = event.get("index", 0)
            if idx not in input_json_by_index:
                continue
            delta = event.get("delta") or {}
            if isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                partial = delta.get("partial_json", "")
                if partial:
                    input_json_by_index[idx].append(partial)

        elif etype == "content_block_stop":
            idx = event.get("index", 0)
            if idx in tool_uses_by_index:
                assembled = "".join(input_json_by_index.get(idx, []))
                if assembled:
                    try:
                        tool_uses_by_index[idx]["input"] = json.loads(assembled)
                    except json.JSONDecodeError:
                        logger.debug("failed to parse tool_use input JSON: %r", assembled[:200])

    return list(tool_uses_by_index.values())


def _extract_anthropic_tool_results(body: bytes | dict) -> list[dict]:
    """Extract all tool_result blocks from an Anthropic request body's messages."""
    data = _ensure_dict(body)
    if data is None:
        return []
    messages = data.get("messages")
    if not isinstance(messages, list):
        return []

    results = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    results.append(block)
    return results


def _extract_anthropic_prompt_context(body_dict: dict) -> dict:
    """Pull model + system + messages out of an Anthropic request body."""
    if not isinstance(body_dict, dict):
        return {}
    model = body_dict.get("model", "")
    if not isinstance(model, str):
        model = ""

    system = body_dict.get("system", "")
    if isinstance(system, list):
        parts = []
        for s in system:
            if isinstance(s, dict):
                parts.append(s.get("text", "") or "")
            elif isinstance(s, str):
                parts.append(s)
        system = "\n".join(p for p in parts if p)
    elif not isinstance(system, str):
        system = ""

    messages = body_dict.get("messages")
    safe_messages: list[dict] = []
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict):
                safe_messages.append(msg)

    return {
        "model": model,
        "system": system,
        "messages": safe_messages,
    }


def _classify_tool_result(result: dict) -> tuple[str, str]:
    """Map a tool_result to (status, error_message)."""
    is_error = bool(result.get("is_error", False))
    content = result.get("content", "")
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        content_str = "\n".join(parts)
    else:
        content_str = str(content) if content else ""

    if not is_error:
        return ("applied", "")

    lower = content_str.lower()
    if _looks_like_rejection(lower):
        return ("rejected", content_str[:500])
    return ("errored", content_str[:500])


async def _store_pending_edits(
    session_key: str,
    tool_uses: list[dict],
    prompt_context: dict | None = None,
    routing_info: dict | None = None,
) -> None:
    """Convert tool_uses to edit records and stash them as pending.

    Also fires a background task to record non-code agent actions (shell
    commands, network calls, dependency installs, file deletions, …) in the
    action ledger via POST /agent-actions.  Fail-open: action ledger errors
    never disrupt the code-edit capture or proxy forwarding paths.
    """
    ctx = prompt_context or {}
    await _store_pending_edits_batch(
        session_key,
        tool_uses,
        _parse_anthropic_tool_use_to_edits,
        lambda tu, _edits: tu.get("id", ""),
        prompt_context=ctx,
        routing_info=routing_info,
    )

    # Fire-and-forget: capture agent actions for ALL tool_uses (not just edits).
    try:
        actions = _extract_anthropic_agent_actions(tool_uses, ctx, session_key)
        if actions:
            prompt_context_id = _compute_prompt_context_id(ctx)
            from ingest import _ingest_agent_actions  # local import — avoids circular at module level
            _task = asyncio.create_task(
                _ingest_agent_actions(actions, session_key, prompt_context_id)
            )
            _background_tasks.add(_task)
            _task.add_done_callback(_background_tasks.discard)
    except Exception:
        logger.debug("agent action extraction failed (non-fatal)", exc_info=True)


async def _resolve_pending_edits(
    session_key: str,
    tool_results: list[dict],
    provider: str,
) -> None:
    """Match tool_results to pending edits; flush resolved edits to backend."""
    await _resolve_pending_edits_by_id(
        session_key, tool_results, "tool_use_id", _classify_tool_result, provider
    )
