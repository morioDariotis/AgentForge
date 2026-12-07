import re
from pathlib import Path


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
