from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import uuid as uuid_pkg
from typing import Any
from app.core.model_names import normalize_model_name as _normalize_model_name_canonical
from app.services.confidence_service import ConfidenceInputs, compute_confidence

PROVENANCE_EVENT_SCHEMA_VERSION = "lineagelens.provenance-event.v1"

@dataclass(slots=True)
class NormalizedIngestPayload:
    record_uuid: uuid_pkg.UUID
    request_uuid: uuid_pkg.UUID | None
    timestamp_iso: datetime
    workspace_id: str
    file_path: str
    file_uri: str | None
    language_id: str | None
    cursor_line: int | None
    cursor_column: int | None
    inserted_text: str
    net_added_lines: int
    prompt_messages: object | None
    model_name: str | None
    model_parameters: dict[str, Any] | None
    raw_model_response: str | None
    raw_model_response_base64: str | None
    surrounding_context: dict[str, Any] | None
    context_snapshot: dict[str, Any] | None
    embeddings: dict[str, Any] | None
    ast_snapshot: dict[str, Any] | None
    normalized_event: dict[str, Any]
    provenance_payload: dict[str, Any]
    raw_payload: dict[str, Any]
    warnings: list[str]
    capture_status: str
    prompt_status: str
    agent_context: dict[str, Any] | None
    routing_decision: dict[str, Any] | None = None
    confidence_breakdown: list[dict[str, Any]] | None = None

def extract_workspace_id(payload: object) -> str | None:
    if not isinstance(payload, dict): return None
    for path in (("workspaceId",), ("workspace_id",), ("workspace",), ("source", "workspace"), ("source", "workspaceId"), ("file", "workspace"), ("file", "workspaceId"), ("metadata", "workspaceId")):
        value = _get_path(payload, list(path))
        if isinstance(value, str) and value.strip(): return value.strip()
    return None

def _patch_normalized_event_defaults(ev: dict[str, Any], schema_version: str, event_id: str, capture_status: str, prompt_status: str, file_path: str, file_uri: str | None, language_id: str | None, workspace_id: str, inserted_text: str, net_added_lines: int, context_snapshot: dict[str, Any] | None) -> None:
    ev.setdefault("schemaVersion", schema_version); ev.setdefault("eventId", event_id)
    for sec, defs in [("capture", {"level": capture_status, "promptStatus": prompt_status}), ("file", {"path": file_path, "uri": file_uri, "languageId": language_id or "unknown", "workspace": workspace_id}), ("diff", {"insertedText": inserted_text, "netAddedLines": net_added_lines}), ("context", {"snapshot": context_snapshot}), ("confidence", {"correlation": 0.0})]:
        ev.setdefault(sec, {})
        if isinstance(ev[sec], dict):
            for k, v in defs.items(): ev[sec].setdefault(k, v)

def _resolve_capture_status(capture: dict[str, Any], payload: dict[str, Any], metadata: dict[str, Any], inserted_text: str, prompt_messages: object | None, raw_model_response: str | None) -> str:
    status = _normalize_capture_status(_first_string(capture, ["level"]) or _first_string(payload, ["captureStatus"]) or _first_string(metadata, ["captureStatus"]) or _first_string(_extract_mapping(payload, ["normalizedEvent", "capture"]) or {}, ["level"]) or _first_string(_extract_mapping(payload, ["correlation"]) or {}, ["captureStatus"]))
    if status == "unavailable" and inserted_text.strip() and not _prompt_was_captured(prompt_messages, raw_model_response): return "file_diff"
    return status

