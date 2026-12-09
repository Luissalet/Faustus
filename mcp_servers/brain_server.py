"""
brain_server.py

MCP server exposing the second brain: search the markdown vault and typed
entities, read and write notes, look up an entity's profile and its
neighbourhood in the note graph, and read the cross-entity timeline.

Same two constraints as `context_engine_server.py`, for the same reasons:

* **stdout is the JSON-RPC stream.** `src/stdio_guard.py` is raised before
  anything else is imported.
* **the vault is scoped by owner.** `ODYSSEUS_MCP_BRAIN_OWNER` says whose
  vault this server may touch. Without it, reads degrade to install-wide
  (a single-user install's normal state), but a write is refused by name:
  a note written into the wrong owner's vault is a file nobody there wrote,
  sitting in their own notes as if they had.
"""

import asyncio
import os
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

server = Server("brain")

_engine: dict = {}
_initialized = False

_OWNER_ENV_KEYS = ("ODYSSEUS_MCP_BRAIN_OWNER", "ODYSSEUS_BRAIN_OWNER")
_OWNER_SCOPE_ERROR = (
    "Error: the brain MCP server has no owner configured, so it cannot tell "
    "whose vault this is. Set ODYSSEUS_MCP_BRAIN_OWNER for this server. A "
    "write without one would land in nobody's vault in particular."
)

#: Tools whose actions write. Reads degrade to install-wide without a
#: configured owner; every write here is refused instead, same policy as
#: the context engine and memory servers.
_WRITE_ACTIONS = {"brain_write_note", "brain_append_note", "brain_sync", "brain_canvas_import",
                  "brain_remember", "brain_ratify"}


def _configured_owner() -> str:
    for key in _OWNER_ENV_KEYS:
        owner = os.environ.get(key, "").strip()
        if owner:
            return owner
    return ""


def _text_result(text: str) -> list[TextContent]:
    return [TextContent(type="text", text=text)]


def _json_result(payload) -> list[TextContent]:
    import json

    return _text_result(json.dumps(payload, indent=2, ensure_ascii=False,
                                   default=str))


def _ensure_init() -> None:
    """Import the brain modules on first use, not at server start — a server
    that is only ever asked to list its tools should not pay for it."""
    global _initialized
    if _initialized:
        return
    _initialized = True

    from src.brain import db, entities, notes, temporal, vault
    from src.brain import frontmatter as fm
    from src.brain import render

    _engine.update(db=db, entities=entities, notes=notes, temporal=temporal,
                   vault=vault, fm=fm, render=render)


def _limit(value, default: int, ceiling: int) -> int:
    try:
        wanted = int(value)
    except (TypeError, ValueError):
        wanted = default
    return max(1, min(wanted, ceiling))


def _resolve_entity_id(owner: str, args: dict) -> str:
    """`entity_id` if given; else the exact name/alias, else the best `list_entities(q=name)` hit.

    Raises `LookupError` when a `name` matches nothing, so the caller sees a
    named failure instead of a profile for id `""`."""
    entity_id = str(args.get("entity_id") or "").strip()
    if entity_id:
        return entity_id
    name = str(args.get("name") or "").strip()
    if not name:
        raise LookupError("give either entity_id or name")
    exact = _engine["entities"].find_entity(owner, name)   # exact name/alias first
    if exact:
        return exact["id"]
    hits = _engine["entities"].list_entities(owner, q=name, limit=1)
    if not hits:
        raise LookupError(f"no entity matches {name!r}")
    return hits[0]["id"]


# ── the tool surface ───────────────────────────────────────────────────────

