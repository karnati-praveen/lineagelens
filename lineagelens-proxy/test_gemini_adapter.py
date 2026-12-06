"""Tests for the Google Gemini CLI adapter in proxy.py."""
import asyncio
import json
import sys
import pytest
sys.path.insert(0, ".")
import proxy  # noqa: E402
from adapters.contract import RESULT_CAPTURE_UNAVAILABLE, RESULT_UNKNOWN, classify_capture_result  # noqa: E402

@pytest.mark.parametrize("fc,expected", [
    ({"name": "write_file", "args": {"file_path": "src/new.py", "content": "print('hello')"}}, ("write_file", "src/new.py", "print('hello')", "", "write")),
    ({"name": "WriteFile", "args": {"file_path": "a.py", "content": "x = 1"}}, ("WriteFile", "a.py", "x = 1", "", "write")),
    ({"name": "replace", "args": {"file_path": "src/foo.py", "old_string": "return 1", "new_string": "return 2"}}, ("replace", "src/foo.py", "return 2", "return 1", "replace")),
    ({"name": "replace", "args": {"filePath": "src/foo.py", "oldString": "x", "newString": "y"}}, ("replace", "src/foo.py", "y", "x", "replace")),
    ({"name": "create_file", "args": {"file_path": "new.py", "content": "x"}}, ("create_file", "new.py", "x", "", "create")),
])
def test_mutating_tool_parses(fc, expected):
    edits = proxy._parse_gemini_function_call_to_edits(fc)
    assert len(edits) == 1
    assert (edits[0]["tool_name"], edits[0]["file_path"], edits[0]["new_string"], edits[0]["old_string"], edits[0]["verb"]) == expected

@pytest.mark.parametrize("fc", [
    {"name": "read_file", "args": {"file_path": "foo.py"}},
    {"name": "run_shell_command", "args": {"command": "ls"}},
    {"name": "write_file", "args": {"content": "x"}},
])
def test_non_edit_or_missing_path_skipped(fc):
    assert proxy._parse_gemini_function_call_to_edits(fc) == []

def test_function_call_id_handling():
    assert proxy._parse_gemini_function_call_to_edits({"id": "fc_explicit_123", "name": "write_file", "args": {"file_path": "a.py", "content": "x"}})[0]["tool_use_id"] == "fc_explicit_123"
    uid = proxy._parse_gemini_function_call_to_edits({"name": "write_file", "args": {"file_path": "a.py", "content": "x"}})[0]["tool_use_id"]
    assert uid.startswith("gemini_") and len(uid) == len("gemini_") + 16

def test_extract_function_calls_from_body_and_sse():
    body = json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": "I'll write."}, {"functionCall": {"name": "write_file", "args": {"file_path": "a.py", "content": "a"}}}, {"functionCall": {"name": "write_file", "args": {"file_path": "b.py", "content": "b"}}}]}}]}).encode()
    fcs = proxy._extract_gemini_function_calls_from_body(body)
    assert [f["args"]["file_path"] for f in fcs] == ["a.py", "b.py"]
    c1 = json.dumps({"candidates": [{"content": {"parts": [{"functionCall": {"name": "write_file", "args": {"file_path": "a.py", "content": "a"}}}]}}]})
    c2 = json.dumps({"candidates": [{"content": {"parts": [{"functionCall": {"name": "write_file", "args": {"file_path": "b.py", "content": "b"}}}]}}]})
    assert [f["args"]["file_path"] for f in proxy._extract_gemini_function_calls_from_sse([(f"data: {c1}\n\ndata: {c2}\n\n").encode()])] == ["a.py", "b.py"]