def normalize_ingest_payload(payload: object, *, workspace_id: str) -> NormalizedIngestPayload:
    if not isinstance(payload, dict): raise ValueError("Ingest payload must be a JSON object.")
    if "records" in payload and isinstance(payload["records"], list) and payload["records"] and isinstance(payload["records"][0], dict):
        payload = {**{k: v for k, v in payload.items() if k != "records"}, **payload["records"][0]}
    raw_payload = deepcopy(payload)
    record_uuid = _parse_uuid(_first_string_from_keys(payload, ["id", "eventId", "uuid"])) or uuid_pkg.uuid4()
    request_uuid = _parse_uuid(_first_string(payload, ["requestUuid"]) or None)
    timestamp_iso = _parse_timestamp(payload) or datetime.now(tz=UTC)
    file_path = _extract_file_path(payload)
    file_uri = _first_string(payload, ["fileUri"]) or _first_string(payload, ["file", "uri"])
    language_id = _first_string(payload, ["file", "languageId"]) or _first_string(payload, ["languageId"])
    cursor = _extract_mapping(payload, ["cursor"]) or _extract_mapping(payload, ["insertion", "cursorPosition"]) or {}
    cursor_line, cursor_column = _to_int(cursor.get("line")), _to_int(cursor.get("column"))
    inserted_text = _extract_inserted_text(payload)
    net_added_lines = _extract_net_added_lines(payload, inserted_text)
    prompt_messages, model_name, model_parameters, raw_model_response, raw_model_response_base64 = _extract_prompt_payload(payload)
    surrounding_context = _extract_surrounding_context(payload)
    context_snapshot = _extract_mapping(payload, ["contextSnapshot"]) or _extract_mapping(payload, ["context", "snapshot"])
    embeddings, ast_snapshot = _extract_mapping(payload, ["embeddings"]), _extract_mapping(payload, ["astSnapshot"])
    git_branch = _first_string(payload, ["repository", "gitBranch"]) or _first_string(payload, ["activeGitBranch"])
    source, capture, diff, prompt, extensions, metadata = (_extract_mapping(payload, [k]) or {} for k in ("source", "capture", "diff", "prompt", "extensions", "metadata"))
    inserted_chunks = _extract_chunks(payload, inserted_text)
    prompt_status = _normalize_prompt_status(_first_string(capture, ["promptStatus"]) or _first_string(payload, ["promptStatus"])) or ("captured" if _prompt_was_captured(prompt_messages, raw_model_response) else "not-captured")
    capture_status = _resolve_capture_status(capture, payload, metadata, inserted_text, prompt_messages, raw_model_response)
    agent_context = _extract_mapping(metadata, ["agentContext"]) or _build_agent_context(record_uuid=record_uuid, timestamp_iso=timestamp_iso, workspace_id=workspace_id, source=source, model_name=model_name, request_uuid=request_uuid, prompt_status=prompt_status)

    existing_ev = _extract_mapping(payload, ["normalizedEvent"])
    normalized_event = deepcopy(existing_ev) if isinstance(existing_ev, dict) else _build_normalized_event(locals())
    if isinstance(normalized_event, dict):
        _patch_normalized_event_defaults(normalized_event, raw_payload.get("schemaVersion") or PROVENANCE_EVENT_SCHEMA_VERSION, str(record_uuid), capture_status, prompt_status, file_path, file_uri, language_id, workspace_id, inserted_text, net_added_lines, context_snapshot)

    prompt_ts = None
    for ts_path in (["timestamps", "requestAtIso"], ["requestTimestampIso"], ["correlation", "proxyRequestTimestampIso"]):
        ts_str = _first_string(payload, ts_path)
        if ts_str:
            try: prompt_ts = _normalize_datetime(datetime.fromisoformat(ts_str.replace("Z", "+00:00"))); break
            except ValueError: pass
    conf_res = compute_confidence(ConfidenceInputs(capture_status=capture_status, request_uuid_present=request_uuid is not None, request_uuid_matches_capture=bool(payload.get("requestUuidMatchesCapture") or capture.get("requestUuidMatchesCapture")), prompt_timestamp=prompt_ts, insertion_timestamp=timestamp_iso, raw_model_response=raw_model_response, inserted_text=inserted_text, tool_name=_first_string(source, ["toolName"]), user_agent=_first_string(source, ["userAgent"]), provider=_first_string(source, ["provider"])))
    evidence_dicts = [e.to_dict() for e in conf_res.evidence]
    if isinstance(agent_context, dict):
        agent_context["confidence"] = conf_res.value; agent_context["confidenceEvidence"] = agent_context["evidence"] = evidence_dicts
    if isinstance(normalized_event, dict):
        normalized_event["confidence"] = conf_res.to_dict()
        if isinstance(normalized_event.get("correlation"), dict): normalized_event["correlation"]["confidence"] = conf_res.value

    provenance_payload = _build_legacy_provenance_payload(locals())
    warnings: list[str] = []
    if not _first_string_from_keys(raw_payload, ["id", "eventId", "uuid"]):
        warnings.append("Payload missing a client-provided UUID; a random UUID was assigned. HTTP retries for this event will create duplicate provenance records.")
    if capture_status == "file_diff":
        warnings.append("Captured file-diff-only provenance without prompt or response evidence.")
    return NormalizedIngestPayload(record_uuid=record_uuid, request_uuid=request_uuid, timestamp_iso=timestamp_iso, workspace_id=workspace_id, file_path=file_path, file_uri=file_uri, language_id=language_id, cursor_line=cursor_line, cursor_column=cursor_column, inserted_text=inserted_text, net_added_lines=net_added_lines, prompt_messages=prompt_messages, model_name=model_name, model_parameters=model_parameters, raw_model_response=raw_model_response, raw_model_response_base64=raw_model_response_base64, surrounding_context=surrounding_context, context_snapshot=context_snapshot, embeddings=embeddings, ast_snapshot=ast_snapshot, normalized_event=normalized_event, provenance_payload=provenance_payload, raw_payload=raw_payload, warnings=warnings, capture_status=capture_status, prompt_status=prompt_status, agent_context=agent_context, routing_decision=None, confidence_breakdown=evidence_dicts)

