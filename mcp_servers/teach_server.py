"""
teach_server.py

MCP server for tasks learned by watching (src/teach_mode): the same `teach_task`
tool the chat has, over the running Faustus, which has Baird and the apps connected.

* stdout is the JSON-RPC stream; `src/stdio_guard.py` is raised first.
* `FAUSTUS_INTERNAL_API_URL` / `FAUSTUS_URL`, `FAUSTUS_TOKEN` / `FAUSTUS_TOKEN_FILE` and `FAUSTUS_INTERNAL_TOOL_TOKEN`
  authenticate the calls, like the other built-in servers; `ODYSSEUS_MCP_PROCEDURES_OWNER` says whose lessons.
"""
import asyncio
import os
import sys
from pathlib import Path

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from src.stdio_guard import guard as stdout_guard
except Exception:  # pragma: no cover - the server must start regardless
    from contextlib import nullcontext as stdout_guard

server = Server("teach")


def _schema() -> dict:
    from src.teach_mode.ops import TEACH_TOOL_SCHEMAS
    return TEACH_TOOL_SCHEMAS[0]["function"]


@server.list_tools()
async def list_tools() -> list[Tool]:
    fn = _schema()
    return [Tool(name=fn["name"], description=fn["description"], inputSchema=fn["parameters"])]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    from mcp_servers.procedures_server import _headers
    from src.constants import internal_api_base
    if name != "teach_task":
        return [TextContent(type="text", text=f"Unknown tool: {name}")]
    base = (os.environ.get("FAUSTUS_INTERNAL_API_URL") or os.environ.get("FAUSTUS_URL") or internal_api_base()).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=900, trust_env=False) as client:
            answer = await client.post(f"{base}/api/teach/call", json={"arguments": arguments or {}}, headers=_headers())
        body = answer.json()
        text = body["text"] if answer.is_success else f"Error: {body.get('detail')}"
    except Exception as exc:  # noqa: BLE001 - never raise into the protocol
        text = f"Error in {name}: {type(exc).__name__}: {exc}"
    return [TextContent(type="text", text=text)]


async def run():
    _schema()                       # imported before the transport starts: see derivations_server.py
    async with stdio_server() as (read_stream, write_stream):
        with stdout_guard():
            await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
