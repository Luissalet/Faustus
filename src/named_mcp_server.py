"""Tools of an MCP server the request picks as the means of the task are
offered whole, with schemas.

Tool retrieval offers the handful of tools whose descriptions look most like
the request and leaves the rest in a catalog of one-line descriptions, without
parameters. That is right for a standing installation with thousands of tools.
It is wrong for a server the request itself picks as the means of the task
("use the tools of the `billing` server"): retrieval then kept only the tools
whose names happened to appear in the request text (start, send, end) and left
the ones the work is done with (look up, change, cancel) in the catalog, so the
model called them from a one-line description, guessing the arguments and
without the parameter notes that say what each one means.

Measured 17-12-2026 on a customer-service task with a 21-tool server named in
the request: 4 of its tools had schemas, 17 did not; a second harness on the
same model listed all of them, read the schemas of the three it was about to
call and got the order and the arguments right.

The selection has to be positive and unambiguous, because the cost of being
wrong is a prompt full of schemas nobody asked for:

* the name must stand next to a word that says it is a server ("the billing
  server", "servidor billing", "MCP `billing`"). A quoted word alone is not
  enough ("rename the column "billing""), nor is the name turning up later in
  the sentence ("use the warehouse server for billing");
* a server the request tells not to use is left out ("do not use the billing
  server");
* two connections that show the same name are told apart by the identity the
  request gives ("billing (new)"); without one, neither is picked;
* everything picked has to fit a budget of tools and of schema text together.

When in doubt nothing is added and retrieval stands; `lookup_tools` still
finds whatever the turn turns out to need.

Pure: text and the schemas the MCP manager already holds; no I/O.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Mapping, Tuple

#: Budgets for everything picked in one turn.
MAX_TOOLS = 48
MAX_SCHEMA_CHARS = 40_000
_LABEL_RE = re.compile(r"^\[MCP:([^\]]+)\]")
_IDENTITY_RE = re.compile(r"^(.*?)\s+\(([^()]*)\)$")
#: Words that say the name next to them is a tool server.
_SERVER_WORD = r"(?:mcp(?:\s+server)?|servers?|plugins?|connectors?|servidor(?:es)?|conector(?:es)?|complementos?)"
#: What may stand between the server word and the name ("the server named X").
_FILLER = r"(?:(?:named|called|is|the|llamado|llamada|de|del|el|la)\s+|[:=]\s*){0,2}"
_QUOTE = "[`'\"\u201c\u201d\u2018\u2019]?"
_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don't|dont|never|not|without|except|instead\s+of|other\s+than|rather\s+than|avoid|"
    r"no|nunca|sin|excepto|salvo|en\s+(?:vez|lugar)\s+de|evita)\b[^.;:!?\n]{0,40}$", re.I)


def _size(schema: Any) -> int:
    try:
        return len(json.dumps(schema, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001 - an unserialisable schema counts as large
        return MAX_SCHEMA_CHARS


def connections(schemas: Iterable[Mapping[str, Any]], *, sizes: bool = True) -> Dict[str, Dict[str, Any]]:
    """Connection id -> {name, identity, tools, chars}, from the schemas the
    manager offers (`mcp__<id>__<tool>`, description `[MCP:<name> (<identity>)]`).
    Without `sizes`, `chars` stays at 0: writing out thousands of schemas to
    measure them is only worth it for a connection somebody picked."""
    out: Dict[str, Dict[str, Any]] = {}
    for schema in schemas or ():
        function = schema.get("function") if isinstance(schema, Mapping) else None
        if not isinstance(function, Mapping):
            continue
        qualified = str(function.get("name") or "")
        label = _LABEL_RE.match(str(function.get("description") or ""))
        parts = qualified.split("__")
        if len(parts) < 3 or parts[0] != "mcp" or not label:
            continue
        shown = label.group(1).strip()
        with_identity = _IDENTITY_RE.match(shown)
        name, identity = (with_identity.group(1).strip(), with_identity.group(2).strip()) if with_identity else (shown, "")
        if not name:
            continue
        entry = out.setdefault(parts[1], {"name": name, "identity": identity, "tools": [], "chars": 0})
        entry["tools"].append(qualified)
        if sizes:
            entry["chars"] += _size(schema)
    return out


def _mentions(text: str, server: str) -> List[Tuple[int, int]]:
    """Spans where the request names `server` as a server."""
    name = re.escape(server)
    whole = rf"(?<![\w-]){_QUOTE}{name}{_QUOTE}(?![\w-])"
    before = rf"\b{_SERVER_WORD}\s+{_FILLER}{whole}"          # "server billing", "the server named `billing`"
    after = rf"{whole}\s+(?:mcp\s+)?{_SERVER_WORD}\b"          # "billing server", "`billing` MCP server"
    return [m.span() for m in re.finditer(rf"(?:{before}|{after})", text, re.I)]


def names_server(text: str, server: str) -> bool:
    """The request picks this server as a means: named next to a server word
    at least once, and never told not to be used."""
    server = (server or "").strip()
    if len(server) < 3 or not text:
        return False
    spans = _mentions(text, server)
    if not spans:
        return False
    return not any(_NEGATION_RE.search(text[max(0, start - 60):start]) for start, _end in spans)


def named_server_tools(text: str, schemas: Iterable[Mapping[str, Any]], *,
                       max_tools: int = MAX_TOOLS, max_chars: int = MAX_SCHEMA_CHARS) -> Dict[str, List[str]]:
    """Connection id -> all its tool names, for each connection the request
    picks. Empty when the pick is ambiguous or does not fit the budget."""
    text = text or ""
    if not re.search(_SERVER_WORD, text, re.I):
        return {}  # `_mentions` needs one of these words next to the name
    schemas = list(schemas or ())
    found = connections(schemas, sizes=False)
    by_name: Dict[str, List[str]] = {}
    for cid, entry in found.items():
        by_name.setdefault(entry["name"].lower(), []).append(cid)
    picked: List[str] = []
    for name, cids in by_name.items():
        if not names_server(text, found[cids[0]]["name"]):
            continue
        if len(cids) > 1:
            # Same visible name on several connections: the request has to say which.
            told = [cid for cid in cids if found[cid]["identity"]
                    and re.search(rf"(?<![\w-]){re.escape(found[cid]['identity'])}(?![\w-])", text, re.I)]
            if len(told) != 1:
                continue
            cids = told
        picked.append(cids[0])
    if not picked:
        return {}
    for schema in schemas:
        parts = str(((schema.get("function") if isinstance(schema, Mapping) else None) or {}).get("name") or "").split("__")
        if len(parts) >= 3 and parts[1] in picked:
            found[parts[1]]["chars"] += _size(schema)
    if sum(len(found[c]["tools"]) for c in picked) > max_tools or sum(found[c]["chars"] for c in picked) > max_chars:
        return {}
    return {cid: sorted(found[cid]["tools"]) for cid in picked}


def server_names(picked: Mapping[str, List[str]], schemas: Iterable[Mapping[str, Any]]) -> List[str]:
    """Visible names of the picked connections, for logs."""
    found = connections(schemas)
    return sorted({found[cid]["name"] for cid in picked if cid in found})