@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="brain_search",
            description=(
                "Search the markdown vault's free notes and typed entities by "
                "text. Busca en tus notas y entidades / search your notes and "
                "what you know about people, places and things. Use it before "
                "asking the user something the vault may already answer, or "
                "before creating a note that might duplicate one that exists. "
                "Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "Free text to search for."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="brain_read_note",
            description=(
                "Read one note by its vault path or family address, with its frontmatter, tags, "
                "links and backlinks. Lee una nota del segundo cerebro / read "
                "a note from the second brain. Use it after `brain_search` "
                "finds the path you want in full. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                              "description": "Family note URI or vault-relative path, e.g. "
                                             "'Notes/Coffee ideas.md'."},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="brain_write_note",
            description=(
                "Create a new free note, or replace the editable part of an "
                "existing one. Apunta algo en mis notas / note this in my "
                "brain, write it to my wiki. Give `path` to edit a note that "
                "exists (a mirrored note's generated section is preserved; "
                "only its user-editable zone is replaced); omit `path` and "
                "give `title` to create a new one under `folder` (default "
                "'Notes'). Refused without a configured owner."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                              "description": "Existing note to edit. Omit to create."},
                    "title": {"type": "string",
                              "description": "Required when creating a new note."},
                    "folder": {"type": "string",
                               "description": "Folder for a new note (default 'Notes')."},
                    "content": {"type": "string",
                                "description": "The note's text (its editable zone)."},
                },
                "required": ["content"],
            },
        ),
        Tool(
            name="brain_append_note",
            description=(
                "Append text to the end of an existing note's editable zone "
                "without replacing what is already there. Añade esto a mi "
                "nota / add this to my notes, keep a running log in my "
                "brain. Use it for a running log or journal-style note "
                "instead of read-modify-writing the whole thing yourself. "
                "Refused without a configured owner."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "The note to append to."},
                    "content": {"type": "string", "description": "Text to add."},
                },
                "required": ["path", "content"],
            },
        ),
        Tool(
            name="brain_entity",
            description=(
                "The full profile of a person, place, tool, project or other "
                "tracked thing: its current facts, relations and timeline. "
                "Qué sé de <persona> / what do I know about <person>. Give "
                "either `entity_id` or `name` (a fuzzy match on name/aliases). "
                "Pass `as_of` (an ISO date) to see the profile as it stood "
                "then, not now. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string"},
                    "name": {"type": "string",
                              "description": "Used when entity_id is not known."},
                    "as_of": {"type": "string",
                              "description": "ISO date/time; omit for the current profile."},
                },
            },
        ),
        Tool(
            name="brain_timeline",
            description=(
                "What happened and when: one entity's dated facts and "
                "relations if `entity_id` or `name` is given, otherwise a "
                "cross-entity timeline of recent memories and relation "
                "changes. Mi linea de tiempo / when did I say that, what "
                "changed recently. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string"},
                    "name": {"type": "string"},
                    "query": {"type": "string",
                              "description": "Filter text for the cross-entity view."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                },
            },
        ),
        Tool(
            name="brain_facts_as_of",
            description=(
                "Bitemporal facts (relations) of the brain with both time axes: "
                "`valid_from`/`valid_until` (when it was true in the world) and "
                "`recorded_at`/`superseded_at` (when the brain learned / retired "
                "it). Default is the current view; `as_of` = what was true in the "
                "world at that date; `known_at` = what the brain believed on that "
                "date. Que era verdad en marzo / que creia yo entonces. A new "
                "value for a single-valued relation (works_at, lives_in, "
                "located_in) closes the old one, history is kept. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string"},
                    "name": {"type": "string",
                              "description": "Used when entity_id is not known."},
                    "rel": {"type": "string", "description": "Only this relation type."},
                    "as_of": {"type": "string",
                              "description": "ISO date/time, world (valid) time."},
                    "known_at": {"type": "string",
                                  "description": "ISO date/time, recorded time."},
                    "include_closed": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                },
            },
        ),
        Tool(
            name="brain_fact_history",
            description=(
                "The change trace of ONE fact: the current value of an attribute "
                "(works_at, lives_in, located_in, uses...) of a subject plus the "
                "closed events that came before it, each linked to the one that "
                "replaced it (supersedes / superseded_by) with dates and the "
                "source memory. Donde trabajaba Ana antes / what did X use to "
                "be, how did this fact change. Give `subject` (entity id or "
                "name) and `attribute` (e.g. 'works at', 'trabaja en'). "
                "Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "subject": {"type": "string",
                                "description": "Entity id, name or alias."},
                    "attribute": {"type": "string",
                                  "description": "Relation wording, e.g. 'works at'."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                },
                "required": ["subject", "attribute"],
            },
        ),
        Tool(
            name="brain_graph_neighbors",
            description=(
                "The local note or entity graph around one node: what links "
                "to it and what it links to, a few steps out. El mapa de mis "
                "notas / how is this connected to what else I know. Give "
                "`path` for a note-graph neighbourhood or leave it empty for "
                "the whole entity graph. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                              "description": "Note path to center on. Omit for "
                                             "the full entity graph."},
                    "depth": {"type": "integer", "minimum": 1, "maximum": 4},
                    "scope": {"type": "string", "enum": ["notes", "entities"],
                              "description": "Which graph. Default 'notes' when "
                                             "'path' is given, else 'entities'."},
                },
            },
        ),
        Tool(
            name="brain_graph_ask",
            description=(
                "Answer a question that needs two or three hops over what the "
                "Cerebro knows (\"in which city does the person who created X "
                "live?\", \"which tool do A and B share?\"). The question is "
                "split into steps (Retrieval of subject-relation-object, Math, "
                "Deduce, Output) bound by aliases; steps with no dependency run "
                "together, each later step is rewritten with the results "
                "already obtained, and every step looks at graph edges AND at "
                "the source texts linked to the entities, fused by a weight. "
                "Returns the answer, the values, the plan, every step with its "
                "triples and evidence, and the sources. `plan_only` returns "
                "just the plan. Uses the global model; never writes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "The question, in any language."},
                    "plan_only": {"type": "boolean"},
                    "max_steps": {"type": "integer", "minimum": 1, "maximum": 8},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 12,
                              "description": "Fragments kept per step."},
                    "alpha": {"type": "number", "minimum": 0, "maximum": 1,
                              "description": "Weight of the graph side against the text side. Default 0.5."},
                },
                "required": ["question"],
            },
        ),
        Tool(
            name="brain_sync",
            description=(
                "Sync the markdown vault now: import any file a person edited "
                "by hand, re-render the ones the brain owns, and reindex "
                "search. Sincroniza mi wiki / re-sync my notes. Use it right "
                "after telling the user you wrote or changed a note, so the "
                "vault on disk reflects it immediately instead of waiting for "
                "the next background pass. Refused without a configured owner."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="brain_canvas_export",
            description=(
                "Export the Cerebro to a JSON Canvas 1.0 `.canvas` file (opens in "
                "Obsidian): the note graph or the entity graph, whole or a centre "
                "with its neighbours up to `depth` hops, filtered by kinds/tags. "
                "Nodes are laid out without overlaps, grouped and coloured by "
                "kind, edges labelled. `mode` file points at the vault notes, "
                "text copies excerpts. Saved to Canvas/<name>.canvas in the vault "
                "when `save` is true; `include_canvas` returns the document."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["notes", "entities"]},
                    "center": {"type": "string", "description": "Note path or title, entity id or name."},
                    "depth": {"type": "integer", "minimum": 0, "maximum": 6},
                    "kinds": {"type": "array", "items": {"type": "string"}},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "group_by": {"type": "string", "enum": ["kind", "folder", "tag", "none"]},
                    "layout": {"type": "string", "enum": ["auto", "force", "layers"]},
                    "mode": {"type": "string", "enum": ["file", "text"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
                    "name": {"type": "string"},
                    "save": {"type": "boolean"},
                    "include_canvas": {"type": "boolean"},
                },
            },
        ),
        Tool(
            name="brain_canvas_import",
            description=(
                "Import a JSON Canvas 1.0 document (`canvas`, object or JSON text, "
                "or `path` to a .canvas file) into the Cerebro as notes and "
                "[[wikilinks]] under Canvas/<name>/, idempotent by node id: text "
                "and link nodes become notes, file nodes join existing notes, "
                "groups become canvas/<group> tags, edges labelled links. "
                "`dry_run` previews, `prune` removes notes whose node is gone, "
                "`undo` removes the import called `name`. Refused without a "
                "configured owner."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "canvas": {"type": "object"},
                    "path": {"type": "string", "description": "A .canvas file (absolute or vault-relative)."},
                    "name": {"type": "string"},
                    "folder": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                    "prune": {"type": "boolean"},
                    "undo": {"type": "boolean"},
                    "purge": {"type": "boolean"},
                },
            },
        ),
        Tool(
            name="brain_base",
            description=(
                "Obsidian Bases (.base files) over the Cerebro's notes: `query` evaluates a base "
                "(vault `path` or inline `yaml`) -- filters, formulas, sort, groupBy, limit, "
                "summaries -- and returns each table/cards/list view as rows; `save` writes a "
                "base from `yaml` or a `spec` (tags, folder, where, columns, view_type, group_by, "
                "sort_by, summaries) after validating it; `validate`, `list`, `get`, `delete`. "
                "Writing is refused without a configured owner."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "get", "query", "validate", "save", "delete"]},
                    "path": {"type": "string"},
                    "yaml": {"type": "string"},
                    "spec": {"type": "object"},
                    "view": {"type": "string"},
                    "max_rows": {"type": "integer"},
                },
            },
        ),
        Tool(
            name="brain_remember",
            description=(
                "File a fact in the shared memory: create-or-find an entity by name or alias, "
                "optionally set its `summary`, cite `mentions` (source refs such as note:<path>) "
                "and assert `relations` from it ([{rel, to | to_id | value, to_type?, valid_from?, "
                "valid_until?, evidence?}]). A one-value-at-a-time relation (works_at, lives_in, "
                "located_in) closes the outdated value by date; when the order cannot be known "
                "both stay open and show up in brain_review. Idempotent. Writing is refused "
                "without a configured owner."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "type": {"type": "string", "description": "person, project, organization, "
                             "place, tool, concept, event or other."},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "summary": {"type": "string"},
                    "mentions": {"type": "array", "items": {"type": "string"}},
                    "relations": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="brain_ratify",
            description=(
                "Mark a fact, entity or note as ratified by its owner, or remove the mark. A "
                "ratified item wins over what agents filed: a ratified fact is not closed by a "
                "newer unratified value, and the context engine treats a ratified entity or note "
                "as the owner's own statement. `ref` is rel:<fact id>, ent:<entity id> or "
                "note:<vault path>; `off: true` removes the mark; with no `ref` it lists every "
                "ratified item. Marking is refused without a configured owner."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "note": {"type": "string"},
                    "off": {"type": "boolean"},
                },
            },
        ),
        Tool(
            name="brain_review",
            description=(
                "What needs the owner's eye. With no `action`: contradictions (a one-value-at-a-time "
                "relation open with two values, ratified side first) and expired or soon-to-expire "
                "facts and notes (`soon_days`, default 14), with counts. With `action` + `ref` it "
                "resolves one item: keep (ratify this fact, archive the other values), archive "
                "(a fact is retracted, a note goes to the trash; nothing is deleted), update "
                "(`value` replaces a fact's value) or renew (`until` is the new expiry date, \"\" "
                "clears it; works on notes through their caduca / expires frontmatter). Resolving "
                "is refused without a configured owner."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["keep", "archive", "update", "renew"]},
                    "ref": {"type": "string"},
                    "value": {"type": "string"},
                    "until": {"type": "string"},
                    "note": {"type": "string"},
                    "soon_days": {"type": "integer", "minimum": 0, "maximum": 3650},
                },
            },
        ),
        Tool(
            name="brain_galaxy",
            description=(
                "The brain as a galaxy: projects, sessions, agents, outputs and entities as five "
                "point clouds with 3D positions (`pos`), sizes and the links between them (a session "
                "to its project and agent, an output to its session, entities by relation), plus "
                "counts per kind. `kinds` filters the clouds; `limit` caps each one. Read-only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "kinds": {"type": "array", "items": {"type": "string",
                              "enum": ["project", "agent", "session", "output", "entity"]}},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                },
            },
        ),
    ]


