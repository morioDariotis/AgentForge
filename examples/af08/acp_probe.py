"""Optional ACP SDK 0.12.1 synthetic protocol experiment. No provider or project access."""

import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path

SDK_VERSION = "0.12.1"
MAX_EVENT = 8192
MAX_EVENTS = 32


def load_sdk():
    from importlib.metadata import distributions

    root = Path(os.environ["LOCALAPPDATA"]) / "AgentForge" / "tools" / f"acp-{SDK_VERSION}" / "sdk"
    if not any(item.metadata["Name"] == "agent-client-protocol" and item.version == SDK_VERSION
               for item in distributions(path=[str(root)])):
        raise RuntimeError("Optional pinned ACP SDK is unavailable.")
    sys.path.insert(0, str(root))
    import acp

    return acp


def option(acp, current):
    schema = acp.schema
    return schema.SessionConfigOptionSelect(
        id="model", name="Model", type="select", category="model", current_value=current,
        options=[schema.SessionConfigSelectOption(value=name, name=name) for name in ("fixture-fast", "fixture-strong")],
    )


async def agent_fixture(acp, mode):
    class Fixture(acp.Agent):
        def __init__(self):
            self.session = "fixture-session"
            self.model = "fixture-fast"
            self.cancelled = asyncio.Event()

        def on_connect(self, conn):
            self.conn = conn

        async def initialize(self, protocol_version, **kwargs):
            return acp.InitializeResponse(protocol_version=protocol_version)

        async def new_session(self, cwd, **kwargs):
            if kwargs.get("mcp_servers"):
                raise ValueError("No tool servers permitted")
            return acp.NewSessionResponse(session_id=self.session, config_options=[option(acp, self.model)])

        async def set_config_option(self, config_id, session_id, value, **kwargs):
            if config_id != "model" or session_id != self.session or value != "fixture-strong":
                raise ValueError("Unexpected configuration")
            self.model = value
            return acp.schema.SetSessionConfigOptionResponse(config_options=[option(acp, value)])

        async def prompt(self, session_id, prompt, **kwargs):
            if session_id != self.session or self.model != "fixture-strong":
                raise ValueError("Session or model changed")
            if mode == "interrupted":
                sys.exit(7)
            if mode == "malformed":
                # A child sends an intentionally invalid typed notification.
                print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                                  "params": {"sessionId": self.session, "update": {"sessionUpdate": "invalid"}}}),
                      flush=True)
                await asyncio.sleep(10)
            title = "x" * (MAX_EVENT + 1) if mode == "oversized" else "Read synthetic input"
            await self.conn.session_update(session_id, acp.schema.ToolCallStart(
                session_update="tool_call", tool_call_id="fixture-tool", title=title, kind="read", status="in_progress"))
            if mode == "cancel":
                await self.cancelled.wait()
                return acp.PromptResponse(stop_reason="cancelled")
            await self.conn.session_update(session_id, acp.schema.ToolCallProgress(
                session_update="tool_call_update", tool_call_id="fixture-tool", status="completed"))
            return acp.PromptResponse(stop_reason="end_turn")

        async def cancel(self, session_id, **kwargs):
            if session_id == self.session:
                self.cancelled.set()

    await acp.run_agent(Fixture())


async def client_fixture(acp, mode):
    class Client(acp.Client):
        def __init__(self):
            self.events = []
            self.rejected = False
            self.started = asyncio.Event()

        async def session_update(self, session_id, update, **kwargs):
            if (session_id != "fixture-session" or len(update.model_dump_json().encode()) > MAX_EVENT
                    or len(self.events) >= MAX_EVENTS):
                self.rejected = True
                return
            if isinstance(update, (acp.schema.ToolCallStart, acp.schema.ToolCallProgress)):
                self.events.append((update.session_update, update.tool_call_id, update.status))
                self.started.set()

        async def request_permission(self, *args, **kwargs):
            raise acp.RequestError.method_not_found("session/request_permission")

        async def read_text_file(self, *args, **kwargs):
            raise acp.RequestError.method_not_found("fs/read_text_file")

        async def write_text_file(self, *args, **kwargs):
            raise acp.RequestError.method_not_found("fs/write_text_file")

        async def create_terminal(self, *args, **kwargs):
            raise acp.RequestError.method_not_found("terminal/create")

    client = Client()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).resolve()), "--agent", mode,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=65536,
        env={name: os.environ[name] for name in ("SystemRoot", "LOCALAPPDATA") if name in os.environ})
    connection = acp.connect_to_agent(client, process.stdin, process.stdout)
    outcome = "interrupted"
    try:
        initialized = await asyncio.wait_for(connection.initialize(protocol_version=acp.PROTOCOL_VERSION), 5)
        if initialized.protocol_version != acp.PROTOCOL_VERSION:
            raise RuntimeError("ACP protocol changed")
        session = await asyncio.wait_for(connection.new_session(cwd="/synthetic", mcp_servers=[]), 5)
        selected = await asyncio.wait_for(connection.set_config_option("model", session.session_id, "fixture-strong"), 5)
        if selected.config_options[0].current_value != "fixture-strong":
            raise RuntimeError("ACP model selection was not confirmed")
        prompt = asyncio.create_task(connection.prompt(session.session_id, [acp.text_block("Synthetic task")]))
        if mode == "cancel":
            await asyncio.wait_for(client.started.wait(), 5)
            await asyncio.wait_for(connection.cancel(session.session_id), 5)
        response = await asyncio.wait_for(prompt, 3)
        outcome = "rejected" if client.rejected else response.stop_reason
    except Exception:  # noqa: BLE001 - malformed/closed protocol must fail closed in this proof
        outcome = "interrupted"
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(connection.close(), 2)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        await asyncio.wait_for(process.wait(), 5)
    return {"mode": mode, "outcome": outcome, "events": client.events, "child_stopped": process.returncode is not None}


async def main():
    acp = load_sdk()
    if len(sys.argv) == 3 and sys.argv[1] == "--agent":
        await agent_fixture(acp, sys.argv[2])
        return
    expected = {"complete": "end_turn", "cancel": "cancelled", "oversized": "rejected",
                "malformed": "interrupted", "interrupted": "interrupted"}
    for mode, outcome in expected.items():
        result = await client_fixture(acp, mode)
        print(json.dumps(result), flush=True)
        assert result["outcome"] == outcome and result["child_stopped"], result
        if mode == "complete":
            assert [event[2] for event in result["events"]] == ["in_progress", "completed"]


if __name__ == "__main__":
    asyncio.run(main())
