"""Load the immutable original test bytes under their original module identities."""

import base64
import hashlib
import json
import runpy
import sys
import types
import unittest
from pathlib import Path


class Inventory(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.successes = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.successes.append(test.id())


def run(root):
    blobs = runpy.run_path(str(Path(__file__).with_name("m01_blobs.py")))["ORIGINAL"]
    sys.path.insert(0, str(root))
    tests = []
    for path, (digest, encoded) in sorted(blobs.items()):
        data = base64.b64decode(encoded, validate=True)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Original test digest differs for {path}")
        file = root / path
        module = types.ModuleType(file.stem)
        module.__file__ = str(file)
        sys.modules[module.__name__] = module
        exec(compile(data, str(file), "exec"), module.__dict__)  # noqa: S102 - hash-checked test bytes in the verifier child
        for case in unittest.defaultTestLoader.loadTestsFromModule(module):
            tests.extend(case)
    collected = sorted(test.id() for test in tests)
    result = unittest.TestSuite(tests).run(Inventory())
    return {
        "collected": collected, "successes": sorted(result.successes), "run": result.testsRun,
        "skips": [test.id() for test, _ in result.skipped],
        "failures": [test.id() for test, _ in result.failures],
        "errors": [test.id() for test, _ in result.errors],
        "xfails": [test.id() for test, _ in result.expectedFailures],
        "unexpected_successes": [test.id() for test in result.unexpectedSuccesses],
    }


if __name__ == "__main__":
    print(json.dumps(run(Path(sys.argv[1]))))
