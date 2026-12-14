import json
from dataclasses import replace

import pytest
import test_native_worker as fixture

from agentforge import native_diagnostics, native_worker
from agentforge.native_limits import CONTEXT_RESERVE, request_budget


def repair_prompt():
    prompt = json.loads(fixture.PROMPT)
    prompt.update(binding={"candidate": {"sha": "a" * 40}}, context=[
        {"source": "tasks/task.md", "text": "Implement the scoped validation contract."},
        {"source": "af-package/ARCHITECTURE.md", "text": "Validation goes before aggregation."},
        {"source": "gate:lint:" + "b" * 64, "text": "F401 unused import.\n" + "authenticated details\n" * 160},
    ])
    return json.dumps(prompt)


def test_native_long_repair_compacts_complete_exchanges(monkeypatch, tmp_path):
    source = tmp_path / "output.py"
    source.write_bytes((b"# Reviewed prerequisite input data for the validation module.\n" * 36) + b"VALUE = 1\n")
    workspace = fixture.tools.Workspace(tmp_path, ("output.py",), ("output.py",))
    monkeypatch.setattr(fixture, "PROMPT", repair_prompt())
    responses = []
    for turn in range(1, 10):
        if turn in (2, 4, 6):
            number = turn // 2
            responses.append(fixture.answer(turn, "replace_text", {"path": "output.py", "old": f"VALUE = {number}",
                                                                  "new": f"VALUE = {number + 1}"}))
        else:
            responses.append(fixture.batch_response(
                ("read_file", {"path": "output.py", "start_line": 1 + turn % 3}), ("list_files", {}),
            ))
    responses.append(fixture.answer(10, "finish", {}))
    code, events, requests = fixture.run_worker(workspace, responses)
    assert code == 0 and events[-1] == {"terminal": "finished"}
    assert source.read_bytes().endswith(b"VALUE = 4\n")
    assert any(event.get("request", [0] * 5)[4] for event in events)
    for request, event in zip(requests, events[:-1], strict=True):
        messages = request["messages"]
        assert messages[:2] == requests[0]["messages"][:2]
        assert event["request"][0] == len(native_worker.request_bytes(fixture.MODEL, messages)) <= 15104
        pending = []
        for item in messages[2:]:
            if item["role"] == "assistant":
                assert not pending
                pending = [call["id"] for call in item["tool_calls"]]
            elif item["role"] == "tool":
                assert pending.pop(0) == item["tool_call_id"]
            else:
                assert not pending
        assert not pending
    update = next(item["content"] for request in requests[2:] for item in request["messages"][2:]
                  if item["role"] == "user" and "observation_stale" in item["content"] and ":true" in item["content"])
    assert '"modified":[{"path":"output.py","bytes":' in update
    task = json.loads(requests[-1]["messages"][1]["content"])
    assert task["starting_candidate"] == "a" * 40 and "F401" in task["context"][-1]["text"]
    assert request_budget(16384) == 15104


def test_dynamic_minimal_state_exhaustion_after_an_authorized_edit(tmp_path):
    workspace = fixture.tools.Workspace(tmp_path, (), ("output.py",))
    initial = native_worker.initial_messages(fixture.PROMPT, workspace.reads, workspace.writes, {})
    exact_context = len(native_worker.request_bytes(fixture.MODEL, initial)) + CONTEXT_RESERVE
    responses = [fixture.answer(1, "write_file", {"path": "output.py", "content": "changed"})]
    code, events, requests = fixture.run_worker(workspace, responses, context=exact_context)
    assert code == 20 and len(requests) == 1
    assert events[-1]["terminal"] == "context_limit" and events[-1]["context"][0] > events[-1]["context"][1]
    assert (tmp_path / "output.py").read_text() == "changed"
    summary = native_diagnostics.native_summary(events)
    assert summary["context_exhausted"] == events[-1]["context"]
    assert summary["compactions"] == 1 and summary["request_bytes_initial"] == events[0]["request"][0]


def test_resource_budget_classification_requires_settled_provenance():
    pytest.importorskip("pydantic")
    from agentforge.agents import EventSink
    from agentforge.docker_adapter import NativeLocalAdapter
    from agentforge.local_transport import AttachedResult

    events = [{"turn": 1, "request": [1100, 1200, 0, 0, 0], "prompt_tokens": 9},
              {"terminal": "context_limit", "context": [1400, 1200, 300, 100, 1]}]
    observation = AttachedResult("EXITED", 20, b"", b"".join(
        native_diagnostics.PREFIX + json.dumps(event).encode() + b"\n" for event in events
    ), "", "COMPLETED", inference=dict.fromkeys(("received", "authorized", "forwarded", "completed"), 1),
        pipe_cleanup=dict.fromkeys(("stdin", "stdout", "stderr"), "closed"), upstream_state="SETTLED",
        upstream_finished=1)

    def observe(sample):
        return NativeLocalAdapter._observe_result(None, None, sample, EventSink(4096, lambda _: None))

    result = observe(observation)
    assert result.outcome == "IMPLEMENTATION_FAILURE" and result.resource_failure == "context_limit"
    assert result.usage.input_tokens == 9 and result.usage.output_tokens is None
    for sample in (replace(observation, upstream_state="UNCERTAIN"), replace(observation, upstream_finished=0),
                   replace(observation, pipe_cleanup={}), replace(observation, exit_code=21)):
        assert observe(sample).outcome == "INFRA_ERROR"


@pytest.mark.parametrize("reason", ["context_limit", "output_limit"])
def test_historical_native_resource_summary_has_no_invented_measurements(reason):
    summary = native_diagnostics.native_summary([{"turn": 1, "model_ms": 10}, {"terminal": reason}])
    assert summary["terminal"] == reason and "request_bytes_peak" not in summary
