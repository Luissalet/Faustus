"""
procedures_server.py

MCP server for the saved procedures (src/procedures): what Faustus solved three
times the same way and now runs without a model. The same `procedures_*` tools
and `page_fields` the chat has, over the running Faustus, so a run uses the
tools, the connected apps and the approvals of that instance.

* stdout is the JSON-RPC stream; `src/stdio_guard.py` is raised first.
* `FAUSTUS_INTERNAL_API_URL` / `FAUSTUS_URL`, `FAUSTUS_TOKEN` / `FAUSTUS_TOKEN_FILE` and `FAUSTUS_INTERNAL_TOOL_TOKEN`
  authenticate the calls, like the other built-in servers; `ODYSSEUS_MCP_PROCEDURES_OWNER` says whose procedures.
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

server = Server("procedures")


def _schemas() -> dict:
    from src.procedures.ops import PROCEDURE_TOOL_SCHEMAS
    return {s["function"]["name"]: s["function"] for s in PROCEDURE_TOOL_SCHEMAS}


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [Tool(name=n, description=s["description"], inputSchema=s["parameters"]) for n, s in _schemas().items()]


def _headers() -> dict:
    headers, token = {}, os.environ.get("FAUSTUS_TOKEN", "")
    if not token and os.environ.get("FAUSTUS_TOKEN_FILE"):
        try:
            token = Path(os.environ["FAUSTUS_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
    if token:
        headers["Authorization"] = "Bearer " + token
    if os.environ.get("FAUSTUS_INTERNAL_TOOL_TOKEN"):
        headers["X-Odysseus-Internal-Token"] = os.environ["FAUSTUS_INTERNAL_TOOL_TOKEN"]
        if os.environ.get("ODYSSEUS_MCP_PROCEDURES_OWNER", "").strip():
            headers["X-Odysseus-Owner"] = os.environ["ODYSSEUS_MCP_PROCEDURES_OWNER"].strip()
    return headers


async def _post(name: str, arguments: dict) -> str:
    """Through the running Faustus: only it has the connected apps."""
    from src.constants import internal_api_base
    base = (os.environ.get("FAUSTUS_INTERNAL_API_URL") or os.environ.get("FAUSTUS_URL") or internal_api_base()).rstrip("/")
    async with httpx.AsyncClient(timeout=3600, trust_env=False) as client:
        answer = await client.post(f"{base}/api/procedures/call/{name}", json={"arguments": arguments}, headers=_headers())
    try:
        body = answer.json()
    except ValueError:
        return f"Error: HTTP {answer.status_code}"
    return body["text"] if answer.is_success else f"Error: {body.get('detail')}"


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if name not in _schemas():
        return [TextContent(type="text", text=f"Unknown tool: {name}")]
    try:
        text = await _post(name, arguments if isinstance(arguments, dict) else {})
    except Exception as exc:  # noqa: BLE001 - never raise into the protocol
        text = f"Error in {name}: {type(exc).__name__}: {exc}"
    return [TextContent(type="text", text=text)]


async def run():
    _schemas()                      # imported before the transport starts: see derivations_server.py
    async with stdio_server() as (read_stream, write_stream):
        with stdout_guard():
            await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
