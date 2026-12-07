"""Validate exported fixture bytes before trusted candidate integration."""

import io
import tarfile

from .docker_backend import DockerBoundaryError

FIXTURE_PATH = "result.txt"
MAX_FIXTURE_BYTES = 1024
MAX_ARCHIVE_BYTES = 32_768


def fixture_export(archive: bytes) -> bytes:
    """Read the exact one-file fixture export without extracting to the host."""
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise DockerBoundaryError("Fixture export exceeds the archive limit")
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as package:
            member = package.next()
            if (
                member is None or member.name != FIXTURE_PATH or member.type != tarfile.REGTYPE
                or member.pax_headers or member.mode & 0o7111
                or not 0 <= member.size <= MAX_FIXTURE_BYTES
            ):
                raise DockerBoundaryError("Fixture export contains an invalid path, mode, type or size")
            source = package.extractfile(member)
            if source is None:
                raise DockerBoundaryError("Fixture export lacks file bytes")
            with source:
                result = source.read(MAX_FIXTURE_BYTES + 1)
            if len(result) != member.size or package.next() is not None:
                raise DockerBoundaryError("Fixture export does not match the single-file scope")
            return result
    except (tarfile.TarError, OSError) as exc:
        raise DockerBoundaryError("Fixture export is unreadable") from exc
