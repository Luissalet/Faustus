"""Tools of the MCP servers a request names are offered whole, with schemas.

Tool retrieval offers the handful of tools whose descriptions look most like
the request and leaves the rest in a catalog of one-line descriptions, without
parameters. That is right for a standing installation with thousands of tools.
It is wrong for a server the request itself names as the means of the task
("use the tools of the `billing` server"): retrieval then picked only the tools
whose names happened to appear in the request text (start, send, end) and left
the ones the work is done with (look up, change, cancel) in the catalog, so the
model called them from a one-line description, guessing the arguments and
without the parameter notes that say what each one means.

Measured 17-12-2026 on a customer-service task with a 21-tool server named in
the request: 4 of its tools had schemas, 17 did not; a second harness on the
same model listed all of them, read the schemas of the three it was about to
call and got the order and the arguments right.

Pure: text and the schemas the MCP manager already holds; no I/O.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping

#: A server with more tools than this is left to retrieval: offering all of it
#: would be the whole prompt.
MAX_SERVER_TOOLS = 48
_LABEL_RE = re.compile(r"^\[MCP:([^\]]+)\]")
_IDENTITY_RE = re.compile(r"\s+\([^()]*\)$")
#: Words that say the name next to them is a tool server.
_SERVER_WORD = (r"(?:mcp|servers?|plugins?|connectors?|tools?|servidor(?:es)?|herramientas?|"
                r"conector(?:es)?|complementos?)")


def servers(schemas: Iterable[Mapping[str, Any]]) -> Dict[str, List[str]]:
    """Server name -> qualified names of its tools, from the offered schemas
    (`mcp__<id>__<tool>`, description starting `[MCP:<name>]`)."""
    out: Dict[str, List[str]] = {}
    for schema in schemas or ():
        function = schema.get("function") if isinstance(schema, Mapping) else None
        if not isinstance(function, Mapping):
            continue
        name = str(function.get("name") or "")
        label = _LABEL_RE.match(str(function.get("description") or ""))
        if not name.startswith("mcp__") or not label:
            continue
        server = _IDENTITY_RE.sub("", label.group(1)).strip()
        if server:
            out.setdefault(server, []).append(name)
    return out


def names_server(text: str, server: str) -> bool:
    """The request names this server: its name stands quoted or in backticks,
    or right next to a word that says it is a tool server. A name that only
    turns up as an ordinary word of the request ("send an email") does not."""
    server = (server or "").strip()
    if len(server) < 3 or not text:
        return False
    name = re.escape(server)
    whole = rf"(?<![\w-]){name}(?![\w-])"
    if re.search(rf"[`'\"\u201c\u2018]{name}[`'\"\u201d\u2019]", text, re.I):
        return True
    near = rf"(?:\b{_SERVER_WORD}\b[^.,;:\n]{{0,24}}{whole}|{whole}[^.,;:\n]{{0,12}}\b{_SERVER_WORD}\b)"
    return bool(re.search(near, text, re.I))


def named_server_tools(text: str, schemas: Iterable[Mapping[str, Any]], *,
                       max_tools: int = MAX_SERVER_TOOLS) -> Dict[str, List[str]]:
    """Server name -> all its tool names, for each server the request names
    and that is small enough to offer whole."""
    out: Dict[str, List[str]] = {}
    for server, tools in servers(schemas).items():
        if len(tools) <= max_tools and names_server(text or "", server):
            out[server] = sorted(tools)
    return out
