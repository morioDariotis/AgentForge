"""Host-only OpenAI-compatible routing and a shared, pessimistic request budget."""

import json
import re
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field, model_validator

from .gate_spec import GateError, TrustedModel, fingerprint
from .local_model_identity import LocalIdentity
from .ollama_relay import (
    RelayError,
    exchange_chat,
    relay_chat,
    validate_request,
)

PaidRole = Literal["architect", "implementation", "repair", "escalation"]
Count = Annotated[int, Field(ge=1, le=100_000_000)]
Money = Annotated[int, Field(ge=0, le=1_000_000_000)]
LOCAL_ENDPOINT = "http://127.0.0.1:11434"


class SpendLimit(TrustedModel):
    micros: Money
    tokens: Count
    requests: Annotated[int, Field(ge=1, le=1000)]
    seconds: Annotated[int, Field(ge=60, le=86_400)]


class PaidModel(TrustedModel):
    role: PaidRole
    model: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$")]
    input_ceiling: Annotated[int, Field(ge=1024, le=2_000_000)]
    output_ceiling: Annotated[int, Field(ge=1, le=4096)]
    input_micros_per_million: Money
    output_micros_per_million: Money
    token_field: Literal["max_tokens", "max_completion_tokens"] = "max_completion_tokens"
    protocol: Literal["deepseek-flash-non-thinking"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def alias(self):
        return "af-cloud-" + self.role


class InferencePolicy(TrustedModel):
    mode: Literal["LOCAL", "HYBRID", "CLOUD"]
    budget: SpendLimit
    endpoint: str | None = None
    paid: Annotated[tuple[PaidModel, ...], Field(max_length=4)] = ()

    @model_validator(mode="after")
    def check_routes(self):
        roles = {model.role for model in self.paid}
        required, optional = {
            "LOCAL": (set(), set()),
            "HYBRID": ({"escalation"}, {"architect"}),
            "CLOUD": ({"architect", "implementation"}, {"repair"}),
        }[self.mode]
        if len(roles) != len(self.paid) or not required <= roles <= required | optional:
            raise ValueError("Cloud role assignments do not match the execution profile")
        if bool(self.paid) != bool(self.endpoint):
            raise ValueError("Paid roles require one explicit HTTPS endpoint")
        if self.endpoint:
            host, port, path = endpoint_parts(self.endpoint)
            for model in self.paid:
                if model.protocol:
                    if ((host, port, path) != ("api.deepseek.com", 443, "/chat/completions")
                            or model.model != "deepseek-flash" or model.token_field != "max_tokens"):
                        raise ValueError("The DeepSeek Flash profile requires the official endpoint, deepseek-flash and max_tokens")
                elif host == "api.deepseek.com":
                    raise ValueError("Official DeepSeek routes require the explicit Flash non-thinking protocol")
        return self

    def model(self, role):
        return next((model for model in self.paid if model.role == role), None)

    def route_identity(self, role):
        model = self.model(role)
        if model is None:
            raise GateError("No cloud route was approved for this role")
        return LocalIdentity(endpoint=LOCAL_ENDPOINT, model=model.alias, version="openai-compatible",
                             digest=fingerprint(self), size=0, context_length=model.input_ceiling)


class InferenceReport(TrustedModel):
    ledger: str
    budget: SpendLimit
    denied: bool
    remaining_seconds: int
    provider_billed_micros: None
    requests: list[dict]


def endpoint_parts(endpoint):
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9_.-]+)*/?", endpoint):
        raise ValueError("Enter an HTTPS API base URL without credentials, parameters or fragments")
    url = urlsplit(endpoint)
    if not url.hostname or any(part in (".", "..") for part in url.path.split("/")):
        raise ValueError("Invalid cloud API base URL")
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError("Invalid cloud API port")
    return url.hostname, url.port or 443, url.path.rstrip("/") + "/chat/completions"


def _price(model, inputs, outputs):
    if model is None:
        return 0
    return (inputs * model.input_micros_per_million + outputs * model.output_micros_per_million + 999_999) // 1_000_000


