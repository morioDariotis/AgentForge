import hashlib
import json
from importlib import import_module

import pytest

pytest.importorskip("pydantic")
package = import_module("agentforge.development_package")


def write_package(root, *, baseline="a" * 40, tasks=1, mutate=None):
    root.mkdir()
    files = {"ARCHITECTURE.md": b"Small deterministic Python components.",
             "ACCEPTANCE.md": b"Check all tasks and verify the cumulative result."}
    checks, definitions = {}, []
    for i in range(1, tasks + 1):
        name, path = f"T{i:02}", f"src/mod{i}.py"
        files[f"tasks/{name}.md"] = f"Implement the public constant for component {i}.".encode()
        check = {"id": "bytes", "kind": "file", "path": path, "text": f"VALUE = {i}\n"}
        checks[name] = {"gates": [check], "reads": [] if i == 1 else [f"src/mod{i - 1}.py"]}
        definitions.append({"id": name, "milestone": "DEV", "title": f"Component {i}", "objective": "Implement constant",
                            "spec": f"tasks/{name}.md", "acceptance": ["Exact contract"], "scope": [path],
                            "depends_on": [] if i == 1 else [f"T{i - 1:02}"],
                            "gates": [{"id": "bytes", "type": "file"}]})
    plan = {"schema_version": 1, "revision": 1, "milestones": [{"id": "DEV"}], "tasks": definitions}
    inventory = {"tasks": checks, "final": list(checks.values())[-1]["gates"]}
    if mutate:
        mutate(files, plan, inventory)
    files.update({"plan.json": json.dumps(plan).encode(), "gates.json": json.dumps(inventory).encode()})
    header = ("schema_version = 1\npackage_id = 'components'\nname = 'Component suite'\nversion = '1.0'\n"
              f"repository = 'source'\nbaseline = '{baseline}'\nintegration = 'local-result-branch'\n[files]\n")
    files["manifest.toml"] = (header + "".join(f'"{name}" = "{hashlib.sha256(data).hexdigest()}"\n'
                                               for name, data in files.items())).encode()
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def test_directory_package_loads_linear_chain_and_detects_changed_bytes(tmp_path):
    root = write_package(tmp_path / "package", tasks=5)
    loaded = package.load_package(root)
    assert loaded.order == ("T01", "T02", "T03", "T04", "T05")
    assert loaded.digest == package.load_package(root).digest
    (root / "tasks/T05.md").write_bytes(b"Changed")
    with pytest.raises(ValueError, match="SHA-256"):
        package.load_package(root)


@pytest.mark.parametrize(("mutate", "message"), [
    (lambda _, p, g: p["tasks"][1].update(depends_on=[]), "linear"),
    (lambda _, p, g: p["tasks"][0].update(scope=["../escaped.py"]), "Unsafe"),
    (lambda f, p, g: f.update({"ARCHITECTURE.md": b"x" * 2049}), "2048"),
    (lambda _, p, g: g["tasks"]["T01"]["gates"][0].update(kind="shell"), "tag"),
    (lambda f, p, g: f.update({"tasks/t01.md": b"collision"}), "Case-colliding"),
])
def test_package_rejects_unsupported_input(tmp_path, mutate, message):
    with pytest.raises(ValueError, match=message):
        package.load_package(write_package(tmp_path / "invalid", tasks=2, mutate=mutate))


def test_review_provenance_preserves_historical_payload():
    runtime = import_module("agentforge.runtime")
    previous = {"reviewer": "Operator", "reference": "recorded"}
    assert runtime.Review.model_validate(previous).model_dump() == previous
    with pytest.raises(ValueError, match="parent authorization"):
        runtime.Review(**previous, source="machine-verification")
    derived = runtime.Review(**previous, source="machine-verification", parent_authorization="a" * 64)
    assert runtime.Review.model_validate_json(derived.model_dump_json()) == derived