# ── the handlers ───────────────────────────────────────────────────────────

def _shadow_observe(op: str, owner: str, query: str, ids: list, started: float) -> None:
    """`brain_backend` shadow: hand the answered read to the Mopple comparison.
    Under `local` (the default) this reads one setting and returns: nothing is
    imported, no thread, no network. Never raises."""
    try:
        from src.settings import get_setting
        if str(get_setting("brain_backend", "local") or "local").strip().lower() == "local":
            return
        import time
        from src.brain import mopple_shadow
        mopple_shadow.observe(op, owner, query, ids, local_ms=(time.perf_counter() - started) * 1000.0)
    except Exception:  # noqa: BLE001 - the shadow never touches the answer
        pass


def _tool_search(owner: str, args: dict) -> list[TextContent]:
    notes, entities = _engine["notes"], _engine["entities"]
    query = str(args.get("query") or "")
    limit = _limit(args.get("limit"), 20, 50)
    import time
    started = time.perf_counter()
    note_hits = notes.search(owner, query, limit=limit)
    _shadow_observe("search", owner, query, [h.get("path") for h in note_hits], started)
    entity_hits = entities.list_entities(owner, q=query, limit=limit)
    return _json_result({
        "ok": True,
        "notes": note_hits,
        "entities": [
            {"id": e["id"], "name": e["name"], "type": e["type"],
             "summary": e.get("summary", "")}
            for e in entity_hits
        ],
    })