def _build_normalized_event(ctx: dict[str, Any]) -> dict[str, Any]:
    src, cap, raw = ctx["source"], ctx["capture"], ctx["raw_payload"]
    req_id = str(ctx["request_uuid"]) if ctx["request_uuid"] else None
    ts_iso = ctx["timestamp_iso"].isoformat()
    return {
        "schemaVersion": raw.get("schemaVersion") or PROVENANCE_EVENT_SCHEMA_VERSION,
        "eventId": str(ctx["record_uuid"]),
        "timestamps": {"observedAtIso": ts_iso, "insertedAtIso": ts_iso, "requestAtIso": None, "responseAtIso": None},
        "source": {"ide": src.get("ide") if isinstance(src.get("ide"), str) else None, "shim": _first_string(src, ["shim"]) or "lightweight", "toolName": _first_string(src, ["toolName"]), "provider": _first_string(src, ["provider"]), "adapterName": _first_string(src, ["adapterName"])},
        "capture": {"level": (_first_string(cap, ["level"]) or "file_diff").strip().lower() or "file_diff", "promptStatus": ctx["prompt_status"], "capabilities": _build_capabilities(ctx["prompt_messages"], ctx["raw_model_response"], src, ctx["request_uuid"]), "evidence": src.get("evidence") if isinstance(src.get("evidence"), list) else []},
        "session": {"sessionId": _first_string(src, ["sessionId"]), "conversationId": _first_string(src, ["conversationId"]), "runId": _first_string(src, ["runId"]), "requestId": req_id, "signature": _session_signature(ctx["agent_context"], ctx["workspace_id"])},
        "model": {"name": ctx["model_name"], "parameters": ctx["model_parameters"]},
        "prompt": {"body": ctx["prompt_messages"], "system": _first_string(src, ["systemPrompt"]) or _first_string(cap, ["systemPrompt"])},
        "response": {"body": ctx["raw_model_response"], "bodyBase64": ctx["raw_model_response_base64"]},
        "file": {"path": ctx["file_path"], "uri": ctx["file_uri"], "languageId": ctx["language_id"] or "unknown", "workspace": ctx["workspace_id"], "gitBranch": _first_string(raw, ["repository", "gitBranch"])},
        "diff": {"insertedText": ctx["inserted_text"], "chunks": _extract_chunks(raw, ctx["inserted_text"]), "netAddedLines": ctx["net_added_lines"]},
        "context": {"snapshot": ctx["context_snapshot"], "before": (ctx["surrounding_context"] or {}).get("before") if isinstance(ctx["surrounding_context"], dict) else None, "after": (ctx["surrounding_context"] or {}).get("after") if isinstance(ctx["surrounding_context"], dict) else None},
        "correlation": {"confidence": _to_float(_first_string(cap, ["confidence"])) or 0.0, "timingDifferenceMs": None, "windowMs": 0, "contentSimilarityScore": None, "fileContextMatched": False, "captureStatus": ctx["capture_status"], "requestUuid": req_id},
        "confidence": {"agent": _to_float(_first_string(src, ["confidence"])) if src else None, "correlation": _to_float(_first_string(cap, ["confidence"])) or 0.0},
        "extensions": {"operationType": _first_string(src, ["operationType"]) or "edit", "sessionKind": _first_string(src, ["sessionKind"]) or _guess_session_kind(src, ctx["model_name"]), "host": _first_string(src, ["host"]), "captureStatus": ctx["capture_status"], "promptStatus": ctx["prompt_status"], "rawPayload": raw},
    }

