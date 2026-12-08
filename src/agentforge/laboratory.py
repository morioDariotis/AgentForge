"""Local experiments with explicit text-only inference authorization."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Annotated
from uuid import uuid4

from pydantic import Field

from .agent_smoke import fake_smoke
from .diagnostics import read_record, safe_text
from .docker_backend import RUN_ID, DockerBackend
from .gate_engine import redact
from .gate_spec import GateError, TrustedModel, fingerprint
from .local_model_identity import LocalIdentity, observe_identity
from .ollama_relay import CHAT_PATH, RelayError, relay_chat
from .providers import probe_ollama
from .repository import _directory

ENDPOINT = "http://127.0.0.1:11434"
PROMPT_BYTES = 4096
OUTPUT_BYTES = 32_768
TIMEOUT = 45
TOKENS = 512


def desktop_state() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "state")) / "AgentForge" / "desktop"


class ChatPreview(TrustedModel):
    id: str
    identity: LocalIdentity
    prompt: str
    expires: datetime
    tokens: Annotated[int, Field(ge=1, le=4096)] = TOKENS
    timeout: Annotated[int, Field(ge=1, le=300)] = TIMEOUT


def model_connection(approved: bool):
    return probe_ollama(ENDPOINT, approved=approved)


def _text_chat(preview, cancel):
    body = json.dumps({"model": preview.identity.model, "messages": [{"role": "user", "content": preview.prompt}],
                       "max_tokens": preview.tokens, "stream": False}).encode()
    data = bytearray()

    def handle(kind):
        if kind != "application/json":
            raise RelayError("The playground requires a bounded non-streaming response")

    def append(block):
        if len(data) + len(block) > OUTPUT_BYTES:
            raise RelayError("Playground response exceeds its byte limit")
        data.extend(block)

    relay_chat(ENDPOINT, preview.identity.model, "POST", CHAT_PATH, body,
               timeout=preview.timeout, cancel=cancel, start=handle, write=append)
    row = json.loads(data)
    if not isinstance(row, dict) or row.get("model") != preview.identity.model:
        raise RelayError("Playground response model differs from approval")
    choice, = row["choices"]
    message = choice["message"]
    content = message.get("content")
    if message.get("tool_calls") or message.get("role") != "assistant" or (
        content is not None and not isinstance(content, str)
    ):
        raise RelayError("The playground accepts assistant text only")
    usage = row.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    finish = choice.get("finish_reason")
    counts = {field: _usage(usage.get(key)) for field, key in (("input", "prompt_tokens"), ("output", "completion_tokens"))}
    return content or "", counts, finish if finish in ("stop", "length", "content_filter") else None


def _usage(value):
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


class Laboratory:
    def __init__(self, directory: Path, *, identify=observe_identity, chat=_text_chat, smoke=fake_smoke):
        self.directory, self.identify, self.chat, self.smoke = directory, identify, chat, smoke

    def preview(self, model: str, prompt: str, *, tokens=TOKENS, timeout=TIMEOUT) -> ChatPreview:
        if not prompt.strip() or len(prompt.encode()) > PROMPT_BYTES or redact(prompt) != prompt:
            raise GateError("Enter bounded standalone text without credentials")
        identity = self.identify(ENDPOINT, model)
        if (identity.endpoint, identity.model) != (ENDPOINT, model):
            raise GateError("Exact local model inventory is required")
        return ChatPreview(id=uuid4().hex, identity=identity, prompt=prompt, tokens=tokens, timeout=timeout,
                           expires=datetime.now(UTC) + timedelta(minutes=5))

    def _record(self, identifier, kind, execute):
        if not RUN_ID.fullmatch(identifier):
            raise GateError("Invalid experiment identifier")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = _directory(self.directory) / (identifier + ".json")
        row = {"id": identifier, "kind": kind, "started": datetime.now(UTC).isoformat(),
               "outcome": "interrupted_or_active"}
        try:
            with target.open("x", encoding="utf-8") as file:
                json.dump(row, file)
                file.flush()
                os.fsync(file.fileno())
        except FileExistsError as exc:
            raise GateError("Experiment approval has already been consumed") from exc
        begin = monotonic()
        try:
            report, response = execute()
        except (ValueError, KeyError, TypeError, OSError, RecursionError) as exc:
            report, response = {"outcome": "blocked", "category": "infrastructure",
                                "detail": safe_text(str(exc)) or type(exc).__name__}, None
        row.update(report, duration=round(monotonic() - begin, 3))
        DockerBackend._store(target, row)
        return row, response

    def run(self, preview: ChatPreview, approval: str, cancel: Event):
        if (approval != fingerprint(preview) or preview.expires <= datetime.now(UTC)
                or preview.identity.endpoint != ENDPOINT or not 1 <= len(preview.prompt.encode()) <= PROMPT_BYTES
                or redact(preview.prompt) != preview.prompt):
            raise GateError("A fresh exact playground approval is required")

        def execute():
            report = {"model": preview.identity.model, "approval": approval, "token_budget": preview.tokens,
                      "timeout_seconds": preview.timeout}
            try:
                if cancel.is_set():
                    return {**report, "outcome": "cancelled"}, None
                if self.identify(ENDPOINT, preview.identity.model) != preview.identity:
                    return {**report, "outcome": "blocked", "detail": "The approved local model changed."}, None
                text, usage, *finish_reason = self.chat(preview, cancel)
                if cancel.is_set():
                    return {**report, "outcome": "cancelled"}, None
                if len(text.encode()) > OUTPUT_BYTES:
                    raise RelayError("Playground response exceeds its byte limit")
                finish = finish_reason[0] if finish_reason else None
                finish = finish if finish in ("stop", "length", "content_filter") else None
                outcome = "truncated" if finish == "length" else "completed" if text.strip() else "empty"
                if finish == "content_filter":
                    outcome, text = "provider_failure", ""
                report.update(outcome=outcome, finish_reason=finish,
                              usage={field: _usage(usage.get(field)) for field in ("input", "output")})
                return report, redact(text) if text else None
            except (ValueError, KeyError, TypeError, OSError, RecursionError, AttributeError) as exc:
                outcome = "cancelled" if cancel.is_set() else "provider_failure"
                return {**report, "outcome": outcome, "detail": safe_text(str(exc)) or type(exc).__name__}, None

        return self._record(preview.id, "playground", execute)

    def agent_smoke(self):
        def execute():
            results = self.smoke()
            return {"outcome": "completed", "provider": "fake", "usage": None,
                    "gate_outcomes": results["gate_outcomes"]}, None

        return self._record(uuid4().hex, "agent_smoke", execute)[0]

    def history(self):
        if not self.directory.exists():
            return []
        directory = _directory(self.directory)
        records = [read_record(path) for path in directory.glob("*.json") if RUN_ID.fullmatch(path.stem)]
        return sorted(records, key=lambda row: row["started"], reverse=True)[:100]
