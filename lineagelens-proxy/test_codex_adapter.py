"""Tests for the OpenAI Codex CLI (Responses API) adapter in proxy.py."""
import asyncio
import json
import sys
import pytest
sys.path.insert(0, ".")
import proxy  # noqa: E402
from adapters.contract import RESULT_CAPTURE_UNAVAILABLE, RESULT_UNKNOWN, classify_capture_result  # noqa: E402

def test_dsl_add_update_delete_move_multi():
    e_add = proxy._parse_apply_patch_dsl("*** Begin Patch\n*** Add File: src/new.py\n+def hello():\n+    return \"world\"\n*** End Patch\n")
    assert len(e_add) == 1 and (e_add[0]["verb"], e_add[0]["file_path"], e_add[0]["old_string"], e_add[0]["moved_to"]) == ("add", "src/new.py", "", "")
    assert e_add[0]["new_string"] == "def hello():\n    return \"world\""
    e_upd = proxy._parse_apply_patch_dsl("*** Begin Patch\n*** Update File: src/foo.py\n@@ def foo():\n-    return 1\n+    return 2\n*** End Patch\n")
    assert len(e_upd) == 1 and (e_upd[0]["verb"], e_upd[0]["old_string"], e_upd[0]["new_string"]) == ("update", "    return 1", "    return 2")
    e_ctx = proxy._parse_apply_patch_dsl("*** Begin Patch\n*** Update File: src/foo.py\n@@ def foo():\n def foo():\n-    return 1\n+    return 2\n     # trailing comment\n*** End Patch\n")
    assert "def foo():" in e_ctx[0]["old_string"] and "    # trailing comment" in e_ctx[0]["new_string"] and "return 1" in e_ctx[0]["old_string"] and "return 2" in e_ctx[0]["new_string"]
    e_del = proxy._parse_apply_patch_dsl("*** Begin Patch\n*** Delete File: src/old.py\n*** End Patch\n")
    assert (e_del[0]["verb"], e_del[0]["file_path"], e_del[0]["new_string"]) == ("delete", "src/old.py", "")
    e_mov = proxy._parse_apply_patch_dsl("*** Begin Patch\n*** Update File: src/foo.py\n*** Move to: src/bar.py\n@@ x\n-old\n+new\n*** End Patch\n")
    assert (e_mov[0]["file_path"], e_mov[0]["moved_to"]) == ("src/foo.py", "src/bar.py")
    e_multi = proxy._parse_apply_patch_dsl("*** Begin Patch\n*** Add File: a.py\n+a\n*** Update File: b.py\n@@\n-old\n+new\n*** Delete File: c.py\n*** End Patch\n")
    assert [e["verb"] for e in e_multi] == ["add", "update", "delete"] and [e["file_path"] for e in e_multi] == ["a.py", "b.py", "c.py"]
    assert proxy._parse_apply_patch_dsl("") == [] and proxy._parse_apply_patch_dsl("   \n  \n") == []

def test_codex_function_call_parsing():
    patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch\n"
    edits = proxy._parse_codex_function_call_to_edits({"type": "function_call", "id": "fc_1", "call_id": "call_xyz", "name": "apply_patch", "arguments": json.dumps({"input": patch})})
    assert len(edits) == 1 and (edits[0]["tool_use_id"], edits[0]["tool_name"], edits[0]["file_path"], edits[0]["verb"], edits[0]["old_string"], edits[0]["new_string"]) == ("call_xyz", "apply_patch", "a.py", "update", "x", "y")
    multi = proxy._parse_codex_function_call_to_edits({"type": "function_call", "call_id": "call_xyz", "name": "apply_patch", "arguments": json.dumps({"input": "*** Begin Patch\n*** Add File: a.py\n+a\n*** Add File: b.py\n+b\n*** End Patch\n"})})
    assert len(multi) == 2 and multi[0]["edit_index"] == 0 and multi[1]["edit_index"] == 1 and multi[0]["tool_use_id"] == multi[1]["tool_use_id"] == "call_xyz"
    assert proxy._parse_codex_function_call_to_edits({"type": "function_call", "call_id": "c1", "name": "shell", "arguments": json.dumps({"command": ["ls"]})}) == []
    assert proxy._parse_codex_function_call_to_edits({"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": json.dumps({"path": "f.py"})}) == []
    assert proxy._parse_codex_function_call_to_edits({"type": "function_call", "call_id": "c1", "name": "apply_patch", "arguments": "{bad"}) == []