def _build_legacy_provenance_payload(ctx: dict[str, Any]) -> dict[str, Any]:
    raw, rec = ctx["raw_payload"], deepcopy(ctx["raw_payload"])
    src, cap, diff, pr = ctx["source"], ctx["capture"], ctx["diff"], ctx["prompt"]
    ts_iso = ctx["timestamp_iso"].isoformat()
    rec.setdefault("schemaVersion", PROVENANCE_EVENT_SCHEMA_VERSION)
    rec["id"] = rec["uuid"] = str(ctx["record_uuid"])
    rec.setdefault("eventId", str(ctx["record_uuid"]))
    rec["timestampIso"] = rec["insertionTimestampIso"] = ts_iso
    rec["workspaceId"] = ctx["workspace_id"]
    rec["promptStatus"] = ctx["prompt_status"]
    rec["prompt"] = {
        "fullMessages": ctx["prompt_messages"] if ctx["prompt_messages"] is not None else pr.get("fullMessages"),
        "modelName": ctx["model_name"] if ctx["model_name"] is not None else _first_string(pr, ["modelName"]),
        "parameters": ctx["model_parameters"] if ctx["model_parameters"] is not None else _extract_mapping(pr, ["parameters"]),
        "rawModelResponse": ctx["raw_model_response"] if ctx["raw_model_response"] is not None else _first_string(pr, ["rawModelResponse"]),
        "rawModelResponseBase64": ctx["raw_model_response_base64"] if ctx["raw_model_response_base64"] is not None else _first_string(pr, ["rawModelResponseBase64"]),
    }
    rec["insertion"] = {
        "extractedInsertedCodeBlock": ctx["inserted_text"],
        "insertedChunks": ctx["inserted_chunks"] or ([c for c in diff.get("chunks", []) if isinstance(c, dict)] if isinstance(diff.get("chunks"), list) else []),
        "netAddedLines": ctx["net_added_lines"],
        "cursorPosition": {"line": ctx["cursor_line"], "column": ctx["cursor_column"]},
        "surroundingContext": ctx["surrounding_context"] or {"before": _first_string(diff, ["before"]), "after": _first_string(diff, ["after"]), "tokenWindow": 200},
    }
    rec["file"] = {"path": ctx["file_path"], "uri": ctx["file_uri"], "languageId": ctx["language_id"] or "unknown"}
    rec["repository"] = {"gitBranch": ctx["git_branch"]}
    rec["contextSnapshot"] = ctx["context_snapshot"]
    rec["normalizedEvent"] = ctx["normalized_event"]
    rec["rawData"] = {"detectionPayload": deepcopy(raw), "proxyRequest": _get_path(raw, ["rawData", "proxyRequest"]), "proxyResponse": _get_path(raw, ["rawData", "proxyResponse"]), "extensions": ctx["extensions"]}
    rec["embeddings"] = ctx["embeddings"] or {}
    rec["astSnapshot"] = ctx["ast_snapshot"] or {}
    rec["correlation"] = {
        "promptStatus": _normalize_prompt_status(_first_string(cap, ["promptStatus"])) or "not-captured",
        "captureStatus": ctx["capture_status"], "requestUuid": str(ctx["request_uuid"]) if ctx["request_uuid"] else None,
        "timingDifferenceMs": None, "correlationWindowMs": 0, "similarityThreshold": 0.0,
        "correlationConfidence": _to_float(_first_string(cap, ["confidence"])) or 0.0,
        "fileContextMatched": False, "matchedFileContextTokens": [], "contentSimilarityApplied": False, "ambiguityResolvedByContent": False,
        "contentSimilarityScore": None, "proxyResponseTimestampIso": None, "proxyRequestTimestampIso": None,
        "fullPromptMessages": ctx["prompt_messages"], "modelName": ctx["model_name"], "parameters": ctx["model_parameters"],
        "targetHost": _first_string(src, ["host"]), "requestHeaders": None, "systemPrompt": _first_string(src, ["systemPrompt"]),
        "rawModelResponse": ctx["raw_model_response"], "rawModelResponseBase64": ctx["raw_model_response_base64"], "captureEvidence": None,
    }
    meta = deepcopy(_extract_mapping(raw, ["metadata"]) or {})
    meta.setdefault("featureVersion", "backend-ingest-normalizer-v1"); meta.setdefault("captureStatus", ctx["capture_status"]); meta.setdefault("promptStatus", ctx["prompt_status"])
    if ctx["agent_context"] is not None: meta.setdefault("agentContext", ctx["agent_context"])
    rec["metadata"] = meta
    return rec

