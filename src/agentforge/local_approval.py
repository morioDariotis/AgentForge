"""Exact and single-use desktop approval for a disposable local smoke."""

import hmac
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from .docker_backend import IMAGE_ID, RUN_ID, DockerBoundaryError
from .gate_spec import TrustedModel, fingerprint
from .local_model_identity import LocalIdentity

RunId = Annotated[str, Field(pattern=RUN_ID.pattern, min_length=32, max_length=32)]
ImageId = Annotated[str, Field(pattern=IMAGE_ID.pattern, min_length=71, max_length=71)]
GitSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class LocalPreparation(TrustedModel):
    run_id: RunId
    baseline: GitSha
    image: ImageId
    opencode_version: Annotated[str, Field(min_length=1, max_length=80)]
    toolchain_digest: Digest
    model: LocalIdentity
    prompt: Annotated[str, Field(min_length=1, max_length=4096)]
    context_digest: Digest
    policy_digest: Digest = "0" * 64
    scope: Literal["result.txt"] = "result.txt"
    timeout: Annotated[int, Field(gt=0, le=300)]
    output_bytes: Annotated[int, Field(gt=0, le=65_536)]
    expires: datetime


def consume(root: Path, prepared: LocalPreparation, approval: str, *, now: datetime | None = None) -> Path:
    """Reserve a trusted run ID before launch, including when execution later crashes."""
    return reserve_approval(root, prepared.run_id, fingerprint(prepared), prepared.expires, approval, now=now)


def reserve_approval(root: Path, run_id: str, digest: str, expires: datetime, approval: str, *,
                     now: datetime | None = None) -> Path:
    if not RUN_ID.fullmatch(run_id):
        raise DockerBoundaryError("Invalid owned run identifier")
    now = datetime.now(UTC) if now is None else now
    if expires.utcoffset() is None or not now < expires <= now + timedelta(hours=1):
        raise DockerBoundaryError("The exact local approval is expired or has an invalid expiry")
    if len(approval) != 64 or not approval.isascii() or not hmac.compare_digest(digest, approval):
        raise DockerBoundaryError("Approval does not match the exact prepared local attempt")
    record = root / (run_id + ".consumed")
    try:
        with record.open("x", encoding="ascii") as stream:
            stream.write(digest + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise DockerBoundaryError("Local approval was already consumed") from exc
    return record