def test_extract_function_calls_body_and_sse():
    body = json.dumps({"output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}, {"type": "function_call", "id": "fc_1", "call_id": "call_xyz", "name": "apply_patch", "arguments": "{}"}, {"type": "function_call", "id": "fc_2", "call_id": "call_xyz2", "name": "shell", "arguments": "{}"}]}).encode()
    fcs = proxy._extract_codex_function_calls_from_body(body)
    assert len(fcs) == 2 and fcs[0]["call_id"] == "call_xyz" and fcs[1]["name"] == "shell"
    args_str = json.dumps({"input": "*** Begin Patch\n*** Add File: a.py\n+x\n*** End Patch\n"})
    half = len(args_str) // 2
    ev1 = [json.dumps({"type": "response.output_item.added", "output_index": 0, "item": {"id": "fc_1", "type": "function_call", "call_id": "call_xyz", "name": "apply_patch", "arguments": ""}}), json.dumps({"type": "response.function_call_arguments.delta", "output_index": 0, "delta": args_str[:half]}), json.dumps({"type": "response.function_call_arguments.delta", "output_index": 0, "delta": args_str[half:]}), json.dumps({"type": "response.output_item.done", "output_index": 0, "item": {"id": "fc_1", "type": "function_call", "call_id": "call_xyz", "name": "apply_patch", "arguments": args_str}})]
    fcs_sse = proxy._extract_codex_function_calls_from_sse([("\n\n".join(f"data: {e}" for e in ev1) + "\n\n").encode()])
    assert len(fcs_sse) == 1 and fcs_sse[0]["call_id"] == "call_xyz" and fcs_sse[0]["arguments"] == args_str
    args_nodone = '{"input":"*** Begin Patch\\n*** Delete File: x.py\\n*** End Patch\\n"}'
    ev2 = [json.dumps({"type": "response.output_item.added", "output_index": 0, "item": {"id": "fc_1", "type": "function_call", "call_id": "call_aaa", "name": "apply_patch", "arguments": ""}}), json.dumps({"type": "response.function_call_arguments.delta", "output_index": 0, "delta": args_nodone})]
    fcs_nd = proxy._extract_codex_function_calls_from_sse([("\n\n".join(f"data: {e}" for e in ev2) + "\n\n").encode()])
    assert len(fcs_nd) == 1 and fcs_nd[0]["arguments"] == args_nodone

def test_extract_and_classify_outputs():
    body = json.dumps({"model": "gpt-5-codex", "input": [{"type": "message", "role": "user", "content": "hi"}, {"type": "function_call_output", "call_id": "call_xyz", "output": "Patch applied successfully"}, {"type": "function_call_output", "call_id": "call_xyz2", "output": "Error: file not found"}]}).encode()
    outs = proxy._extract_codex_function_call_outputs(body)
    assert len(outs) == 2 and outs[0]["call_id"] == "call_xyz" and outs[1]["output"].startswith("Error")

@pytest.mark.parametrize("output,expected,substr", [
    ("", "applied", None), ("Done!", "applied", None), ("Error: could not find old string", "errored", None),
    ("No such file or directory", "errored", None), ("User rejected the patch", "rejected", None), ({"error": "permission denied"}, "errored", "permission"),
])
def test_classify_codex_output(output, expected, substr):
    status, msg = proxy._classify_codex_function_call_output({"output": output})
    assert status == expected
    if substr: assert substr in msg

def test_session_keys_and_paths():
    assert proxy._codex_session_key({"instructions": "You are Codex"}, {"authorization": "Bearer sk-abc"}) == proxy._codex_session_key({"instructions": "You are Codex"}, {"authorization": "Bearer sk-abc"})
    assert proxy._codex_session_key({"instructions": "A"}, {"authorization": "Bearer sk-abc"}) != proxy._codex_session_key({"instructions": "B"}, {"authorization": "Bearer sk-abc"})
    assert len(proxy._codex_session_key({"input": [{"role": "developer", "content": "You are Codex CLI"}]}, {"authorization": "Bearer sk-abc"})) == 16
    assert proxy._session_key({"system": "You are Claude"}, {"authorization": "Bearer sk-abc"}) != proxy._codex_session_key({"instructions": "You are Claude"}, {"authorization": "Bearer sk-abc"})
    assert proxy._is_codex_responses_path("https://api.openai.com/v1/responses") and proxy._is_codex_responses_path("https://api.openai.com/v1/responses/stream")
    assert not proxy._is_codex_responses_path("https://api.openai.com/v1/chat/completions")

def test_codex_lifecycle_and_contract():
    captured, orig = [], proxy._ingest_edit
    async def fake_ingest(edit, session_key, status, error_message, provider):
        captured.append((edit, status, error_message, provider))
    proxy._ingest_edit = fake_ingest
    proxy._pending_edits.clear()
    try:
        async def run():
            await proxy._store_codex_pending_edits("cs1", [{"type": "function_call", "call_id": "c42", "name": "apply_patch", "arguments": json.dumps({"input": "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch\n"})}])
            assert ("cs1", "c42") in proxy._pending_edits
            await proxy._resolve_codex_pending_edits("cs1", [{"type": "function_call_output", "call_id": "c42", "output": "Patch applied"}], "openai")
            await proxy._store_codex_pending_edits("sk", [{"type": "function_call", "call_id": "cm", "name": "apply_patch", "arguments": json.dumps({"input": "*** Begin Patch\n*** Add File: a.py\n+a\n*** Add File: b.py\n+b\n*** End Patch\n"})}])
            await proxy._resolve_codex_pending_edits("sk", [{"type": "function_call_output", "call_id": "cm", "output": "Done!"}], "openai")
            await proxy._store_codex_pending_edits("se", [{"type": "function_call", "call_id": "ce", "name": "apply_patch", "arguments": json.dumps({"input": "*** Begin Patch\n*** Update File: x.py\n@@\n-a\n+b\n*** End Patch\n"})}])
            await proxy._resolve_codex_pending_edits("se", [{"type": "function_call_output", "call_id": "ce", "output": "Error: did not match expected context"}], "openai")
            await asyncio.sleep(0.05)
            assert ("cs1", "c42") not in proxy._pending_edits and captured[0][1] == "applied" and captured[0][3] == "openai" and captured[0][0]["new_string"] == "y"
            assert sorted(c[0]["file_path"] for c in captured[1:3]) == ["a.py", "b.py"] and all(c[1] == "applied" for c in captured[1:3])
            assert captured[3][1] == "errored" and "context" in captured[3][2]
        asyncio.run(run())
    finally:
        proxy._ingest_edit = orig
    assert proxy._CODEX_CAPABILITY.provider == "codex" and proxy._CODEX_CAPABILITY.supports_multi_edit is True
    assert classify_capture_result(tool_name="apply_patch", mutating_tool_names={"apply_patch"}, edits=proxy._parse_codex_function_call_to_edits({"name": "apply_patch", "call_id": "c1", "arguments": "{not valid json"}), input_was_dict=False) == RESULT_CAPTURE_UNAVAILABLE
    assert classify_capture_result(tool_name="shell", mutating_tool_names={"apply_patch"}, edits=[], input_was_dict=True) == RESULT_UNKNOWN
