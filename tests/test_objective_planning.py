import json
from importlib import import_module
from types import SimpleNamespace

import pytest

pytest.importorskip("pydantic")
planning = import_module("agentforge.objective_planning")
index = import_module("agentforge.context_index")


def test_context_candidates_rank_symbols_and_exclude_sensitive_or_binary_files():
    snapshot = SimpleNamespace(files={
        "qm/sim/scoring.py": b"from math import floor\ndef score_goal(points): return floor(points)\n",
        "docs/history.md": b"Unrelated notes\n",
        ".env": b"SCORING=secret\n",
        "opencode.json": b'{"value":"scoring"}',
        "src/binary.py": b"\x00scoring",
        "tests/test_scoring.py": b"def test_goal(): pass\nclass TestGoal:\n    def test_limit(self): pass\n",
    })
    rows = planning.context_candidates(snapshot, "score goal scoring")
    assert rows[0][1] == "qm/sim/scoring.py"
    assert rows[0][2] == ("floor", "score_goal")
    assert not {".env", "opencode.json", "src/binary.py"} & {row[1] for row in rows}
    assert planning.test_inventory(snapshot) == (("tests/test_scoring.py", ("test_goal", "TestGoal::test_limit")),)


def test_indexer_result_only_exposes_symbols_from_exact_projection():
    data = {"index": {"files_indexed": 2, "nodes": 5, "edges": 4},
            "search": {"cols": ["qn", "label", "file", "lines", "rank"],
                       "rows": [["project.scoring.score", "Function", "scoring.py", "1-4", -2],
                                ["project.other.leak", "Function", "../other.py", "1", -1]]}}
    rows, metrics = index.parse_search(json.dumps(data), {"scoring.py": b"code"})
    assert rows == [("project.scoring.score", "Function", "scoring.py", "1-4")]
    assert metrics["edges"] == 4
    data["search"]["cols"] = ["unexpected"]
    with pytest.raises(ValueError, match="unsupported"):
        index.parse_search(json.dumps(data), {})


def test_verification_draft_cannot_supply_traversal_or_duplicate_fixture():
    verification = planning.VerificationDraft.model_validate_json(json.dumps({
        "task_gates": [[{"id": "bytes", "kind": "file", "path": "app.py", "text": "pass\n"}]],
        "final": [{"id": "bytes", "kind": "file", "path": "app.py", "text": "pass\n"}],
        "fixtures": [{"path": "verification/../app.py", "contents": "pass\n"}],
    }))
    with pytest.raises(ValueError, match="Fixtures"):
        verification.materials(SimpleNamespace(tasks=[SimpleNamespace(id="T01", reads=())]))
