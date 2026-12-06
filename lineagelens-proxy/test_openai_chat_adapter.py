"""Tests for the OpenAI /v1/chat/completions adapter in proxy.py."""
import asyncio
import json
import sys
import pytest
sys.path.insert(0, ".")
import proxy  # noqa: E402
from adapters.contract import RESULT_CAPTURE_UNAVAILABLE, classify_capture_result  # noqa: E402

def test_paths_and_tool_calls():
    assert proxy._is_openai_chat_path("https://api.openai.com/v1/chat/completions")
    assert not proxy._is_openai_chat_path("https://api.openai.com/v1/responses") and not proxy._is_openai_chat_path("https://api.anthropic.com/v1/messages")
    az = "https://my-resource.openai.azure.com/openai/deployments/gpt-4o/chat/completions?api-version=2024-02-01"
    assert proxy._is_openai_chat_path(az) and proxy.detect_provider_from_inbound("/openai/deployments/gpt-4o/chat/completions", {}) == "openai"
    b1 = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "app/foo.py", "content": "print(1)\n"})}}]}}]}).encode()
    edits = proxy._parse_openai_tool_call_to_edits(proxy._extract_openai_choices_from_body(b1)[0]["tool_calls"][0])
    assert (edits[0]["file_path"], edits[0]["new_string"], edits[0]["verb"], edits[0]["tool_use_id"]) == ("app/foo.py", "print(1)\n", "write", "call_1")
    assert proxy._parse_openai_tool_call_to_edits({"id": "c1", "name": "write_to_file", "arguments": json.dumps({"file_path": "x.ts", "new_content": "export {}"})})[0]["file_path"] == "x.ts"
    rep = proxy._parse_openai_tool_call_to_edits({"id": "c2", "name": "str_replace", "arguments": json.dumps({"path": "a.py", "old_str": "x", "new_str": "y"})})[0]
    assert (rep["verb"], rep["old_string"], rep["new_string"]) == ("replace", "x", "y")
    ap = proxy._parse_openai_tool_call_to_edits({"id": "c3", "name": "apply_patch", "arguments": json.dumps({"input": "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch\n"})})[0]
    assert (ap["file_path"], ap["new_string"]) == ("a.py", "y")
    df = proxy._parse_openai_tool_call_to_edits({"id": "c4", "name": "edit_file", "arguments": json.dumps({"path": "a.py", "diff": "--- a/a.py\n+++ b/a.py\n@@\n-old\n+new\n"})})[0]
    assert "new" in df["new_string"] and "old" in df["old_string"]
    leg = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "function_call": {"name": "write_file", "arguments": json.dumps({"path": "legacy.py", "content": "x=1"})}}}]}).encode()
    assert proxy._parse_openai_tool_call_to_edits(proxy._extract_openai_choices_from_body(leg)[0]["tool_calls"][0])[0]["file_path"] == "legacy.py"

