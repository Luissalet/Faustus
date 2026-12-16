"""
code_graph_server.py

MCP server exposing the code graph: symbol search, call/import tracing,
change impact, architecture, communities (what modules this repo is made
of), execution flows (which paths run through it and how critical they
are), a symbol's source snippet, and a deterministic change-risk score.

Same two constraints as `brain_server.py`/`context_engine_server.py`, for
the same reasons:

* **stdout is the JSON-RPC stream.** `src/stdio_guard.py` is raised before
  anything else is imported.
* **workspace confinement is the tool layer's, not this server's.** Every
  handler here is a thin wrapper over `src.code_graph`'s own public
  functions, which already confine `root`/`workspace` through
  `src.tool_execution._resolve_search_root` (the same guard `read_file` and
  grep/glob use). Unlike the brain/memory servers this one is not
  owner-scoped: a code graph has no owner, only a workspace, and every tool
  here takes one explicitly (defaulting to the active/primary root exactly
  as `code_graph_search` et al. already do when called with no `root`).
"""

import asyncio
import sys
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from src.stdio_guard import guard as stdout_guard
except Exception:  # pragma: no cover - the server must start regardless
    from contextlib import nullcontext as stdout_guard

server = Server("code_graph")

_engine: dict = {}
_initialized = False


def _text_result(text: str) -> list[TextContent]:
    return [TextContent(type="text", text=text)]


