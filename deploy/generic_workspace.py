"""Materialize an approved projection and export only after writer removal."""

import json
import os
import sys
from pathlib import Path

from run_opencode import run
from workspace_bundle import MAX_BUNDLE, decode, export_tree, paths_checked

ROOT = Path("/workspace")


def main() -> int:
    if sys.argv[1:] == ["export"]:
        sys.stdout.buffer.write(export_tree(ROOT))
        return 0
    model, context = sys.argv[1:]
    # Read the one seed line unbuffered. The attached relay uses this same
    # descriptor afterward and must not lose frames to Python read-ahead.
    with os.fdopen(os.dup(0), "rb", buffering=0) as seed:
        payload = seed.readline(MAX_BUNDLE + 2)
    if not payload.endswith(b"\n") or any(ROOT.iterdir()):
        raise ValueError("Invalid workspace seed or nonempty owned volume")
    if len(payload) > MAX_BUNDLE + 1:
        raise ValueError("Workspace seed exceeds the byte bound")
    envelope = json.loads(payload)
    if (not isinstance(envelope, dict) or set(envelope) != {"files", "prompt", "writes"}
            or not isinstance(envelope["prompt"], str) or not isinstance(envelope["writes"], list)):
        raise ValueError("Malformed workspace seed")
    approved = envelope["writes"]
    paths_checked(approved)
    files = decode(json.dumps(envelope["files"]).encode("ascii"))
    paths_checked(set(files) | set(approved))
    for name in sorted(set(files) | set(approved)):
        target = ROOT / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name in files:
            with target.open("xb") as stream:
                stream.write(files[name])
            target.chmod(0o644)
    return run(model, envelope["prompt"], context, read_paths=tuple(sorted(set(files) | set(approved))),
               write_paths=tuple(approved))


if __name__ == "__main__":
    sys.exit(main())