def test_streaming_and_text_fallbacks():
    args_str = json.dumps({"path": "stream.py", "content": "print('hi')\n"})
    half = len(args_str) // 2
    ev = [{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_s", "function": {"name": "write_file", "arguments": ""}}]}}]}, {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": args_str[:half]}}]}}]}, {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": args_str[half:]}}]}}]}]
    ch_tc = proxy._extract_openai_choices_from_sse([("\n\n".join(f"data: {json.dumps(e)}" for e in ev) + "\n\n").encode()])
    assert ch_tc[0]["tool_calls"][0]["arguments"] == args_str and proxy._parse_openai_tool_call_to_edits(ch_tc[0]["tool_calls"][0])[0]["file_path"] == "stream.py"
    ev_txt = [{"choices": [{"index": 0, "delta": {"content": "hello "}}]}, {"choices": [{"index": 0, "delta": {"content": "world"}}]}]
    assert proxy._extract_openai_choices_from_sse([("\n\n".join(f"data: {json.dumps(e)}" for e in ev_txt) + "\n\n").encode()])[0]["content"] == "hello world"
    sr = proxy._parse_aider_search_replace("Here is the change:\n\nmathweb/flask/app.py\n```python\n<<<<<<< SEARCH\ndef hello():\n    return 1\n=======\ndef hello():\n    return 2\n>>>>>>> REPLACE\n```\n")
    assert sr[0]["file_path"] == "mathweb/flask/app.py" and sr[0]["verb"] == "replace" and "return 2" in sr[0]["new_string"]
    assert proxy._parse_text_content_to_edits("src/x.py\n```\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n```\n")[0]["tool_name"] == "aider_search_replace"
    ud = proxy._parse_text_content_to_edits("Sure:\n\n```diff\n--- a/src/foo.py\n+++ b/src/foo.py\n@@ -1,2 +1,2 @@\n import os\n-x = 1\n+x = 2\n```\n")
    assert ud[0]["file_path"] == "src/foo.py" and "x = 2" in ud[0]["new_string"] and "x = 1" in ud[0]["old_string"]
    gd = proxy._parse_unified_diff("diff --git a/a.py b/a.py\nindex e69de29..4b825dc 100644\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+print('hi')\n")
    assert gd[0]["file_path"] == "a.py" and "print('hi')" in gd[0]["new_string"]
    assert proxy._parse_text_content_to_edits("```python\n# file: app/bar.py\ndef bar():\n    pass\n```\n")[0]["file_path"] == "app/bar.py"
    assert proxy._parse_fenced_code_blocks("```python path=app/baz.py\nx = 1\n```\n")[0]["file_path"] == "app/baz.py"
    assert proxy._parse_text_content_to_edits("```python\nprint('orphan code')\n```\n")[0]["file_path"] == "proxy-capture"

def test_mixed_multi_choice_and_results():
    mixed = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": "src/y.py\n```\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n```", "tool_calls": [{"id": "call_m", "function": {"name": "write_file", "arguments": json.dumps({"path": "z.py", "content": "z=1"})}}]}}]}).encode()
    c_m = proxy._extract_openai_choices_from_body(mixed)
    assert proxy._parse_openai_tool_call_to_edits(c_m[0]["tool_calls"][0])[0]["file_path"] == "z.py" and proxy._parse_text_content_to_edits(c_m[0]["content"])[0]["file_path"] == "src/y.py"
    multi = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "tool_calls": [{"id": "c0", "function": {"name": "write_file", "arguments": json.dumps({"path": "a.py", "content": "a"})}}]}}, {"index": 1, "message": {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "write_file", "arguments": json.dumps({"path": "b.py", "content": "b"})}}]}}]}).encode()
    assert sorted(e["file_path"] for ch in proxy._extract_openai_choices_from_body(multi) for tc in ch["tool_calls"] for e in proxy._parse_openai_tool_call_to_edits(tc)) == ["a.py", "b.py"]
    res_body = json.dumps({"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": None, "tool_calls": [{"id": "call_x", "function": {"name": "write_file", "arguments": "{}"}}]}, {"role": "tool", "tool_call_id": "call_x", "content": "File written"}]}).encode()
    assert proxy._extract_openai_tool_results(res_body)[0]["tool_call_id"] == "call_x"
    assert proxy._classify_openai_tool_result({"content": "ok"})[0] == "applied" and proxy._classify_openai_tool_result({"content": "Error: no such file"})[0] == "errored" and proxy._classify_openai_tool_result({"content": "User rejected edit"})[0] == "rejected"

def test_capture_lifecycle_malformed_and_contract():
    captured, orig = [], proxy._ingest_edit
    async def fake_ingest(edit, session_key, status, error_message, provider):
        captured.append((edit["file_path"], status, provider))
    proxy._ingest_edit = fake_ingest
    proxy._pending_edits.clear()
    try:
        async def run():
            assert await proxy._capture_openai_chat_from_body("s1", json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "tool_calls": [{"id": "call_z", "function": {"name": "write_file", "arguments": json.dumps({"path": "w.py", "content": "w"})}}]}}]}).encode(), {}, None, "openai")
            assert ("s1", "call_z") in proxy._pending_edits
            await proxy._resolve_openai_pending_edits("s1", [{"tool_call_id": "call_z", "content": "Done"}], "openai")
            assert await proxy._capture_openai_chat_from_body("s2", json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": "src/q.py\n```\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n```"}}]}).encode(), {}, None, "openai")
            assert not await proxy._capture_openai_chat_from_body("s3", json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": "Just prose."}}]}).encode(), {}, None, "openai")
            await asyncio.sleep(0.05)
            assert ("s1", "call_z") not in proxy._pending_edits and captured == [("w.py", "applied", "openai"), ("src/q.py", "applied", "openai")]
        asyncio.run(run())
    finally:
        proxy._ingest_edit = orig
    assert proxy._parse_openai_tool_call_to_edits({"id": "c", "name": "write_file", "arguments": "{bad"}) == []
    assert proxy._parse_aider_search_replace("f.py\n```\n<<<<<<< SEARCH\nincomplete\n") == []
    assert proxy._extract_openai_choices_from_body(b"not json") == [] and proxy._extract_openai_tool_results(b"not json") == []
    assert proxy._OPENAI_CHAT_CAPABILITY.provider == "openai_chat" and proxy._OPENAI_CHAT_CAPABILITY.fidelity == "partial"
    assert classify_capture_result(tool_name="edit_file", mutating_tool_names={"edit_file"}, edits=proxy._parse_openai_tool_call_to_edits({"id": "t1", "name": "edit_file", "arguments": "{bad"}), input_was_dict=False) == RESULT_CAPTURE_UNAVAILABLE