def _build_agent_context(*, record_uuid: uuid_pkg.UUID, timestamp_iso: datetime, workspace_id: str, source: dict[str, Any], model_name: str | None, request_uuid: uuid_pkg.UUID | None, prompt_status: str) -> dict[str, Any] | None:
    tool_name, provider = _first_string(source, ["toolName"]), _first_string(source, ["provider"])
    if not tool_name and not provider and not model_name and prompt_status != "captured": return None
    session_id = _first_string(source, ["sessionId"]) or str(request_uuid or record_uuid)
    conv_id, run_id, skind = _first_string(source, ["conversationId"]), _first_string(source, ["runId"]), _guess_session_kind(source, model_name)
    return {
        "toolName": tool_name, "provider": provider, "sessionId": session_id, "conversationId": conv_id, "runId": run_id,
        "workspaceHint": workspace_id, "operationType": _first_string(source, ["operationType"]) or "edit",
        "confidence": None, "confidenceEvidence": [], "evidence": [], "adapterName": _first_string(source, ["shim"]) or "lightweight",
        "matchSource": "heuristic", "sessionKind": skind, "host": _first_string(source, ["host"]), "userAgent": _first_string(source, ["userAgent"]), "modelName": model_name,
        "sessionSignature": _session_signature({"toolName": tool_name, "provider": provider, "modelName": model_name, "sessionKind": skind, "sessionId": session_id, "conversationId": conv_id, "runId": run_id}, workspace_id),
        "detectedAtIso": timestamp_iso.isoformat(),
    }

def _build_capabilities(prompt_messages: object | None, raw_model_response: str | None, source: dict[str, Any], request_uuid: uuid_pkg.UUID | None) -> list[dict[str, str]]:
    return [{"name": k, "status": "provided" if cond else "missing"} for k, cond in [("prompt-body", prompt_messages is not None), ("response-body", raw_model_response), ("request-id", request_uuid), ("tool-name", _first_string(source, ["toolName"])), ("provider", _first_string(source, ["provider"])), ("file-diff", True), ("workspace", _first_string(source, ["workspaceHint"]))]]

