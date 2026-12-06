"""Tests for Agent Trace import/export: spec conformance, schema shape, conversion, and import hashing."""
from __future__ import annotations
import hashlib
import json
import os
import pathlib
from datetime import datetime
from types import SimpleNamespace
import pytest

os.environ.setdefault("JWT_SECRET_KEY", "pytest-jwt-secret-key-abcdefghijklmnopqrstuvwxyz0123456789")
from app.schemas.agent_trace import AgentTraceDocument, AgentTraceFile as _ATF, AgentTraceRecord, SCHEMA_VERSION, SPEC_VERSION  # noqa: E402
from app.services.agent_trace_service import agent_trace_to_provenance_payload, compute_import_hash, record_to_agent_trace  # noqa: E402

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

def _rec(uuid, *, model="claude-opus-4-5", file_path=None, workspace_id="ws-test", cursor_line=None, inserted_code=None, payload=None):
    return SimpleNamespace(uuid=uuid, file_path=file_path or f"src/{uuid}.py", model_name=model, workspace_id=workspace_id, timestamp_iso=datetime.fromisoformat("2026-06-01T10:00:00+00:00"), inserted_code=inserted_code, cursor_line=cursor_line, provenance_payload=payload or {})

def test_export_shape_and_metadata():
    assert AgentTraceRecord is AgentTraceDocument and SPEC_VERSION == "0.1.0"
    doc = record_to_agent_trace(_rec("abc-123", model="gpt-4o", file_path="src/auth.py", workspace_id="ws-acme"))
    assert doc.version == SPEC_VERSION and doc.id == "abc-123" and doc.timestamp.startswith("2026-06-01T")
    d = doc.model_dump()
    assert all(k in d for k in ("version", "id", "timestamp", "files", "metadata"))
    assert len(doc.files) == 1 and doc.files[0].path == "src/auth.py" and len(doc.files[0].conversations) == 1 and len(doc.files[0].conversations[0].ranges) == 1
    assert doc.files[0].conversations[0].contributor.model_id == "gpt-4o"
    assert doc.metadata["lineagelens.workspaceId"] == "ws-acme" and doc.metadata["lineagelens.schemaVersion"] == SCHEMA_VERSION
    assert doc.vcs is None and doc.tool is None and "lineagelens.evidence" not in doc.metadata
    r = d["files"][0]["conversations"][0]["ranges"][0]
    assert "start_line" in r and "end_line" in r and "startLine" not in r and json.loads(json.dumps(doc.model_dump(exclude_none=True)))["id"] == "abc-123"

@pytest.mark.parametrize("model,conf,expected_type", [
    ("claude-opus-4-5", {"value": 0.9, "level": "high"}, "ai"),
    ("claude-opus-4-5", {"value": 0.5, "level": "medium"}, "mixed"),
    ("claude-opus-4-5", {"value": 0.1, "level": "low"}, "unknown"),
    (None, None, "unknown"),
])
def test_contributor_types(model, conf, expected_type):
    payload = {"normalizedEvent": {"confidence": conf}} if conf else {}
    assert record_to_agent_trace(_rec("r1", model=model, payload=payload)).files[0].conversations[0].contributor.type == expected_type

def test_ranges_previews_vcs_tool_and_evidence():
    assert record_to_agent_trace(_rec("r1", cursor_line=42)).files[0].conversations[0].ranges[0].start_line == 43
    assert record_to_agent_trace(_rec("r1", cursor_line=None)).files[0].conversations[0].ranges[0].start_line == 1
    r0 = record_to_agent_trace(_rec("r1", cursor_line=0)).files[0].conversations[0].ranges[0]
    assert r0.start_line == 1 and r0.end_line >= r0.start_line
    prev_long = record_to_agent_trace(_rec("r1", inserted_code="x = 1\n" * 100)).metadata.get("lineagelens.insertedCodePreview")
    assert prev_long is not None and len(prev_long) <= 120
    assert "lineagelens.insertedCodePreview" not in (record_to_agent_trace(_rec("r1", inserted_code=None)).metadata or {})
    assert "\n" not in record_to_agent_trace(_rec("r1", inserted_code="a = 1\nb = 2\n")).metadata.get("lineagelens.insertedCodePreview", "")
    doc_vcs = record_to_agent_trace(_rec("r1", inserted_code="def f():\n    return 1\n", payload={"repository": {"gitCommit": "a1b2c3d4"}, "normalizedEvent": {"confidence": {"value": 0.85, "level": "high"}, "source": {"toolName": "claude-code", "adapterName": "anthropic-proxy", "sessionId": "sess-001", "conversationId": "conv-abc", "operationType": "edit", "evidence": [{"source": "proxy", "field": "model", "value": "claude-opus-4-5", "weight": 0.9}, {"source": "extension", "field": "file_path", "value": "auth.py", "weight": 0.5}]}}}))
    assert doc_vcs.vcs.type == "git" and doc_vcs.vcs.revision == "a1b2c3d4"
    assert doc_vcs.files[0].conversations[0].ranges[0].content_hash == "sha256:" + hashlib.sha256(b"def f():\n    return 1\n").hexdigest()
    assert doc_vcs.metadata["lineagelens.confidence"] == {"score": 0.85, "level": "high"}
    assert doc_vcs.tool.name == "claude-code" and doc_vcs.metadata["lineagelens.tool"]["adapter"] == "anthropic-proxy" and doc_vcs.metadata["lineagelens.tool"]["sessionId"] == "sess-001"
    assert len(doc_vcs.metadata["lineagelens.evidence"]) == 2 and doc_vcs.metadata["lineagelens.evidence"][0]["weight"] == 0.9

