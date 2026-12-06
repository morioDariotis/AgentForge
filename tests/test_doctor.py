import json

import pytest

from agentforge import cli


@pytest.mark.parametrize(
    ("python_version", "supported", "exit_code"),
    [((3, 11, 15), False, 1), ((3, 12, 0), True, 0)],
)
def test_doctor_reports_python_and_path_discovery(
    monkeypatch, capsys, tmp_path, python_version, supported, exit_code
):
    git_path = str(tmp_path / "git.exe")
    monkeypatch.setattr(cli.shutil, "which", {"git": git_path}.get)
    version = ".".join(map(str, python_version))
    with monkeypatch.context() as patch:
        patch.setattr(cli.sys, "version_info", python_version)
        patch.setattr(cli.sys, "version", f"{version} (test)")
        result = cli.main(["doctor"])

    assert result == exit_code
    report = json.loads(capsys.readouterr().out)
    assert report["python"] == version
    assert report["python_supported"] is supported
    assert report["mode"] == "BOOTSTRAP_READ_ONLY"
    assert report["executables"] == {
        "git": git_path,
        "uv": None,
        "opencode": None,
        "codex": None,
        "ollama": None,
        "gh": None,
    }