def _extract_file_path(payload: dict[str, Any]) -> str:
    for path in (["filePath"], ["file", "path"], ["path"], ["source", "filePath"], ["diff", "filePath"]):
        if (v := _first_strict_string(payload, path)): return v
    raise ValueError("Ingest payload is missing a file path.")

def _extract_inserted_text(payload: dict[str, Any]) -> str:
    for path in (["insertedText"], ["insertion", "extractedInsertedCodeBlock"], ["diff", "insertedText"], ["diff", "text"], ["diff", "body"]):
        if (v := _first_strict_string(payload, path)) is not None: return v
    return ""

def _extract_net_added_lines(payload: dict[str, Any], inserted_text: str) -> int:
    for path in (["netAddedLines"], ["insertion", "netAddedLines"], ["diff", "netAddedLines"]):
        if (v := _to_int(_get_path(payload, path))) is not None: return v
    chunks = _get_path(payload, ["insertion", "insertedChunks"])
    if isinstance(chunks, list) and (tot := sum(_to_int(c.get("addedLines")) or 0 for c in chunks if isinstance(c, dict))) > 0: return tot
    return max(1, inserted_text.count("\n") + 1) if inserted_text.strip() else 0

def _extract_prompt_payload(payload: dict[str, Any]) -> tuple[object | None, str | None, dict[str, Any] | None, str | None, str | None]:
    prompt, provenance, corr, src, model, resp = (_extract_mapping(payload, [k]) or {} for k in ("prompt", "provenance", "correlation", "source", "model", "response"))
    prompt_messages = next((v for path in (["prompt", "fullMessages"], ["prompt", "messages"], ["promptMessages"], ["provenance", "fullMessages"], ["correlation", "fullPromptMessages"], ["messages"]) if (v := _get_path(payload, path)) is not None), None)
    raw_model = _first_string(model, ["name"]) or _first_string(prompt, ["modelName"]) or _first_string(provenance, ["modelName"]) or _first_string(src, ["modelName"]) or _first_string(corr, ["modelName"]) or _first_string_from_keys(payload, ["modelName", "model"])
    model_name = _normalize_model_name_canonical(raw_model) if raw_model else None
    model_params = next((_extract_mapping(m, ["parameters"]) for m in (prompt, provenance, model, corr) if _extract_mapping(m, ["parameters"])), None)
    raw_resp = next((v for m, ks in ((prompt, ["rawModelResponse"]), (provenance, ["rawModelResponse"]), (resp, ["body"]), (corr, ["rawModelResponse"]), (payload, ["rawModelResponse"]), (payload, ["raw_model_response"])) if (v := _first_string(m, ks))), None)
    raw_resp_b64 = next((v for m, ks in ((prompt, ["rawModelResponseBase64"]), (provenance, ["rawModelResponseBase64"]), (resp, ["bodyBase64"]), (corr, ["rawModelResponseBase64"])) if (v := _first_string(m, ks))), None)
    return prompt_messages, model_name, model_params, raw_resp, raw_resp_b64

def _extract_surrounding_context(payload: dict[str, Any]) -> dict[str, Any] | None:
    if (sc := _extract_mapping(payload, ["surroundingContext"])) is not None: return sc
    if (ctx := _extract_mapping(payload, ["context"])) is None: return None
    b, a, tw = ctx.get("before"), ctx.get("after"), ctx.get("tokenWindow") or ctx.get("token_window")
    return None if b is None and a is None and tw is None else {"before": b, "after": a, "tokenWindow": tw or 200}

def _extract_chunks(payload: dict[str, Any], inserted_text: str) -> list[dict[str, Any]]:
    dc = (_extract_mapping(payload, ["diff"]) or {}).get("chunks")
    if isinstance(dc, list) and dc: return [c for c in dc if isinstance(c, dict)]
    ic = _get_path(payload, ["insertion", "insertedChunks"])
    if isinstance(ic, list): return [c for c in ic if isinstance(c, dict)]
    if not inserted_text: return []
    lines = inserted_text.split("\n")
    return [{"text": inserted_text, "start": {"line": 1, "column": 1}, "end": {"line": len(lines), "column": 1 + len(lines[-1])}, "addedLines": max(1, len(lines)), "removedLines": 0}]