def _tool_read_note(owner: str, args: dict) -> list[TextContent]:
    import time
    started = time.perf_counter()
    from src.brain.mopple_shadow import URI_PREFIX, note_path
    path = str(args.get("path") or "")
    if path.startswith(URI_PREFIX):
        path = note_path(owner, path)
        if not path:
            return _json_result({"ok": False, "error": "note_not_found"})
    note = _engine["notes"].read_note(owner, path)
    _shadow_observe("read_note", owner, str(note.get("title") or ""), [note.get("path")], started)
    return _json_result({"ok": True, "note": note})


def _compose_edit(owner: str, path: str, content: str) -> str:
    """The text `notes.write_note` should receive for an edit: a mirrored
    note keeps its generated section and frontmatter, a free note keeps its
    frontmatter and gets a new body. Raises `FileNotFoundError` via
    `read_note` when `path` does not exist."""
    notes, render = _engine["notes"], _engine["render"]
    existing = notes.read_note(owner, path)
    # only `updated` is rewritten; the rest of the YAML goes back verbatim
    header = _engine["fm"].patch_header(existing.get("content", ""), {"updated": _engine["db"].now_iso()})
    if existing.get("source"):
        return header + render.compose_body(content, existing.get("generated", ""))
    return header + "\n" + str(content or "").strip("\n") + "\n"