def test_extract_function_responses_roles_and_recency():
    b_multi = json.dumps({"contents": [
        {"role": "user", "parts": [{"text": "do x"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "write_file", "args": {"file_path": "a.py", "content": "x"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "write_file", "response": {"output": "Done old"}}}]},
        {"role": "model", "parts": [{"functionCall": {"name": "replace", "args": {"file_path": "a.py", "old_string": "x", "new_string": "y"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "replace", "response": {"output": "Done new"}}}]},
    ]}).encode()
    frs = proxy._extract_gemini_function_responses(b_multi)
    assert len(frs) == 1 and frs[0]["name"] == "replace"
    b_fn = json.dumps({"contents": [{"role": "function", "parts": [{"functionResponse": {"name": "write_file", "response": {"output": "ok"}}}]}]}).encode()
    assert len(proxy._extract_gemini_function_responses(b_fn)) == 1
    b_par = json.dumps({"contents": [{"role": "user", "parts": [{"functionResponse": {"name": "write_file", "response": {"output": "a"}}}, {"functionResponse": {"name": "write_file", "response": {"output": "b"}}}]}]}).encode()
    assert len(proxy._extract_gemini_function_responses(b_par)) == 2

@pytest.mark.parametrize("resp,expected_status,substr", [
    ({"output": "Wrote file successfully"}, "applied", None),
    ({"error": {"message": "Permission denied"}}, "errored", "Permission"),
    ({"output": "Error: file not writable"}, "errored", None),
    ({"output": "User rejected the change"}, "rejected", None),
    ("Done", "applied", None),
])
def test_classify_gemini_function_response(resp, expected_status, substr):
    status, msg = proxy._classify_gemini_function_response({"name": "write_file", "response": resp})
    assert status == expected_status
    if substr: assert substr in msg

def test_session_keys():
    sk1 = proxy._gemini_session_key({"systemInstruction": {"parts": [{"text": "You are Gemini CLI"}]}}, {"x-goog-api-key": "AIza-abc"})
    sk2 = proxy._gemini_session_key({"systemInstruction": {"parts": [{"text": "You are Gemini CLI"}]}}, {"x-goog-api-key": "AIza-abc"})
    sk3 = proxy._gemini_session_key({"systemInstruction": {"parts": [{"text": "Different"}]}}, {"x-goog-api-key": "AIza-abc"})
    assert sk1 == sk2 and sk1 != sk3
    assert len(proxy._gemini_session_key({"system_instruction": {"parts": [{"text": "You are Gemini"}]}}, {"authorization": "Bearer x"})) == 16
    auth = {"authorization": "Bearer same"}
    keys = {proxy._session_key({"system": "AI"}, auth), proxy._codex_session_key({"instructions": "AI"}, auth), proxy._gemini_session_key({"systemInstruction": {"parts": [{"text": "AI"}]}}, auth)}
    assert len(keys) == 3

def _run_capture_lifecycle(coro_fn):
    captured, orig = [], proxy._ingest_edit
    async def fake_ingest(edit, session_key, status, error_message, provider):
        captured.append((edit, status, error_message, provider))
    proxy._ingest_edit = fake_ingest
    proxy._pending_edits.clear()
    try:
        asyncio.run(coro_fn(captured))
    finally:
        proxy._ingest_edit = orig

def test_lifecycle_applied_fifo_and_errored():
    async def _run_applied(cap):
        await proxy._store_gemini_pending_edits("g1", [{"name": "replace", "args": {"file_path": "a.py", "old_string": "x", "new_string": "y"}}])
        await proxy._resolve_gemini_pending_edits("g1", [{"name": "replace", "response": {"output": "Replaced"}}], "gemini")
        await asyncio.sleep(0.05)
        assert len(cap) == 1 and cap[0][1] == "applied" and cap[0][3] == "gemini" and cap[0][0]["new_string"] == "y"
        assert not [k for k in proxy._pending_edits if k[0] == "g1"]
    _run_capture_lifecycle(_run_applied)

    async def _run_fifo(cap):
        await proxy._store_gemini_pending_edits("sk", [{"name": "write_file", "args": {"file_path": "a.py", "content": "a"}}, {"name": "write_file", "args": {"file_path": "b.py", "content": "b"}}])
        await proxy._resolve_gemini_pending_edits("sk", [{"name": "write_file", "response": {"output": "a"}}, {"name": "write_file", "response": {"output": "b"}}], "gemini")
        await asyncio.sleep(0.05)
        assert [c[0]["file_path"] for c in cap] == ["a.py", "b.py"]
    _run_capture_lifecycle(_run_fifo)

    async def _run_id_and_err(cap):
        await proxy._store_gemini_pending_edits("sk_id", [{"id": "call_aaa", "name": "write_file", "args": {"file_path": "a.py", "content": "a"}}, {"id": "call_bbb", "name": "write_file", "args": {"file_path": "b.py", "content": "b"}}])
        await proxy._resolve_gemini_pending_edits("sk_id", [{"id": "call_bbb", "name": "write_file", "response": {"output": "ok"}}], "gemini")
        await proxy._store_gemini_pending_edits("sk_err", [{"name": "replace", "args": {"file_path": "x.py", "old_string": "a", "new_string": "b"}}])
        await proxy._resolve_gemini_pending_edits("sk_err", [{"name": "replace", "response": {"error": {"message": "Could not find old_string"}}}], "gemini")
        await proxy._resolve_gemini_pending_edits("sk_orphan", [{"name": "read_file", "response": {"content": "..."}}], "gemini")
        await asyncio.sleep(0.05)
        assert cap[0][0]["file_path"] == "b.py" and ("sk_id", "call_aaa") in proxy._pending_edits
        assert cap[1][1] == "errored" and "old_string" in cap[1][2] and len(cap) == 2
    _run_capture_lifecycle(_run_id_and_err)

def test_capability_and_contract():
    assert proxy._GEMINI_CAPABILITY.provider == "gemini" and proxy._GEMINI_CAPABILITY.supports_multi_edit is False
    assert classify_capture_result(tool_name="replace", mutating_tool_names=proxy._GEMINI_FILE_MUTATING_TOOLS, edits=proxy._parse_gemini_function_call_to_edits({"name": "replace", "id": "g1", "args": "not-a-dict"}), input_was_dict=False) == RESULT_CAPTURE_UNAVAILABLE
    assert classify_capture_result(tool_name="list_files", mutating_tool_names=proxy._GEMINI_FILE_MUTATING_TOOLS, edits=[], input_was_dict=True) == RESULT_UNKNOWN
