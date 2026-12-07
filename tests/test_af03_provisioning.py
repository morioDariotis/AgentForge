import re
from pathlib import Path


def test_dockerfile_provisioning_run_has_no_stray_patch_commands():
    dockerfile = Path(__file__).resolve().parents[1] / "deploy" / "af03-local.Dockerfile"
    logical_lines = re.sub(r"\\\r?\n[ \t]*", " ", dockerfile.read_text(encoding="utf-8")).splitlines()
    instruction, = [line.removeprefix("RUN ") for line in logical_lines if line.startswith("RUN ")]
    assert not re.search(r"(?:^|&&|;|\|\|)\s*\+(?:\s|$)", instruction)
    assert 'version="$(opencode --version)"' in instruction
    assert 'help="$(opencode run --help)"' in instruction
    assert "sha256sum -c -" in instruction
    assert "for flag in --standalone --format --model;" in instruction