def _tool_write_note(owner: str, args: dict) -> list[TextContent]:
    notes = _engine["notes"]
    path = str(args.get("path") or "").strip()
    content = str(args.get("content") or "")
    if path:
        composed = _compose_edit(owner, path, content)
        result = notes.write_note(owner, path, composed)
        return _json_result({"ok": True, "action": "edited", **result})
    title = str(args.get("title") or "").strip()
    if not title:
        return _text_result("brain_write_note: give 'path' to edit an "
                            "existing note, or 'title' to create one")
    note = notes.create_note(owner, title,
                             folder=str(args.get("folder") or "Notes"),
                             content=content)
    return _json_result({"ok": True, "action": "created", "note": note})


def _tool_append_note(owner: str, args: dict) -> list[TextContent]:
    notes = _engine["notes"]
    path = str(args.get("path") or "")
    existing = notes.read_note(owner, path)
    addition = str(args.get("content") or "")
    merged = (existing["user_zone"] + "\n\n" + addition).strip("\n") \
        if existing["user_zone"] else addition
    composed = _compose_edit(owner, path, merged)
    result = notes.write_note(owner, path, composed)
    return _json_result({"ok": True, **result})


def _tool_entity(owner: str, args: dict) -> list[TextContent]:
    entities = _engine["entities"]
    try:
        entity_id = _resolve_entity_id(owner, args)
    except LookupError as exc:
        return _text_result(f"brain_entity: {exc}")
    profile = entities.profile(entity_id, as_of=args.get("as_of") or None)
    return _json_result({"ok": True, "profile": profile})


def _tool_timeline(owner: str, args: dict) -> list[TextContent]:
    entities, temporal = _engine["entities"], _engine["temporal"]
    if args.get("entity_id") or args.get("name"):
        try:
            entity_id = _resolve_entity_id(owner, args)
        except LookupError as exc:
            return _text_result(f"brain_timeline: {exc}")
        profile = entities.profile(entity_id)
        return _json_result({"ok": True, "entity_id": entity_id,
                             "timeline": profile.get("timeline", [])})
    events = temporal.timeline(owner, query=str(args.get("query") or ""),
                               limit=_limit(args.get("limit"), 200, 500))
    return _json_result({"ok": True, "timeline": events})


def _tool_facts(owner: str, args: dict) -> list[TextContent]:
    from src.brain import bitemporal
    entity_id = None
    if args.get("entity_id") or args.get("name"):
        try:
            entity_id = _resolve_entity_id(owner, args)
        except LookupError as exc:
            return _text_result(f"brain_facts_as_of: {exc}")
    try:
        view = bitemporal.facts(
            owner, entity_id=entity_id, rel=args.get("rel") or None,
            as_of=args.get("as_of") or None, known_at=args.get("known_at") or None,
            include_closed=args.get("include_closed"),
            limit=_limit(args.get("limit"), 200, 500))
    except ValueError as exc:
        return _text_result(f"brain_facts_as_of: {exc}")
    return _json_result({"ok": True, **view})