class BudgetLedger:
    """Keep unknown and unsettled requests charged at their complete reservation."""

    def __init__(self, budget):
        self.budget = budget
        self.id = uuid4().hex
        self.deadline = monotonic() + budget.seconds
        self.lock = Lock()
        self.rows = []
        self.failed = False
        self.denied = False
        self.persist = None
        self.journal = None

    def remaining(self):
        return max(0, self.deadline - monotonic())

    def reserve(self, role, model, input_limit, output_limit):
        micros, tokens = _price(model, input_limit, output_limit), input_limit + output_limit
        with self.lock:
            if (self.failed or not self.remaining() or len(self.rows) >= self.budget.requests
                    or sum(row["charged_micros"] for row in self.rows) + micros > self.budget.micros
                    or sum(row["charged_tokens"] for row in self.rows) + tokens > self.budget.tokens):
                self.denied = True
                self._save()
                raise RelayError("Shared inference budget cannot cover the next request")
            row = {"role": role, "model": model.model if model else None, "input_limit": input_limit,
                   "output_limit": output_limit, "charged_micros": micros, "charged_tokens": tokens,
                   "input_tokens": None, "output_tokens": None, "estimated_micros": None,
                   "state": "reserved"}
            self.rows.append(row)
            self._save()
            return row

    def settle(self, row, model, usage):
        with self.lock:
            if usage is None:
                row["state"] = "usage_unknown"
            else:
                inputs, outputs = usage
                row.update(input_tokens=inputs, output_tokens=outputs, estimated_micros=_price(model, inputs, outputs))
                if inputs > row["input_limit"] or outputs > row["output_limit"]:
                    row.update(state="provider_bound_exceeded", charged_tokens=inputs + outputs,
                               charged_micros=_price(model, inputs, outputs))
                    self.failed = True
                    self._save()
                    raise RelayError("Provider exceeded the approved token bound; further requests disabled")
                row.update(state="reported", charged_tokens=inputs + outputs, charged_micros=_price(model, inputs, outputs))
            self._save()

    def _save(self):
        for sink in (self.journal, self.persist):
            if sink is None:
                continue
            try:
                sink(self._summary())
            except BaseException:
                self.failed = True
                raise

    def attach(self, persist):
        with self.lock:
            if self.persist:
                raise GateError("The workflow budget is already attached to an execution session")
            self.persist = persist
            self._save()

    def retain_planning(self, journal):
        with self.lock:
            if self.journal is None:
                self.journal = journal
                self._save()

    def summary(self):
        with self.lock:
            return self._summary()

    def _summary(self):
        return {"ledger": self.id, "budget": self.budget.model_dump(mode="json"), "denied": self.denied,
                "remaining_seconds": int(self.remaining()), "provider_billed_micros": None,
                "requests": [dict(row) for row in self.rows]}