def test_json_schema_validation():
    pytest.importorskip("jsonschema", reason="jsonschema not installed")
    from jsonschema import FormatChecker, validate
    schema = json.loads((FIXTURES / "agent_trace_schema.json").read_text())
    sample = json.loads((FIXTURES / "agent_trace_sample.json").read_text())
    validate(instance=sample, schema=schema, format_checker=FormatChecker())
    doc = record_to_agent_trace(_rec("550e8400-e29b-41d4-a716-446655440001", model="claude-opus-4-5", file_path="src/auth.py", cursor_line=10, inserted_code="def foo():\n    pass\n", payload={"normalizedEvent": {"source": {"toolName": "claude-code"}, "confidence": {"value": 0.85, "level": "high"}}}))
    validate(instance=doc.model_dump(exclude_none=True), schema=schema, format_checker=FormatChecker())

def test_sample_import_and_round_trip():
    sample = json.loads((FIXTURES / "agent_trace_sample.json").read_text())
    doc = AgentTraceDocument.model_validate(sample)
    assert doc.version == "0.1.0" and doc.id == "550e8400-e29b-41d4-a716-446655440000" and len(doc.files) == 2
    assert [f.path for f in doc.files] == ["src/utils/parser.ts", "src/utils/helpers.ts"]
    assert doc.files[0].conversations[0].contributor.model_id == "anthropic/claude-opus-4-5-20251101" and doc.files[1].conversations[0].contributor.model_id == "openai/gpt-4o"
    assert all(c.contributor.type == "ai" for af in doc.files for c in af.conversations)
    assert (doc.files[0].conversations[0].ranges[0].start_line, doc.files[0].conversations[0].ranges[0].end_line) == (42, 67)
    assert (doc.files[1].conversations[0].ranges[0].start_line, doc.files[1].conversations[0].ranges[0].end_line) == (10, 25)
    assert doc.vcs.type == "git" and doc.vcs.revision == "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0" and doc.tool.name == "cursor" and doc.tool.version == "2.4.0"
    for idx, expected_path, expected_model in [(0, "src/utils/parser.ts", "anthropic/claude-opus-4-5-20251101"), (1, "src/utils/helpers.ts", "openai/gpt-4o")]:
        narrow = AgentTraceDocument(version=doc.version, id=doc.id, timestamp=doc.timestamp, vcs=doc.vcs, tool=doc.tool, files=[_ATF(path=doc.files[idx].path, conversations=[doc.files[idx].conversations[0]])], metadata=doc.metadata)
        p = agent_trace_to_provenance_payload(narrow, "ws-imported", "2026-06-03T00:00:00Z")
        assert p["filePath"] == expected_path and p["normalizedEvent"]["model"]["name"] == expected_model and p["normalizedEvent"]["source"]["toolName"] == "cursor" and p["importSource"] == "agent-trace-import"
    rt_doc = record_to_agent_trace(_rec("r1", model="claude-opus-4-5", cursor_line=10, payload={"normalizedEvent": {"source": {"toolName": "claude-code", "evidence": [{"source": "proxy", "weight": 0.9}]}, "confidence": {"value": 0.85, "level": "high"}}}))
    rt = agent_trace_to_provenance_payload(rt_doc, workspace_id="ws-test", imported_at="2026-06-01T00:00:00+00:00")
    assert rt["workspaceId"] == "ws-test" and rt["normalizedEvent"]["model"]["name"] == "claude-opus-4-5" and rt["normalizedEvent"]["confidence"]["value"] == 0.85 and rt["normalizedEvent"]["source"]["evidence"][0]["source"] == "proxy"

def _minimal_doc(doc_id: str, workspace_id: str = "ws-test") -> AgentTraceDocument:
    return AgentTraceDocument.model_validate({"version": SPEC_VERSION, "id": doc_id, "timestamp": "2026-06-01T10:00:00+00:00", "files": [{"path": f"src/{doc_id}.py", "conversations": [{"ranges": [{"start_line": 1, "end_line": 1}]}]}], "metadata": {"lineagelens.workspaceId": workspace_id}})

def test_minimal_docs_and_import_hashes():
    d_min = AgentTraceDocument.model_validate({"version": SPEC_VERSION, "id": "00000000-0000-4000-8000-000000000001", "timestamp": "2026-06-01T10:00:00+00:00", "files": [{"path": "src/foo.py", "conversations": [{"ranges": [{"start_line": 1, "end_line": 5}]}]}]})
    assert d_min.id == "00000000-0000-4000-8000-000000000001" and d_min.files[0].path == "src/foo.py"
    d_opt = AgentTraceDocument.model_validate({"version": SPEC_VERSION, "id": "00000000-0000-4000-8000-000000000002", "timestamp": "2026-06-01T10:00:00+00:00", "files": []})
    assert d_opt.vcs is None and d_opt.tool is None and d_opt.metadata is None
    psha, h1 = compute_import_hash(_minimal_doc("r1"), prev_hash=None)
    _, h2_chain = compute_import_hash(_minimal_doc("r2"), prev_hash=h1)
    _, h2_nochain = compute_import_hash(_minimal_doc("r2"), prev_hash=None)
    assert len(psha) == 64 and len(h1) == 64 and all(c in "0123456789abcdef" for c in h1)
    assert h2_chain != h2_nochain and h1 != h2_nochain
    assert compute_import_hash(_minimal_doc("r1"), prev_hash="abc")[1] == compute_import_hash(_minimal_doc("r1"), prev_hash="abc")[1]