def _tool_fact_history(owner: str, args: dict) -> list[TextContent]:
    from src.brain import fact_history
    try:
        view = fact_history.fact_history(
            owner, args.get("subject"), args.get("attribute"),
            limit=_limit(args.get("limit"), 20, 200))
    except ValueError as exc:
        return _text_result(f"brain_fact_history: {exc}")
    return _json_result({"ok": True, **view})


def _tool_neighbors(owner: str, args: dict) -> list[TextContent]:
    notes, entities = _engine["notes"], _engine["entities"]
    path = str(args.get("path") or "").strip()
    scope = str(args.get("scope") or ("notes" if path else "entities"))
    depth = _limit(args.get("depth"), 2, 4)
    if scope == "entities":
        graph = entities.graph(owner)
    else:
        graph = notes.graph(owner, center=path or None, depth=depth)
    return _json_result({"ok": True, "scope": scope, "graph": graph})


async def _tool_graph_ask(owner: str, args: dict) -> list[TextContent]:
    from src.brain import graph_ask
    question = str(args.get("question") or "").strip()
    if not question:
        raise ValueError("`question` is required")
    result = await graph_ask.ask(
        owner, question, plan_only=bool(args.get("plan_only")),
        max_steps=_limit(args.get("max_steps"), 6, 8), top_k=_limit(args.get("top_k"), 6, 12),
        alpha=min(1.0, max(0.0, float(args.get("alpha") if args.get("alpha") is not None else 0.5))))
    return _json_result(result)


def _str_list(value) -> list | None:
    if isinstance(value, str):
        value = [v for v in value.split(",") if v.strip()]
    return [str(v) for v in value] if isinstance(value, list) and value else None


def _tool_canvas_export(owner: str, args: dict) -> list[TextContent]:
    # Called directly, like every other handler here: a worker thread under
    # this stdio server never returned on Windows.
    from src.brain import canvas
    out = canvas.export_canvas(
        owner, scope=str(args.get("scope") or "notes"), center=args.get("center") or None,
        depth=int(args.get("depth", 1) or 0), kinds=_str_list(args.get("kinds")), tags=_str_list(args.get("tags")),
        group_by=args.get("group_by") or None, layout=str(args.get("layout") or "auto"),
        mode=str(args.get("mode") or "file"), limit=_limit(args.get("limit"), 300, 2000),
        save=bool(args.get("save", False)), name=str(args.get("name") or ""))
    if not args.get("include_canvas") and out["stats"]["nodes"] > 40:
        out = {k: v for k, v in out.items() if k != "canvas"}
        out["canvas_omitted"] = "pass include_canvas=true to receive the document inline"
    return _json_result(out)


def _tool_canvas_import(owner: str, args: dict) -> list[TextContent]:
    from src.brain import canvas, vault
    folder = str(args.get("folder") or "Canvas")
    if args.get("undo"):
        return _json_result(canvas.remove_import(owner, str(args.get("name") or ""), folder=folder,
                                                 purge=bool(args.get("purge"))))
    raw = args.get("canvas")
    name = str(args.get("name") or "")
    path = str(args.get("path") or "").strip()
    if raw is None and path:
        full = os.path.expanduser(path)
        if not os.path.isabs(full):
            full = os.path.join(vault.vault_root(owner), *path.replace("\\", "/").split("/"))
        with open(full, "rb") as fh:
            raw = fh.read()
        name = name or os.path.splitext(os.path.basename(full))[0]
    if raw is None:
        raise ValueError("give `canvas` (the document) or `path` (a .canvas file)")
    return _json_result(canvas.import_canvas(owner, raw, name=name or "Canvas", folder=folder,
                                             dry_run=bool(args.get("dry_run")), prune=bool(args.get("prune"))))


def _tool_base(owner: str, args: dict) -> list[TextContent]:
    from src.brain import bases
    if str(args.get("action") or "query") in ("save", "delete") and not owner:
        return _text_result(f"{_OWNER_SCOPE_ERROR}\n(refused: brain_base {args.get('action')})")
    out = bases.run(owner, args)
    if out.get("error"):
        return _text_result(f"brain_base: {out['error']}")
    return _text_result(bases.render_text(out))


