"""Native check: the browser tool's server restarts with a new schema in the middle of a turn.

A real stdio MCP server (the `mcp` package) stands in for the browser relay and
reads its tool schema from a file. The turn calls it, the server is restarted
with an extra parameter, and the next steps must announce the live schema so a
call with the new parameter reaches the NEW process within the same turn.
No HTTP, no Hub, no browser.
"""
import json
import sys
import textwrap

import pytest

import src.agent_loop as al

SERVER = textwrap.dedent('''
    import asyncio, json, os
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import Tool, TextContent

    server = Server("browser-relay-fixture")
    SCHEMA_FILE, LOG_FILE = os.environ["FIXTURE_SCHEMA"], os.environ["FIXTURE_LOG"]

    @server.list_tools()
    async def _tools():
        with open(SCHEMA_FILE, encoding="utf-8") as fh:
            schema = json.load(fh)
        return [Tool(name="browser_session", description="Use the existing browser session.", inputSchema=schema)]

    @server.call_tool()
    async def _call(name, arguments):
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": os.getpid(), "args": arguments}) + "\\n")
        return [TextContent(type="text", text=json.dumps({"ok": True, "result": {"tabs": []}}))]

    async def main():
        async with stdio_server() as (r, w):
            await server.run(r, w, server.create_initialization_options())

    asyncio.run(main())
''')

V1 = {"type": "object", "properties": {"action": {"type": "string", "enum": ["tabs", "snapshot"]}},
      "required": ["action"], "additionalProperties": False}
V2 = {**V1, "properties": {**V1["properties"], "observe": {"type": "boolean"}}}
ALIAS = "mcp__browser_session__browser_session"


async def test_restarted_browser_server_schema_is_announced_within_the_turn(tmp_path, monkeypatch):
    import httpx
    from src import model_context, run_model_pin, tool_utils
    from src.mcp_manager import McpManager
    from tests.test_agent_harness_functional import _patch_common
    from tests.test_agent_loop_contract_criteria import _events

    def no_http(*args, **kwargs):
        raise AssertionError("this fixture must not perform HTTP")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_http)
    monkeypatch.setattr(model_context, "_query_context_length", lambda *a, **k: (131072, True))
    monkeypatch.setattr(run_model_pin, "restore_keep_alive", lambda *a, **k: None)
    real_execute = al.execute_tool_block
    _patch_common(monkeypatch, settings={
        "agent_project_tests": False, "agent_ui_smoke": False, "agent_auto_review": "off",
        "agent_project_todos": False, "agent_plan_autocontinue": False,
    })
    # Calls go through the real executor and the real MCP manager to the server process.
    monkeypatch.setattr(al, "execute_tool_block", real_execute)
    import src.tool_execution as tool_execution
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: True)
    script, schema_file, log_file = tmp_path / "relay.py", tmp_path / "schema.json", tmp_path / "calls.jsonl"
    script.write_text(SERVER, encoding="utf-8")
    schema_file.write_text(json.dumps(V1), encoding="utf-8")
    env = {"FIXTURE_SCHEMA": str(schema_file), "FIXTURE_LOG": str(log_file)}
    manager = McpManager()
    monkeypatch.setattr(al, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)

    async def start():
        assert await manager.connect_server("browser_session", "Browser Session", "stdio",
                                            command=sys.executable, args=[str(script)], env=env)

    await start()
    rounds = [
        [{"name": ALIAS, "arguments": json.dumps({"action": "tabs"})}],
        [{"name": ALIAS, "arguments": json.dumps({"action": "tabs", "observe": True})}],
        [{"name": ALIAS, "arguments": json.dumps({"action": "tabs", "observe": True})}],
        "Hecho.",
    ]
    sent, state = [], {"n": 0}

    async def scripted_stream(_candidates, messages, **kwargs):
        n = state["n"]
        state["n"] += 1
        if n == 1:
            # The relay restarts with a new contract while the turn is running.
            schema_file.write_text(json.dumps(V2), encoding="utf-8")
            await manager.disconnect_server("browser_session")
            await start()
        sent.append({s["function"]["name"]: s["function"].get("parameters") for s in kwargs.get("tools") or []})
        item = rounds[min(n, len(rounds) - 1)]
        packet = {"delta": item} if isinstance(item, str) else {"type": "tool_calls", "calls": item}
        yield "data: " + json.dumps(packet) + "\n\n"
        yield "data: " + json.dumps({"type": "finish", "finish_reason":
                                    "stop" if isinstance(item, str) else "tool_calls"}) + "\n\n"
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", scripted_stream)
    try:
        chunks = [c async for c in al.stream_agent_loop(
            "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
            [{"role": "user", "content": "Usa sólo el navegador: lista las pestañas."}],
            relevant_tools={ALIAS}, workspace=str(tmp_path), session_id="schema-refresh-native",
            unattended=True, security_gate_bypass=True,
            harness_options={"trusted_workspace": str(tmp_path)}, max_rounds=6)]
    finally:
        await manager.disconnect_all()
    _events(chunks)
    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert calls[0]["args"] == {"action": "tabs"}
    assert "observe" not in sent[0][ALIAS]["properties"]
    # From the step after the restart on, the live contract is the one announced.
    assert "observe" in sent[2][ALIAS]["properties"], sent[2][ALIAS]
    last = calls[-1]
    assert last["args"] == {"action": "tabs", "observe": True}
    assert last["pid"] != calls[0]["pid"]
