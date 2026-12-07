import io
import subprocess
import tarfile
from importlib import import_module

import pytest

pytest.importorskip("pydantic")
smoke = import_module("agentforge.agent_smoke")


@pytest.mark.parametrize(("payload", "outcome"), [(b"verified", "PASS"), (b"incorrect", "FAIL")])
def test_stopped_export_runs_existing_af02_file_gate(tmp_path, payload, outcome):
    source = tmp_path / "source"
    source.mkdir()
    git = ["git", "-C", str(source)]
    subprocess.run([*git, "init", "-b", "fixture"], capture_output=True, check=True, timeout=10)
    subprocess.run(
        [*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Fixture"],
        capture_output=True, check=True, timeout=10,
    )
    baseline = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=10).strip()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as package:
        entry = tarfile.TarInfo("result.txt")
        entry.size = len(payload)
        package.addfile(entry, io.BytesIO(payload))
    with pytest.raises(smoke.GateError, match="reconciled"):
        smoke.verify_stopped_export(
            tmp_path, source, baseline, "fixture", smoke.ProcessResult("TIMEOUT"), archive.getvalue(),
        )
    assert not (tmp_path / "trees").exists()
    result = smoke.verify_stopped_export(
        tmp_path, source, baseline, "fixture",
        smoke.ProcessResult("EXITED", 0, process_state="COMPLETED"), archive.getvalue(),
    )
    assert result["gate"] == outcome and result["candidate"] != baseline
    assert not smoke.runtime.RuntimeStore(tmp_path / "state.sqlite").view().is_accepted("T")