def _tool_sync(owner: str, args: dict) -> list[TextContent]:
    report = _engine["vault"].sync(owner, budget_s=25.0)
    return _json_result({"ok": True, "report": report})


def _tool_remember(owner: str, args: dict) -> list[TextContent]:
    from src.brain.remember import remember
    done = remember(owner, args.get("name"), type=str(args.get("type") or "other"),
                    aliases=args.get("aliases") or [], summary=str(args.get("summary") or ""),
                    mentions=args.get("mentions") or [], relations=args.get("relations") or [])
    _mirror_after_write(owner, done["touched"])
    return _json_result({"ok": True, "created": done["created"], "entity": done["entity"],
                         "relations": done["relations"]})


def _mirror_after_write(owner: str, entity_ids) -> None:
    """Write the vault pages of the touched entities; a mirror that fails costs
    the page, never the write (the next sync rebuilds it)."""
    for entity_id in entity_ids:
        try:
            _engine["vault"]._export_single(owner, f"ent:{entity_id}")
        except Exception:  # noqa: BLE001
            pass


def _tool_ratify(owner: str, args: dict) -> list[TextContent]:
    from src.brain import ratified
    if not str(args.get("ref") or "").strip():
        marks = ratified.refs(owner)
        return _json_result({"ok": True, "count": len(marks), "ratified": list(marks.values())})
    if args.get("off"):
        return _json_result({"ok": True, "ratified": False,
                             "removed": ratified.unratify(owner, args.get("ref"))})
    return _json_result({"ok": True, "ratified": True,
                         **ratified.ratify(owner, args.get("ref"), str(args.get("note") or ""))})


def _tool_review(owner: str, args: dict) -> list[TextContent]:
    from src.brain import review
    if not args.get("action"):
        return _json_result({"ok": True, **review.overview(
            owner, soon_days=_limit(args.get("soon_days"), 14, 3650))})
    if not owner:
        return _text_result(f"{_OWNER_SCOPE_ERROR}\n(refused: brain_review {args.get('action')})")
    done = review.resolve(owner, str(args.get("action")), str(args.get("ref") or ""),
                          value=str(args.get("value") or ""),
                          until=args.get("until") if "until" in args else None,
                          note=str(args.get("note") or ""))
    _mirror_after_write(owner, done.get("entities") or [])
    return _json_result({"ok": True, **done})


def _tool_galaxy(owner: str, args: dict) -> list[TextContent]:
    from src.brain import galaxy
    return _json_result({"ok": True, **galaxy.build(
        owner, limit=_limit(args.get("limit"), galaxy.DEFAULT_LIMIT, galaxy.MAX_LIMIT),
        kinds=_str_list(args.get("kinds")))})


_HANDLERS = {
    "brain_search": _tool_search,
    "brain_read_note": _tool_read_note,
    "brain_write_note": _tool_write_note,
    "brain_append_note": _tool_append_note,
    "brain_entity": _tool_entity,
    "brain_timeline": _tool_timeline,
    "brain_facts_as_of": _tool_facts,
    "brain_fact_history": _tool_fact_history,
    "brain_graph_neighbors": _tool_neighbors,
    "brain_graph_ask": _tool_graph_ask,
    "brain_canvas_export": _tool_canvas_export,
    "brain_canvas_import": _tool_canvas_import,
    "brain_base": _tool_base,
    "brain_sync": _tool_sync,
    "brain_remember": _tool_remember,
    "brain_ratify": _tool_ratify,
    "brain_review": _tool_review,
    "brain_galaxy": _tool_galaxy,
}


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    """Dispatch, and never raise — an exception here would kill every other
    tool on this server, not just the one call that failed."""
    if name not in _HANDLERS:
        return _text_result(f"Unknown tool: {name}")
    args = arguments if isinstance(arguments, dict) else {}

    owner = _configured_owner()
    if not owner and name in _WRITE_ACTIONS:
        return _text_result(f"{_OWNER_SCOPE_ERROR}\n(refused: {name})")

    try:
        _ensure_init()
    except Exception as exc:  # noqa: BLE001 - an unimportable engine is a message
        return _text_result(f"Error: the brain could not be loaded: {exc}")

    try:
        result = _HANDLERS[name](owner, args)
        if asyncio.iscoroutine(result):
            result = await result
        return result
    except FileNotFoundError as exc:
        return _text_result(f"{name}: no such note: {exc}")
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
