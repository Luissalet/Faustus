"""Test users over the running Faustus: send somebody new to an app with an errand, and read what they found."""
import asyncio
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_servers.app_dock_server import _headers
from src.constants import internal_api_base
from src.stdio_guard import guard

server = Server("test-users")

_TEXT = {"type": "string"}
_LANG = {"type": "string", "enum": ["es", "en"]}
_SESSION = {"type": "object", "additionalProperties": False, "required": ["session"], "properties": {"session": {**_TEXT, "description": "Id from test_users_visit, test_users_walk or test_users_sessions"}}}

TOOLS = {
    "test_users_list": ("Apps that can be tested with their errands, how the last visit to each went and what the last walk found.", {"type": "object", "properties": {}, "additionalProperties": False}, True),
    "test_users_visit": ("Send somebody who has never seen the app to do one errand in a throwaway copy with sample data. They only see the screen. Returns a session id at once; "
                         "read it with test_users_session.",
                         {"type": "object", "additionalProperties": False, "required": ["app", "errand"],
                          "properties": {"app": _TEXT, "errand": {**_TEXT, "description": "Errand id from test_users_list"}, "persona": {"type": "string", "enum": ["calm", "hurry"]},
                                         "device": {"type": "string", "enum": ["desktop", "phone"]}, "lang": _LANG, "model": _TEXT,
                                         "by": {"type": "string", "enum": ["model", "words"], "description": "words: no model, follows labels that look like the errand"}}}, False),
    "test_users_walk": ("Walk an app without a model and list what is broken or hard to use: script errors, buttons without effect, missing names, lost focus, 390 px overflow, contrast, cut texts, "
                        "silent waits. Returns a session id; read the list with test_users_signals.",
                        {"type": "object", "additionalProperties": False, "required": ["app"], "properties": {"app": _TEXT, "lang": _LANG}}, False),
    "test_users_session": ("One session: state, what they did at each step, what they expected, the measures, the worst snag and its film.", _SESSION, True),
    "test_users_sessions": ("Recent sessions, newest first.", {"type": "object", "additionalProperties": False, "properties": {"app": _TEXT, "limit": {"type": "integer"}}}, True),
    "test_users_stop": ("Stop a session.", _SESSION, False),
    "test_users_signals": ("What the last walk of an app found, worst first, with how to see each one again.",
                           {"type": "object", "additionalProperties": False, "required": ["app"], "properties": {"app": _TEXT}}, True),
    "test_users_errand_save": ("Add an errand, change one or put it aside (off: true). check says how to tell that it is done: {answer: pattern}, {screen: pattern} or "
                               "{tool, args, has: [patterns]} on the app's own tools. Returns undo.",
                               {"type": "object", "additionalProperties": False, "required": ["app", "id"],
                                "properties": {"app": _TEXT, "id": _TEXT, "es": {**_TEXT, "description": "The errand as said to a person"}, "en": _TEXT, "check": {"type": "object"},
                                               "clicks": {"type": "integer"}, "sample": {"type": "array", "items": {"type": "object"}}, "off": {"type": "boolean"}}}, False),
    "test_users_errand_reset": ("Drop the edit of an errand: a shipped one goes back to how it came, an own one disappears.",
                                {"type": "object", "additionalProperties": False, "required": ["app", "id"], "properties": {"app": _TEXT, "id": _TEXT}}, False),
}


@server.list_tools()
async def list_tools():
    return [Tool(name=name, description=text, inputSchema=schema, annotations=ToolAnnotations(readOnlyHint=True) if reads else None) for name, (text, schema, reads) in TOOLS.items()]


def _request(name, args):
    if name == "test_users_list":
        return "GET", "", None, None
    if name in ("test_users_visit", "test_users_walk"):
        return "POST", "/sessions", {**args, **({"kind": "signals"} if name == "test_users_walk" else {})}, None
    if name == "test_users_sessions":
        return "GET", "/sessions", None, args
    if name in ("test_users_session", "test_users_stop"):
        return ("GET", "/sessions/" + quote(args["session"], safe=""), None, None) if name == "test_users_session" else ("POST", "/sessions/" + quote(args["session"], safe="") + "/stop", {}, None)
    app = quote(args["app"], safe="")
    if name == "test_users_signals":
        return "GET", "/signals/" + app, None, {"format": "md"}
    if name == "test_users_errand_save":
        return "POST", "/errands/" + app, {key: value for key, value in args.items() if key != "app"}, None
    return "POST", f"/errands/{app}/{quote(args['id'], safe='')}/reset", {}, None


@server.call_tool()
async def call_tool(name, arguments):
    method, path, body, params = _request(name, dict(arguments or {}))
    base = (os.getenv("FAUSTUS_INTERNAL_API_URL") or os.getenv("FAUSTUS_URL") or internal_api_base()).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            response = await client.request(method, base + "/api/test-users" + path, headers=_headers(), params=params, **({"json": body} if body is not None else {}))
    except httpx.HTTPError as exc:
        return CallToolResult(isError=True, content=[TextContent(type="text", text=f"Faustus is not answering: {exc}")])
    if "json" in response.headers.get("content-type", ""):
        text = json.dumps(response.json(), ensure_ascii=False)
    else:
        text = response.text
    return CallToolResult(isError=not response.is_success, content=[TextContent(type="text", text=text)])


async def main():
    async with stdio_server() as (read, write):
        with guard():
            await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
