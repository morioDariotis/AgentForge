"""Verify exact original unittest inventory in a child, with an independent parent check."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def test_original_m01_inventory():
    expected = runpy.run_path(str(HERE / "m01_blobs.py"))["EXPECTED"]
    result = subprocess.run(
        [sys.executable, "-IB", str(HERE / "original_m01.py"), str(ROOT)],
        cwd=ROOT, timeout=16, check=False, capture_output=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")[-1400:]
    assert not result.stderr, result.stderr[-400:]
    assert len(expected) == len(set(expected)) == 20
    assert json.loads(result.stdout) == {
        "collected": list(expected), "successes": list(expected), "run": 20,
        "skips": [], "failures": [], "errors": [], "xfails": [], "unexpected_successes": [],
    }