def _json_result(payload) -> list[TextContent]:
    import json

    return _text_result(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def _ensure_init() -> None:
    """Import the code graph on first use, not at server start -- a server
    only ever asked to list its tools should not pay for it."""
    global _initialized
    if _initialized:
        return
    _initialized = True
    from src import code_graph

    _engine["code_graph"] = code_graph


def _limit(value, default: int, ceiling: int) -> int:
    try:
        wanted = int(value)
    except (TypeError, ValueError):
        wanted = default
    return max(1, min(wanted, ceiling))


_ROOT_PROP = {"root": {"type": "string",
                       "description": "Workspace root. Omit for the active workspace."}}


# ── the tool surface ───────────────────────────────────────────────────────

@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="code_graph_search",
            description=(
                "Search the code graph for a symbol by name/pattern without reading files. "
                "Busca un símbolo en el grafo de código / dónde está definido X. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Name or partial name to search for."},
                    "kinds": {"type": "array", "items": {"type": "string"},
                             "description": "Restrict to these kinds (module, class, function, method, constant, route, tool)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    **_ROOT_PROP,
                },
                "required": ["pattern"],
            },
        ),
        Tool(
            name="code_graph_trace",
            description=(
                "Trace a call/import path between two named symbols (BFS, certainty per hop). "
                "Traza el camino de llamadas entre dos símbolos / how does A eventually reach B. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "from_symbol": {"type": "string", "description": "Starting symbol name/qualname."},
                    "to_symbol": {"type": "string", "description": "Target symbol name/qualname."},
                    "max_depth": {"type": "integer", "minimum": 1, "maximum": 8},
                    **_ROOT_PROP,
                },
                "required": ["from_symbol", "to_symbol"],
            },
        ),
        Tool(
            name="code_graph_impact",
            description=(
                "What else can break and which tests to run, from a symbol or the current git diff. "
                "Python calls follow import bindings and lexical scope; incremental refresh "
                "re-resolves unchanged callers when definitions are added or removed. "
                "Qué se rompe si toco esta función / qué tests debería correr. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Symbol to seed from; omit to seed from the current git diff."},
                    "base_ref": {"type": "string", "description": "Git ref to diff against (default HEAD)."},
                    "depth": {"type": "integer", "minimum": 1, "maximum": 6},
                    "include_history": {"type": "boolean", "description": "Include historical cochanges from git (default true)."},
                    "include_risk": {"type": "boolean", "description": "Include the existing change-risk estimate (default true)."},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_architecture",
            description=(
                "One-call architecture summary: languages, routes, fan-in/out, hotspots. "
                "Dame la arquitectura de este repo / lay of the land. Read-only."
            ),
            inputSchema={"type": "object", "properties": {**_ROOT_PROP}},
        ),
        Tool(
            name="code_graph_communities",
            description=(
                "What parts this repo is made of: deterministic module clustering (level 0/1). "
                "De qué partes se compone el repo / give me the module map. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "level": {"type": "integer", "minimum": 0, "maximum": 1},
                    "id": {"type": "string", "description": "A community id, name, or symbol -- one community's detail."},
                    "refresh": {"type": "boolean"},
                    "summarize": {"type": "boolean"},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_flows",
            description=(
                "Execution flows from every real entry point, ranked by criticality, or one's call tree. "
                "Qué flujos de ejecución hay / show me the call tree from this route. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "entry": {"type": "string", "description": "An entry point name/qualname -- that flow's call tree."},
                    "id": {"type": "string", "description": "A flow id -- that flow's call tree."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    "sort": {"type": "string", "enum": ["criticality", "size"]},
                    "refresh": {"type": "boolean"},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_affected_flows",
            description=(
                "Which execution flows a symbol, or the current git diff, passes through. "
                "Qué flujos toca este cambio / which flows does this symbol sit inside. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Symbol name/qualname; omit to use the current git diff."},
                    "base_ref": {"type": "string", "description": "Git ref to diff against when symbol is omitted (default HEAD)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_snippet",
            description=(
                "Exactly one symbol's source lines, nothing else from the file. "
                "Dame solo el código de esa función / show me just that definition. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {"symbol": {"type": "string"}, **_ROOT_PROP},
                "required": ["symbol"],
            },
        ),
        Tool(
            name="code_graph_drift",
            description=(
                "Record an architecture baseline (action=snapshot) or compare the current code "
                "graph against one: new/removed communities, files that moved community, new "
                "cross-community dependencies, a dependency cycle introduced, flows that changed "
                "shape/criticality, and a removed public symbol still referenced -- a 0-100 drift "
                "score with the top findings. Grabar/comparar una base de arquitectura. Read-only "
                "(writes only its own baseline record, never workspace files)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["snapshot", "drift", "list"],
                              "description": "snapshot records a baseline; drift (default) compares; list lists baselines."},
                    "label": {"type": "string", "description": "Optional label for a new baseline."},
                    "baseline_id": {"type": "string", "description": "Compare against this baseline instead of the most recent one."},
                    "refresh": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_dossier",
            description=(
                "Repository intake dossier at the current git revision: structure, entry points, "
                "how to build/run and test (quoted with file:line), data, integrations (outbound "
                "hosts, env vars, SDKs), screens, main flows and an explicit list of uncertainties; "
                "every fact has evidence and a code/config/inferred label. action=diff compares two "
                "stored revisions. Dossier de entrada de un repositorio recibido. Read-only "
                "(writes only its own dossier record)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["dossier", "diff"]},
                    "refresh": {"type": "boolean"},
                    "from_revision": {"type": "string"}, "to_revision": {"type": "string"},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_locate",
            description=(
                "Where do I change X: candidate symbols for a plain-language question (lexical plus "
                "semantic when available), each with the flows and tests that touch it, labelled as "
                "candidates. Dónde tengo que tocar para cambiar esto. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {"question": {"type": "string"},
                               "limit": {"type": "integer", "minimum": 1, "maximum": 25}, **_ROOT_PROP},
                "required": ["question"],
            },
        ),
        Tool(
            name="code_graph_context_pack",
            description=(
                "Budgeted context for a planned change: target source, contracts (signature, "
                "decorators, docstring, pydantic models), direct consumers with exact call lines, "
                "tests with assertion lines and flows, ordered by relevance and trimmed to "
                "budget_lines; left-out pieces carry `more` handles. Pass the previous result's "
                "`hashes` as known_hashes to get 'unchanged since <hash>' instead of repeats. "
                "Paquete de contexto para un cambio. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"},
                                "description": "Symbol names and/or file paths. Empty with base_ref uses the git diff."},
                    "budget_lines": {"type": "integer", "minimum": 5, "maximum": 2000},
                    "base_ref": {"type": "string"},
                    "known_hashes": {"type": "object", "additionalProperties": {"type": "string"}},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_business_route",
            description=(
                "What happens from pressing a UI action until it is saved: UI element (by visible text) "
                "-> handler -> fetch/axios/XHR/WebSocket request -> backend route (FastAPI/Flask/Express, "
                "path params as patterns) -> service calls -> SQL/ORM/file writes, with the tests covering "
                "each hop. Every hop has file:line evidence and a certainty: resolved, observed (confirmed "
                "by runtime_trace), unresolved; name-only look-alikes are gaps, never links. "
                "Ruta de negocio entre capas, de la pulsaci\u00f3n al guardado. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "Visible text/id of the UI element, 'METHOD /path' or a symbol"},
                    "end": {"type": "string", "description": "e.g. 'saved', 'INSERT INTO quotes', a table or function"},
                    "runtime_trace": {"type": "array", "items": {"type": "object"},
                                      "description": "[{kind: http|call|sql, method, path, function, file, line}]"},
                    **_ROOT_PROP,
                },
                "required": ["start"],
            },
        ),
        Tool(
            name="code_graph_handoff",
            description=(
                "Client handoff package with verified instructions: builds install/configure/migrate/run/"
                "test/recover/demo steps from the dossier, executes them in a throwaway copy of the repo "
                "(fresh venv, npm only with network, app probed, tests run) and writes HANDOFF.md with only "
                "verified commands as instructions and a 'Not verified' section. Paquete de entrega al "
                "cliente. Runs the repository's own commands and writes HANDOFF.md under out_dir."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "out_dir": {"type": "string"}, "run": {"type": "boolean"},
                    "timeout": {"type": "number", "minimum": 5, "maximum": 900},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_floorplan",
            description=(
                "Plain-language floorplan of the repo: parts and files with one-line descriptions "
                "(utility model, cached by file hash), HTTP routes served and outgoing requests made. "
                "action=generate|complete (describe every file left, in the background)|progress|stop|open|export (self-contained HTML map)|blueprint (goal text -> planned "
                "parts marked exists/partial/missing). Plano del proyecto en palabras sencillas."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["generate", "complete", "progress", "stop", "open", "export", "blueprint"]},
                    "goal": {"type": "string", "description": "PRD/goal text for action=blueprint."},
                    "labels": {"type": "string", "enum": ["auto", "model", "off"]},
                    "max_labels": {"type": "integer", "minimum": 0, "maximum": 2000},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
        Tool(
            name="code_graph_change_risk",
            description=(
                "Deterministic 0-100 change-risk score for paths/symbols or the current diff. "
                "Qué tan arriesgado es este cambio / is this file safe to edit. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "paths": {"type": "array", "items": {"type": "string"},
                             "description": "File paths/symbol names; omit to score the current git diff."},
                    "base_ref": {"type": "string"},
                    **_ROOT_PROP,
                },
                "required": [],
            },
        ),
    ]


# ── the handlers ───────────────────────────────────────────────────────────

def _tool_search(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    out = cg.search_graph(str(args.get("pattern") or ""),
                          kinds=tuple(args.get("kinds") or ()),
                          limit=_limit(args.get("limit"), 40, 200),
                          workspace=str(args.get("root") or ""))
    return _json_result(out)


def _tool_trace(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    out = cg.trace_path(str(args.get("from_symbol") or ""), str(args.get("to_symbol") or ""),
                        workspace=str(args.get("root") or ""),
                        max_depth=_limit(args.get("max_depth"), 5, 8))
    return _json_result(out)


def _tool_impact(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    out = cg.impact(str(args.get("symbol") or ""), workspace=str(args.get("root") or ""),
                    base_ref=str(args.get("base_ref") or "HEAD"),
                    depth=_limit(args.get("depth"), 3, 6),
                    include_history=args.get("include_history", True),
                    include_risk=args.get("include_risk", True))
    return _json_result(out)


def _tool_architecture(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    return _json_result(cg.get_architecture(str(args.get("root") or "")))


def _tool_communities(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    target = str(args.get("id") or "").strip()
    root = str(args.get("root") or "")
    if target:
        return _json_result(cg.community(root, target))
    out = cg.communities(root, level=_limit(args.get("level"), 0, 1),
                        refresh=bool(args.get("refresh")),
                        summarize=bool(args.get("summarize")))
    return _json_result(out)


def _tool_flows(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    root = str(args.get("root") or "")
    flow_id = str(args.get("id") or "").strip()
    entry = str(args.get("entry") or "").strip()
    if flow_id or entry:
        return _json_result(cg.flow(root, flow_id or entry))
    out = cg.flows(root, limit=_limit(args.get("limit"), 20, 500),
                   sort=str(args.get("sort") or "criticality"),
                   refresh=bool(args.get("refresh")))
    return _json_result(out)


def _tool_affected_flows(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    out = cg.affected_flows(str(args.get("symbol") or ""), workspace=str(args.get("root") or ""),
                            base_ref=str(args.get("base_ref") or "HEAD"),
                            limit=_limit(args.get("limit"), 20, 500))
    return _json_result(out)


def _tool_snippet(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    return _json_result(cg.snippet(str(args.get("symbol") or ""),
                                   workspace=str(args.get("root") or "")))


def _tool_drift(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    action = str(args.get("action") or "drift").strip().lower()
    root = str(args.get("root") or "")
    if action == "snapshot":
        return _json_result(cg.snapshot(root, label=str(args.get("label") or "")))
    if action == "list":
        return _json_result(cg.list_baselines(root, limit=_limit(args.get("limit"), 20, 200)))
    return _json_result(cg.drift(root, baseline_id=str(args.get("baseline_id") or ""),
                                 refresh=bool(args.get("refresh"))))


def _tool_change_risk(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    paths = args.get("paths")
    if not isinstance(paths, list):
        paths = None
    out = cg.change_risk(paths, workspace=str(args.get("root") or ""),
                         base_ref=str(args.get("base_ref") or "HEAD"))
    return _json_result(out)


def _tool_dossier(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    root = str(args.get("root") or "")
    if str(args.get("action") or "dossier").lower() == "diff":
        return _json_result(cg.dossier_diff(root, from_revision=str(args.get("from_revision") or ""),
                                            to_revision=str(args.get("to_revision") or "")))
    return _json_result(cg.dossier(root, refresh=bool(args.get("refresh"))))


def _tool_locate(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    return _json_result(cg.locate(str(args.get("root") or ""), str(args.get("question") or ""),
                                  limit=_limit(args.get("limit"), 8, 25)))


def _tool_context_pack(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    syms = args.get("symbols")
    if not isinstance(syms, (list, str)):
        syms = ""
    return _json_result(cg.context_pack(syms, str(args.get("root") or ""),
                                        budget_lines=_limit(args.get("budget_lines"), 120, 2000),
                                        base_ref=str(args.get("base_ref") or ""),
                                        known_hashes=args.get("known_hashes")))


def _tool_business_route(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    trace = args.get("runtime_trace")
    return _json_result(cg.business_route(str(args.get("root") or ""), str(args.get("start") or ""),
                                          str(args["end"]) if args.get("end") else None,
                                          trace if isinstance(trace, list) else None))


def _tool_handoff(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    run = args.get("run")
    res = cg.handoff(str(args.get("root") or ""), str(args.get("out_dir") or "") or None,
                     run=True if run is None else bool(run), timeout=float(args.get("timeout") or 120))
    res.pop("markdown", None)
    return _json_result(res)


def _tool_floorplan(args: dict) -> list[TextContent]:
    cg = _engine["code_graph"]
    root = str(args.get("root") or "")
    action = str(args.get("action") or "generate").lower()
    labels = str(args.get("labels") or "auto")
    if action == "complete":
        return _json_result(cg.floorplan_complete(root, labels=str(args.get("labels") or "model")))
    if action in ("progress", "stop"):
        return _json_result(cg.floorplan_progress(root) if action == "progress" else cg.floorplan_stop(root))
    if action == "open":
        res = cg.floorplan_open(root)
    elif action == "export":
        res = cg.floorplan_export(root)
        res.pop("html", None)
        return _json_result(res)
    elif action == "blueprint":
        res = cg.floorplan_blueprint(root, str(args.get("goal") or ""), labels=labels)
        return _json_result(res)
    else:
        res = cg.floorplan_generate(root, labels=labels,
                                    max_labels=int(args.get("max_labels") or 80))
    plan = res.pop("plan", None)
    if isinstance(plan, dict):
        res["stats"] = plan.get("stats")
    return _json_result(res)


_HANDLERS = {
    "code_graph_search": _tool_search,
    "code_graph_trace": _tool_trace,
    "code_graph_impact": _tool_impact,
    "code_graph_architecture": _tool_architecture,
    "code_graph_communities": _tool_communities,
    "code_graph_flows": _tool_flows,
    "code_graph_affected_flows": _tool_affected_flows,
    "code_graph_snippet": _tool_snippet,
    "code_graph_drift": _tool_drift,
    "code_graph_change_risk": _tool_change_risk,
    "code_graph_dossier": _tool_dossier,
    "code_graph_locate": _tool_locate,
    "code_graph_context_pack": _tool_context_pack,
    "code_graph_business_route": _tool_business_route,
    "code_graph_handoff": _tool_handoff,
    "code_floorplan": _tool_floorplan,
}


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    """Dispatch, and never raise -- an exception here would kill every other
    tool on this server, not just the one call that failed."""
    if name not in _HANDLERS:
        return _text_result(f"Unknown tool: {name}")
    args = arguments if isinstance(arguments, dict) else {}

    try:
        _ensure_init()
    except Exception as exc:  # noqa: BLE001 - an unimportable engine is a message
        return _text_result(f"Error: the code graph could not be loaded: {exc}")

    try:
        if name == "code_graph_handoff":
            # minutes of subprocess work: keep the JSON-RPC loop responsive
            return await asyncio.to_thread(_HANDLERS[name], args)
        return _HANDLERS[name](args)
    except ValueError as exc:
        return _text_result(f"{name}: {exc}")
    except Exception as exc:  # noqa: BLE001 - see the docstring
        return _text_result(f"Error in {name}: {type(exc).__name__}: {exc}")


async def run():
    async with stdio_server() as (read_stream, write_stream):
        with stdout_guard():
            await server.run(read_stream, write_stream,
                             server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
