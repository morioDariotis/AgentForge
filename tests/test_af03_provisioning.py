import ast
import json
import re
from pathlib import Path

import pytest


def test_dockerfile_provisioning_run_has_no_stray_patch_commands():
    dockerfile = Path(__file__).resolve().parents[1] / "deploy" / "af03-local.Dockerfile"
    logical_lines = re.sub(r"\\\r?\n[ \t]*", " ", dockerfile.read_text(encoding="utf-8")).splitlines()
    instruction, = [line.removeprefix("RUN ") for line in logical_lines
                    if line.startswith("RUN ") and "sha256sum" in line]
    assert not re.search(r"(?:^|&&|;|\|\|)\s*\+(?:\s|$)", instruction)
    assert 'version="$(opencode --version)"' in instruction
    assert 'help="$(opencode run --help)"' in instruction
    assert "sha256sum -c -" in instruction
    assert "for flag in --standalone --format --model;" in instruction


def test_helper_directory_and_files_have_distinct_final_modes():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "deploy" / "af03-local.Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.startswith("ARG PYTHON_BASE=scratch\nFROM ${PYTHON_BASE}\n")
    copy = dockerfile.index("COPY --chown=0:0 container_bridge.py")
    modes = dockerfile.index("RUN chmod 0444 /opt/agentforge/*.py && chmod 0555 /opt/agentforge")
    assert dockerfile.index("install -d") < copy < modes < dockerfile.index("USER 65532:65532")
    script = (root / "scripts" / "provision-af03-pinned.ps1").read_text(encoding="utf-8")
    assert script.index("AF03_HELPERS_READABLE") < script.index("runpy.run_path")
    assert "os.access(helpers, os.R_OK | os.X_OK)" in script


@pytest.mark.parametrize("defect", [
    None, "missing", "duplicate", "bad-info", "bad-entry", "model", "tools", "limits", "permissions", "endpoint",
])
def test_offline_verifier_parses_observed_opencode_documents(defect):
    script = Path(__file__).resolve().parents[1] / "scripts" / "provision-af03-pinned.ps1"
    embedded = script.read_text(encoding="utf-8").split("$check = @'\n", 1)[1].split("\n'@", 1)[0]
    function = next(node for node in ast.parse(embedded).body
                    if isinstance(node, ast.FunctionDef) and node.name == "verify_config")
    namespace = {"json": json}
    # Execute only the verifier function from the trusted, checked-in script.
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(script), "exec"), namespace)  # noqa: S102
    path = "/tmp/af03-config/.config/opencode/opencode.json"
    model = "qwen3.5:9b"
    permissions = [{"action": "*", "resource": "*", "effect": "deny"},
                   {"action": "edit", "resource": "result.txt", "effect": "allow"}]
    settings = {"baseURL": "http://127.0.0.1:12345/v1", "apiKey": "***", "encoding": "none"}
    selected = {"modelID": model, "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                "limit": {"context": 8192, "output": 1024}}
    info = {"model": {"providerID": "af-local", "model": model}, "permissions": permissions.copy(),
            "providers": {"af-local": {"package": "@opencode/ai/providers/openai-compatible",
                                       "settings": settings, "models": {model: selected}}}}
    document = {"type": "document", "path": path, "info": info}
    entries = [document, {"type": "directory", "path": str(Path(path).parent)}]
    if defect == "missing":
        document["path"] += ".other"
    elif defect == "duplicate":
        entries.append(document.copy())
    elif defect == "bad-info":
        document["info"] = []
    elif defect == "bad-entry":
        entries.append(None)
    elif defect == "model":
        info["model"]["model"] = "other"
    elif defect == "tools":
        selected["capabilities"]["tools"] = False
    elif defect == "limits":
        selected["limit"]["context"] = 4096
    elif defect == "permissions":
        info["permissions"].append({"action": "*", "resource": "*", "effect": "allow"})
    elif defect == "endpoint":
        settings["baseURL"] = "http://127.0.0.1:12346/v1"
    args = (json.dumps(entries), path, model, permissions)
    if defect is None:
        namespace["verify_config"](*args)
    else:
        with pytest.raises(ValueError):
            namespace["verify_config"](*args)
