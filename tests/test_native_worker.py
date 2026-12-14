import io
import json
import os
from importlib import import_module

import pytest

protocol = import_module("agentforge.container_bridge")
tools = import_module("agentforge.native_tools")
worker = import_module("agentforge.native_worker")

MODEL = "fixture-fast"
PROMPT = '{"task":"fixture","objective":"Edit the file","acceptance":["Exact bytes"],"purpose":"Edit","context":[]}'


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "readonly.py").write_bytes(b"VALUE = 7\n")
    (tmp_path / "output.py").write_bytes(b"first\nold\nlast\n")
    return tools.Workspace(tmp_path, ("readonly.py", "output.py"), ("output.py", "fresh.py"))


def test_native_tools_use_only_approved_files_and_exact_edits(workspace):
    assert [row["path"] for row in workspace.invoke("list_files", {})["files"]] == [
        "fresh.py", "output.py", "readonly.py",
    ]
    assert workspace.invoke("read_file", {"path": "output.py", "start_line": 2, "end_line": 2})["text"] == "old\n"
    assert workspace.invoke("search_text", {"text": "VALUE"}) == {
        "matches": [{"path": "readonly.py", "line": 1}], "truncated": False,
    }
    workspace.invoke("write_file", {"path": "fresh.py", "content": "new\n"})
    with pytest.raises(tools.ToolError, match="scope"):
        workspace.invoke("read_file", {"path": "fresh.py"})
    workspace.invoke("replace_text", {"path": "output.py", "old": "old", "new": "new"})
    assert (workspace.root / "output.py").read_bytes() == b"first\nnew\nlast\n"
    assert (workspace.root / "readonly.py").read_bytes() == b"VALUE = 7\n"
    assert workspace.invoke("finish", {}) == {"finished": True}


@pytest.mark.parametrize(("tool", "args", "reason"), [
    ("list_files", {"path": "."}, "invalid_arguments"),
    ("read_file", {"path": "../secret"}, "scope"),
    ("read_file", {"path": "tests/contract.py"}, "scope"),
    ("read_file", {"path": "output.py", "start_line": True}, "invalid_arguments"),
    ("read_file", {"path": "output.py", "start_line": 3, "end_line": 1}, "invalid_range"),
    ("search_text", {"text": ""}, "invalid_arguments"),
    ("search_text", {"text": "a\nb"}, "invalid_arguments"),
    ("write_file", {"path": "readonly.py", "content": "wrong"}, "scope"),
    ("write_file", {"path": "output.py", "content": "ё" * 32_768}, "file_limit"),
    ("write_file", {"path": "output.py", "content": "x" * 32_769}, "invalid_arguments"),
    ("replace_text", {"path": "output.py", "old": "absent", "new": "wrong"}, "missing_match"),
    ("replace_text", {"path": "output.py", "old": "\n", "new": "wrong"}, "ambiguous_match"),
    ("replace_text", {"path": "fresh.py", "old": "anything", "new": "wrong"}, "scope"),
    ("finish", {"accepted": True}, "invalid_arguments"),
    ("shell", {"command": "nothing"}, "unknown_tool"),
])
def test_native_tools_refuse_invalid_operations_without_edits(workspace, tool, args, reason):
    before = {item.name: item.read_bytes() for item in workspace.root.iterdir()}
    with pytest.raises(tools.ToolError, match=reason):
        workspace.invoke(tool, args)
    assert {item.name: item.read_bytes() for item in workspace.root.iterdir()} == before


def test_native_tools_refuse_missing_hardlinked_and_protected_entries(workspace):
    path = workspace.root / "output.py"
    path.unlink()
    with pytest.raises(tools.ToolError, match="missing_file"):
        workspace.invoke("read_file", {"path": "output.py"})
    with pytest.raises(tools.ToolError, match="missing_file"):
        workspace.invoke("replace_text", {"path": "output.py", "old": "x", "new": "y"})
    os.link(workspace.root / "readonly.py", path)
    with pytest.raises(tools.ToolError, match="unsafe_file"):
        workspace.invoke("write_file", {"path": "output.py", "content": "bad"})
    assert path.read_bytes() == b"VALUE = 7\n"
    with pytest.raises(tools.ToolError, match="unsafe_workspace"):
        tools.Workspace(workspace.root, ("tests/contract.py",), ())


