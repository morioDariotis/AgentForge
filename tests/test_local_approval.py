from datetime import UTC, datetime, timedelta
from importlib import import_module

import pytest

pytest.importorskip("pydantic")
approval = import_module("agentforge.local_approval")


def test_approval_is_exact_expiring_and_single_use(tmp_path):
    now = datetime.now(UTC)
    prepared = approval.LocalPreparation(
        run_id="a" * 32, baseline="b" * 40, image="sha256:" + "c" * 64, opencode_version="fixture",
        toolchain_digest="d" * 64, model=approval.LocalIdentity(
            endpoint="http://127.0.0.1:11434", model="fixture", version="fixture",
            digest="e" * 64, size=1, context_length=4096,
        ),
        prompt="Write one file.", context_digest="f" * 64, timeout=30, output_bytes=4096,
        expires=now + timedelta(seconds=60),
    )
    digest = approval.fingerprint(prepared)
    with pytest.raises(approval.DockerBoundaryError, match="exact"):
        approval.consume(tmp_path, prepared.model_copy(update={"prompt": "Different."}), digest, now=now)
    with pytest.raises(approval.DockerBoundaryError, match="expired"):
        approval.consume(tmp_path, prepared, digest, now=now + timedelta(seconds=60))
    assert not list(tmp_path.iterdir())
    assert approval.consume(tmp_path, prepared, digest, now=now).read_text().strip() == digest
    with pytest.raises(approval.DockerBoundaryError, match="consumed"):
        approval.consume(tmp_path, prepared, digest, now=now)