def _usage(data, kind, expected, alias=None, *, non_thinking=False):
    """Read usage and normalize only the model name in an approved cloud response."""
    if kind == "application/json":
        rows = [json.loads(data)]
    else:
        chunks = [line.removeprefix(b"data:").strip() for line in data.splitlines() if line.startswith(b"data:")]
        if alias and (not chunks or chunks[-1] != b"[DONE]" or b"[DONE]" in chunks[:-1]):
            raise RelayError("Cloud stream ended without a unique completion marker")
        rows = [json.loads(chunk) for chunk in chunks if chunk != b"[DONE]"]
    counts = None
    for row in rows:
        if not isinstance(row, dict):
            raise RelayError("Malformed provider response")
        if alias:
            if row.get("model") != expected or "error" in row:
                raise RelayError("Response did not identify the approved cloud model")
            row["model"] = alias
            if non_thinking and any(
                choice.get(key, {}).get("reasoning_content")
                for choice in row.get("choices", []) for key in ("message", "delta")
            ):
                raise RelayError("DeepSeek returned thinking content under a non-thinking approval")
        usage = row.get("usage")
        if usage is not None:
            if counts is not None or not isinstance(usage, dict):
                raise RelayError("Invalid provider usage record")
            counts = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if any(type(n) is not int or not 0 <= n <= 100_000_000 for n in counts):
                raise RelayError("Invalid provider token counts")
            if usage.get("total_tokens", sum(counts)) != sum(counts):
                raise RelayError("Inconsistent provider token totals")
    if not alias:
        return counts, data
    if not rows:
        raise RelayError("Cloud provider returned no completion")
    encoded = [json.dumps(row, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode() for row in rows]
    return counts, (encoded[0] if kind == "application/json" else
                    b"".join(b"data: " + row + b"\n\n" for row in encoded) + b"data: [DONE]\n\n")


class InferenceSession:
    """The host owns the credential and route. The container only sees an alias."""

    def __init__(self, policy, key, *, send_cloud=exchange_chat, send_local=relay_chat):
        if policy.paid and (not re.fullmatch(r"[!-~]{1,2048}", key or "")):
            raise GateError("Enter the dedicated cloud API credential in the host password field")
        self.policy, self._key = policy, key
        self.ledger = BudgetLedger(policy.budget)
        self._send_cloud, self._send_local = send_cloud, send_local
        self.source = None
        self._architect_requests = set()

    def bind(self, source, baseline):
        binding = (source, baseline)
        with self.ledger.lock:
            if self.source is not None and self.source != binding:
                raise GateError("Start a separate budget for a different source snapshot")
            self.source = binding

    def authorize_architect(self, identifier):
        with self.ledger.lock:
            if identifier in self._architect_requests or len(self._architect_requests) >= self.policy.budget.requests:
                raise GateError("This architect approval is consumed or the workflow request limit is reached")
            self._architect_requests.add(identifier)

    def exchange(self, identity, role, endpoint, model, method, path, body, *,
                 timeout, cancel, start, write, **transport):
        paid = next((route for route in self.policy.paid if route.alias == model), None)
        if endpoint != LOCAL_ENDPOINT or model != identity.model:
            raise RelayError("Inference route differs from the authorized model")
        if paid and self.policy.route_identity(paid.role) != identity:
            raise RelayError("Cloud model or policy differs from approval")
        if cancel.is_set() or min(timeout, self.ledger.remaining()) <= 0:
            raise RelayError("Inference was cancelled or the shared time limit elapsed")
        body = validate_request(method, path, body, model)
        payload = json.loads(body)
        output_limit = paid.output_ceiling if paid else 4096
        for field in ("max_tokens", "max_completion_tokens"):
            output_limit = min(output_limit, payload.pop(field, output_limit))
        input_limit = paid.input_ceiling if paid else max(1024, identity.context_length)
        if paid:
            payload["model"] = paid.model
            payload[paid.token_field] = output_limit
            for message in payload["messages"]:
                message.pop("reasoning_content", None)
            if paid.protocol:
                tools = payload.get("tools", [])
                if not isinstance(tools, list) or any(
                    not isinstance(tool, dict) or tool.get("type") != "function" or set(tool) != {"type", "function"}
                    for tool in tools
                ):
                    raise RelayError("The DeepSeek profile permits client function tools only")
                payload["thinking"] = {"type": "disabled"}
            if payload.get("stream"):
                payload["stream_options"] = {"include_usage": True}
            else:
                payload.pop("stream_options", None)
        else:
            payload["max_tokens"] = output_limit
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
        if paid and len(body) + 32 * len(payload["messages"]) + 512 > input_limit:
            raise RelayError("Cloud request exceeds the conservative input bound")
        row = self.ledger.reserve(role, paid, input_limit, output_limit)
        response = bytearray()
        kind = None

        def capture_type(value):
            nonlocal kind
            kind = value
            if not paid:
                start(value)

        def capture(block):
            response.extend(block)
            if not paid:
                write(block)

        try:
            options = {"timeout": min(timeout, self.ledger.remaining()), "cancel": cancel,
                       "start": capture_type, "write": capture, **transport}
            if paid:
                host, port, target = endpoint_parts(self.policy.endpoint)
                self._send_cloud(host, port, target, body, authorization=self._key, **options)
            else:
                self._send_local(endpoint, model, method, path, body, **options)
            if kind is None:
                raise RelayError("Missing completion content type")
            try:
                counts, data = _usage(bytes(response), kind, paid.model if paid else model,
                                      paid.alias if paid else None, non_thinking=bool(paid and paid.protocol))
            except (ValueError, KeyError, TypeError, RecursionError) as exc:
                if paid:
                    raise RelayError("Cloud response or usage record is malformed") from exc
                counts, data = None, b""
        except BaseException:
            self.ledger.settle(row, paid, None)
            raise
        self.ledger.settle(row, paid, counts)
        if paid:
            # The entire upstream response was received and the trusted ledger
            # settled before the first byte is delivered to the coding frontend.
            if observe := transport.get("observe"):
                observe("upstream_finished", 1)
            if cancel.is_set() or not self.ledger.remaining():
                raise RelayError("Cloud completion arrived after cancellation or budget expiry")
            start(kind)
            for index in range(0, len(data), 8192):
                write(data[index:index + 8192])
