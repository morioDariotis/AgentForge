"""The trusted pytest process never imports candidate modules."""

import subprocess
import sys


def check(source, expected):
    command = "import sys; sys.path.insert(0, '/workspace/src'); " + source
    result = subprocess.run([sys.executable, "-IB", "-c", command], check=False, capture_output=True, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (0, expected, b"")


def test_records():
    check("from records import Record; r=Record('North', 2); print(r.name, r.count)", b"North 2\n")


def test_validation():
    check("from validation import make_record; print(make_record(' North ', 2).name)", b"North\n")
    check("from validation import make_record\ntry: make_record(' ', 0)\nexcept ValueError: print('rejected')",
          b"rejected\n")


def test_metrics():
    check("from metrics import totals; from records import Record; print(totals([Record('North', 2), Record('North', 3)])['North'])", b"5\n")


def test_report():
    check("from report import render; print(render({'West': 4, 'North': 2}), end='')", b"North: 2\nWest: 4\n")


def test_api():
    check("from api import build_report; print(build_report([(' West ', 2), ('North', 4), ('West', 3)]), end='')",
          b"North: 4\nWest: 5\n")