def answer(turn, tool=None, args=None, *, model=MODEL, usage=True):
    message = {"role": "assistant", "content": "not executable", "reasoning_content": "do not propagate reasoning"}
    if tool is not None:
        message["tool_calls"] = [{"id": f"tool_{turn}", "type": "function", "function": {
            "name": tool, "arguments": json.dumps(args) if not isinstance(args, str) else args,
        }}]
    result = {"model": model, "choices": [{"message": message, "finish_reason": "tool_calls" if tool else "stop"}]}
    if usage:
        result["usage"] = {"prompt_tokens": 30, "completion_tokens": 10}
    return json.dumps(result).encode("ascii")


def framed(responses):
    stream = io.BytesIO()
    for turn, chunk in enumerate(responses, 1):
        protocol.send(stream, b"H", turn, b"application/json")
        for offset in range(0, len(chunk), 8192):
            protocol.send(stream, b"D", turn, chunk[offset:offset + 8192])
        protocol.send(stream, b"Z", turn)
    stream.seek(0)
    return stream


def run_worker(workspace, responses, *, context=16_384):
    output = io.BytesIO()
    events = []
    code = worker.run(MODEL, context, PROMPT, workspace.root, workspace.reads, workspace.writes,
                      reader=framed(responses), writer=output, emit=events.append)
    output.seek(0)
    messages = [json.loads(data) for kind, _, data in iter(lambda: protocol.receive(output), None) if kind == b"Q"]
    return code, events, messages


def test_native_loop_pairs_tool_ids_and_corrects_unknown_and_invalid_calls(workspace):
    responses = [answer(1, "unknown", {}), answer(2, "read_file", "{"),
                 answer(3, "read_file", {"path": "readonly.py"}), answer(4, "finish", {}, usage=False)]
    code, events, requests = run_worker(workspace, responses)
    assert code == 0 and events[-1] == {"terminal": "finished"}
    assert [row["error"] for row in events[:-1]] == ["unknown_tool", "invalid_arguments", None, None]
    assert "prompt_tokens" not in events[-2]
    final = requests[-1]["messages"]
    assert [row["tool_call_id"] for row in final if row["role"] == "tool"] == ["tool_1", "tool_2", "tool_3"]
    for i in range(2, len(final), 2):
        assert final[i]["tool_calls"][0]["id"] == final[i + 1]["tool_call_id"]
    assert "do not propagate reasoning" not in repr(requests)


@pytest.mark.parametrize(("case", "reason", "count"), [
    ("syntax", "invalid_response", 1), ("model", "invalid_response", 1), ("claim", "missing_finish", 1),
    ("repeat", "repeated_call", 3), ("failures", "repeated_tool_failure", 3), ("budget", "request_limit", 12),
    ("context", "context_limit", 0), ("response", "response_limit", 1), ("incomplete", "relay_protocol", 1),
    ("multiple", "invalid_tool_call", 1),
])
def test_native_loop_stops_explicitly_without_a_finish(workspace, case, reason, count):
    cases = {
        "syntax": [b"improper json"], "model": [answer(1, "finish", {}, model="other")], "claim": [answer(1)],
        "repeat": [answer(i, "read_file", {"path": "absent"}) for i in range(1, 4)],
        "failures": [answer(i, "read_file", {"path": str(i)}) for i in range(1, 4)],
        "budget": [answer(i, "search_text", {"text": str(i)}) for i in range(1, 13)],
        "context": [], "response": [b"x" * 65_537], "incomplete": [],
        "multiple": [answer(1, "write_file", {"path": "output.py", "content": "illegal"})],
    }
    if case == "multiple":
        payload = json.loads(cases[case][0])
        calls = payload["choices"][0]["message"]["tool_calls"]
        calls.append({**calls[0], "id": "second"})
        cases[case] = [json.dumps(payload).encode()]
    code, events, requests = run_worker(workspace, cases[case], context=1024 if case == "context" else 16_384)
    assert code in (20, 21) and events[-1] == {"terminal": reason}
    assert len(requests) == count
    assert (workspace.root / "output.py").read_bytes() == b"first\nold\nlast\n"
