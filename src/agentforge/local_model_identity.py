"""Trusted host-side metadata for an exact local Ollama model."""

import http.client
import json
import re

from .gate_spec import TrustedModel
from .ollama_relay import RelayError
from .providers import loopback

MODEL_RESPONSE_LIMIT = 1024 * 1024
SHA = re.compile(r"(?:sha256:)?([0-9a-f]{64})")


class LocalIdentity(TrustedModel):
    endpoint: str
    version: str
    model: str
    digest: str
    size: int
    context_length: int


def _read_metadata(host: str, port: int, path: str, model: str | None = None) -> dict:
    connection = http.client.HTTPConnection(host, port, timeout=3)
    try:
        if model is None:
            connection.request("GET", path)
        else:
            connection.request("POST", path, json.dumps({"model": model}), {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            body = response.read(MODEL_RESPONSE_LIMIT + 1)
            if response.status != 200 or len(body) > MODEL_RESPONSE_LIMIT:
                raise RelayError("Ollama model identity metadata unavailable")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise RelayError("Invalid Ollama model identity metadata")
        return payload
    except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise RelayError("Ollama model identity metadata unavailable") from exc
    finally:
        connection.close()


def observe_identity(endpoint: str, model: str) -> LocalIdentity:
    """Resolve inventory, GGUF metadata and capabilities through the trusted local daemon."""
    host, port = loopback(endpoint)
    version = _read_metadata(host, port, "/api/version").get("version")
    inventory = _read_metadata(host, port, "/api/tags").get("models")
    if not isinstance(version, str) or not version or not isinstance(inventory, list):
        raise RelayError("Incomplete Ollama version or model inventory")
    rows = [row for row in inventory if isinstance(row, dict) and row.get("name") == model]
    if len(rows) != 1:
        raise RelayError("Exact model is absent or ambiguous in local inventory")
    row = rows[0]
    digest = SHA.fullmatch(str(row.get("digest", "")))
    size = row.get("size")
    if not digest or type(size) is not int or size <= 0:
        raise RelayError("Local model digest or size unavailable")
    metadata = _read_metadata(host, port, "/api/show", model)
    for source in (row, metadata):
        if source.get("remote_host") or source.get("remote_model") or source.get("cloud"):
            raise RelayError("Remote-backed Ollama models are prohibited")
        if not isinstance(source.get("details"), dict) or source["details"].get("format") != "gguf":
            raise RelayError("Local GGUF metadata unavailable")
    capabilities = metadata.get("capabilities")
    model_info = metadata.get("model_info")
    if not isinstance(capabilities, list) or not {"completion", "tools"}.issubset(
        item for item in capabilities if isinstance(item, str)
    ) or not isinstance(model_info, dict):
        raise RelayError("Local completion and tool metadata unavailable")
    architecture = model_info.get("general.architecture")
    context = model_info.get(f"{architecture}.context_length")
    if not isinstance(architecture, str) or not architecture or type(context) is not int or context < 4096:
        raise RelayError("Local model context metadata unavailable")
    return LocalIdentity(
        endpoint=endpoint, version=version, model=model, digest=digest[1], size=size, context_length=context,
    )