def _session_signature(agent_context: dict[str, Any] | None, workspace_id: str) -> str:
    ac = agent_context or {}
    parts = [_first_string(ac, [k]) or d for k, d in [("toolName", "unknown-tool"), ("provider", "unknown-provider"), ("modelName", "unknown-model"), ("sessionKind", "unknown"), ("sessionId", workspace_id)]]
    return hashlib.sha1("|".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]

def _guess_session_kind(source: dict[str, Any], model_name: str | None) -> str:
    text = " ".join([_first_string(source, ["toolName"]) or "", _first_string(source, ["provider"]) or "", _first_string(source, ["shim"]) or "", model_name or ""]).lower()
    if any(t in text for t in ("cursor", "claude", "aider", "codex")): return "agentic"
    return "assistant" if (_first_string(source, ["toolName"]) or _first_string(source, ["provider"])) else "unknown"

def _normalize_prompt_status(value: str | None) -> str | None:
    if not value: return None
    n = value.strip().lower()
    return n if n in {"captured", "not-captured"} else None

def _normalize_capture_status(value: str | None) -> str:
    n = value.strip().lower() if value else ""
    return n if n in {"full", "metadata_only", "tunnel_only", "unavailable", "file_diff"} else "file_diff"

def _prompt_was_captured(prompt_messages: object | None, raw_model_response: str | None) -> bool:
    return prompt_messages is not None or bool(raw_model_response and raw_model_response.strip())

def _parse_uuid(value: str | None) -> uuid_pkg.UUID | None:
    if not value: return None
    try: return uuid_pkg.UUID(value)
    except (ValueError, TypeError): return None

def _parse_timestamp(payload: dict[str, Any]) -> datetime | None:
    for path in (["timestampIso"], ["timestamp_iso"], ["timestamps", "insertedAtIso"], ["timestamps", "observedAtIso"], ["createdAtIso"]):
        if not (val := _first_string(payload, path)): continue
        try: parsed = _normalize_datetime(datetime.fromisoformat(val.replace("Z", "+00:00")))
        except ValueError: continue
        if parsed > datetime.now(UTC) + timedelta(minutes=10): raise ValueError(f"timestamp {val!r} is too far in the future.")
        if parsed < datetime(2000, 1, 1, tzinfo=UTC): raise ValueError(f"timestamp {val!r} is too far in the past.")
        return parsed
    return None

def _normalize_datetime(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

def _extract_mapping(payload: dict[str, Any], path: list[str]) -> dict[str, Any] | None:
    v = _get_path(payload, path)
    return v if isinstance(v, dict) else None

def _get_path(payload: dict[str, Any], path: list[str]) -> Any:
    cur: Any = payload
    for seg in path:
        if not isinstance(cur, dict) or seg not in cur: return None
        cur = cur[seg]
    return cur

def _first_string(payload: dict[str, Any], path: list[str]) -> str | None:
    v = _get_path(payload, path)
    if v is None: return None
    t = (v if isinstance(v, str) else str(v)).strip()
    return t or None

def _first_strict_string(payload: dict[str, Any], path: list[str]) -> str | None:
    v = _get_path(payload, path)
    return (v.strip() or None) if isinstance(v, str) else None

def _first_string_from_keys(payload: dict[str, Any], keys: list[str]) -> str | None:
    for k in keys:
        if (v := payload.get(k)) is not None and (t := (v if isinstance(v, str) else str(v)).strip()): return t
    return None

def _to_int(v: Any) -> int | None:
    if isinstance(v, int) and not isinstance(v, bool): return v
    if isinstance(v, float) and v.is_integer(): return int(v)
    if isinstance(v, str):
        try: return int(v.strip())
        except ValueError: return None
    return None

def _to_float(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool): return float(v)
    if isinstance(v, str):
        try: return float(v.strip())
        except ValueError: return None
    return None
