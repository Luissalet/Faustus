"""
tool_router_server.py

MCP server for the model that chooses tools (src/tool_router.py): which tools a
request needs, which model answers, and putting a retrained one in its place.
Over the running Faustus, which is the one that has the connected apps.

* stdout is the JSON-RPC stream; `src/stdio_guard.py` is raised first.
* The address and the credentials are the ones of the other built-in servers (`mcp_servers/procedures_server.py`).
"""
import asyncio
import json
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

server = Server("tool_router")
CALLS = {"tool_route": ("POST", "/api/tools/route"), "tool_router_status": ("GET", "/api/tools/router"),
         "tool_router_use": ("POST", "/api/tools/router/use")}


def _schemas() -> dict:
    from src.tool_router_ops import ROUTER_TOOL_SCHEMAS
    return {s["function"]["name"]: s["function"] for s in ROUTER_TOOL_SCHEMAS}


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [Tool(name=n, description=s["description"], inputSchema=s["parameters"]) for n, s in _schemas().items()]


async def _ask(name: str, arguments: dict) -> str:
    from mcp_servers.procedures_server import _headers
    from src.constants import internal_api_base
    base = (os.environ.get("FAUSTUS_INTERNAL_API_URL") or os.environ.get("FAUSTUS_URL") or internal_api_base()).rstrip("/")
    method, path = CALLS[name]
    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        answer = await client.request(method, base + path, json=arguments if method == "POST" else None, headers=_headers())
    try:
        body = answer.json()
    except ValueError:
        return f"Error: HTTP {answer.status_code}"
    return json.dumps(body, ensure_ascii=False, indent=1) if answer.is_success else f"Error: {body.get('detail')}"


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if name not in CALLS:
        return [TextContent(type="text", text=f"Unknown tool: {name}")]
    try:
        text = await _ask(name, arguments if isinstance(arguments, dict) else {})
    except Exception as exc:  # noqa: BLE001 - never raise into the protocol
        text = f"Error in {name}: {type(exc).__name__}: {exc}"
    return [TextContent(type="text", text=text)]


async def run():
    async with stdio_server() as (read_stream, write_stream):
        with stdout_guard():
            await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
