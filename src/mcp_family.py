"""src/mcp_family.py: one entry per tool when an app was folded into another.

A family app that moved into another one keeps its old identity: its manifest
says `x-family.absorbed_by`, and a compatibility bridge still answers for the
old connector id. The app that took over offers the same tools under its own
connector, so with both connected the catalogue carried every one of those
tools twice (740 of 6,363 on a real installation).

This module works out, from the manifests and the tool definitions, which tool
of the old connector is already offered by its host:

* the same name, or the name the host gave it (`<module>_<name>`), with the
  same parameters. A shared name is not enough: a 3D-map app and the workshop
  that absorbed it both have a `model_compare`, about different things, and the
  old one lives on as `gulliver_model_compare`;
* a tool without parameters proves nothing by its schema, so there the
  descriptions have to agree as well;
* a host tool that takes everything the old one took (a longer list of
  choices, one more optional field) counts as the same tool.

A second kind of repetition is on purpose: the tools every app of the family
carries (its skills, its proposals). They are marked `x-common` where they are
defined, or are word for word the same in many connectors. The catalogue lists
each of them once, as `mcp__family__<tool>`, with the app as an argument; the
call goes to that app's own connector.

What matches becomes an alias: the catalogue shows the host's tool once, and
the old qualified name keeps working, because skills, procedures and saved
tasks name tools by it. What does not match stays with the old connector.

Pure: manifests already loaded and definitions already read; no I/O.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

logger = logging.getLogger(__name__)

#: Schema keys that describe a value for a reader and do not change what a
#: call may send.
_PROSE_KEYS = frozenset({"title", "description", "examples", "example", "$comment", "markdownDescription"})
#: Share of the shorter description's words the other one has to contain for
#: two parameterless tools to be the same tool.
_SAME_TEXT = 0.5
_WORD = re.compile(r"[a-z0-9]{3,}")


def qualified(server_id: str, tool: str) -> str:
    return f"mcp__{server_id}__{tool}"


def split_name(name: Any) -> Tuple[str, str]:
    """`(server_id, tool)` of a qualified MCP name, or two empty strings."""
    parts = str(name or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp" or not parts[1] or not parts[2]:
        return "", ""
    return parts[1], parts[2]


# --- the shape of a call ---------------------------------------------------

def _bare(node: Any, *, properties: bool = False) -> Any:
    """`node` without the prose. Inside `properties` the keys are parameter
    names, and a parameter may well be called `title` or `description`."""
    if isinstance(node, Mapping):
        return {k: _bare(v, properties=(k == "properties" and not properties))
                for k, v in node.items() if properties or k not in _PROSE_KEYS}
    if isinstance(node, (list, tuple)):
        return [_bare(v) for v in node]
    return node


def _canonical(node: Any) -> str:
    return json.dumps(node, sort_keys=True, ensure_ascii=False, default=str)


def _params(schema: Any) -> Dict[str, Any]:
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    return dict(props) if isinstance(props, Mapping) else {}


def _required(schema: Any) -> Set[str]:
    got = schema.get("required") if isinstance(schema, Mapping) else None
    return {str(x) for x in got} if isinstance(got, (list, tuple)) else set()


#: Shapes already worked out, by schema object. Discovery replaces a tool's
#: schema and nobody edits it; the entry keeps the object alive.
_SHAPES: Dict[int, Tuple[Any, str]] = {}
_SHAPES_MAX = 20000


def shape(schema: Any) -> str:
    """What a caller may send, as text to compare: two schemas that only word
    their parameters differently have the same shape."""
    hit = _SHAPES.get(id(schema))
    if hit is not None and hit[0] is schema:
        return hit[1]
    text = _shape(schema)
    if isinstance(schema, dict) and schema:
        if len(_SHAPES) >= _SHAPES_MAX:
            _SHAPES.clear()
        _SHAPES[id(schema)] = (schema, text)
    return text


def _shape(schema: Any) -> str:
    bare = _bare(schema) if isinstance(schema, Mapping) else {}
    bare.setdefault("type", "object")
    bare.setdefault("properties", {})
    if "required" in bare:
        bare["required"] = sorted(str(x) for x in bare["required"] or [])
        if not bare["required"]:
            bare.pop("required")
    return _canonical(bare)


_FLOORS = ("minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties")
_CEILINGS = ("maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties")


def _takes(wide: Any, narrow: Any) -> bool:
    """Whether a value valid for the parameter `narrow` is valid for `wide`."""
    if not isinstance(wide, Mapping) or not isinstance(narrow, Mapping):
        return wide == narrow
    wide, narrow = _bare(wide), _bare(narrow)
    for key in _FLOORS + _CEILINGS:
        limit, had = wide.pop(key, None), narrow.pop(key, None)
        if limit is None:
            continue
        if had is None or (had < limit if key in _FLOORS else had > limit):
            return False
    choices, had = wide.pop("enum", None), narrow.pop("enum", None)
    if choices is not None and (had is None or any(v not in choices for v in had)):
        return False
    wide.pop("default", None)
    narrow.pop("default", None)
    return _canonical(wide) == _canonical(narrow)


def accepts(host_schema: Any, old_schema: Any) -> bool:
    """Whether every call the old tool took is a valid call of the host's."""
    host, old = _params(host_schema), _params(old_schema)
    if not old:
        return not _required(host_schema)
    if not _required(host_schema) <= _required(old_schema):
        return False
    return all(name in host and _takes(host[name], spec) for name, spec in old.items())


def _words(text: Any) -> Set[str]:
    plain = unicodedata.normalize("NFKD", str(text or "").lower())
    return set(_WORD.findall("".join(c for c in plain if not unicodedata.combining(c))))


def _same_text(a: Any, b: Any) -> bool:
    left, right = _words(a), _words(b)
    if not left or not right:
        return left == right
    return len(left & right) >= _SAME_TEXT * min(len(left), len(right))


# --- which app is behind a connector ----------------------------------------

def _app_key(name: Any) -> str:
    """The app a display name stands for: "Gepetto's Hoard · Vulcan's Hoard",
    "Gepetto's Hoard" and "gepetto" are one."""
    text = unicodedata.normalize("NFKD", str(name or "").split("·")[0].lower())
    text = re.sub(r"['’`]s\b", "", "".join(c for c in text if not unicodedata.combining(c)))
    return "".join(c for c in text.replace("hoard", "") if c.isalnum())


def presets_for(names: Mapping[str, str], linked: Mapping[str, str], plugins: Mapping[str, Any]) -> Dict[str, str]:
    """Server id -> preset id. A connector made from a preset says so
    (`linked`); a server added by hand is recognised by its name."""
    by_name: Dict[str, str] = {}
    for pid, plugin in plugins.items():
        for label in (pid, getattr(plugin, "name", "")):
            key = _app_key(label)
            if key:
                by_name.setdefault(key, pid)
    out: Dict[str, str] = {}
    for sid, name in names.items():
        pid = linked.get(sid) or by_name.get(_app_key(name))
        if pid:
            out[sid] = pid
    return out


def absorbed_from(plugins: Mapping[str, Any]) -> Dict[str, Tuple[str, str]]:
    """Preset id -> (host preset id, module) for the apps that were folded
    into another one."""
    out: Dict[str, Tuple[str, str]] = {}
    for pid, plugin in plugins.items():
        owner = (getattr(plugin, "family", None) or {}).get("absorbed_by")
        host = str(owner.get("id") or "") if isinstance(owner, Mapping) else ""
        if host and host != pid:
            out[pid] = (host, str(owner.get("module") or "").rsplit("/", 1)[-1])
    return out


# --- the aliases ------------------------------------------------------------

#: Server id under which the tools every app carries are listed.
FAMILY_SERVER = "family"
FAMILY_LABEL = "Every app"
#: Connectors that have to carry the very same tool, unmarked, before it
#: counts as common to the family.
COMMON_MIN = 5
_HOARD_URI = re.compile(r"hoard://([A-Za-z0-9_-]+)")


@dataclass
class CommonTool:
    """One tool many connectors carry, listed once."""

    name: str
    #: app id -> server id of its connector
    servers: Dict[str, str]
    #: the definition the merged entry is made from
    tool: Mapping[str, Any]
    app_param: str = "app"
    #: other spellings of an app (its display name, the apps it absorbed) -> app id
    spellings: Dict[str, str] = field(default_factory=dict)

    @property
    def qualified_name(self) -> str:
        return qualified(FAMILY_SERVER, self.name)

    def server_for(self, app: Any) -> Optional[str]:
        key = str(app or "").strip()
        return self.servers.get(key) or self.servers.get(self.spellings.get(_app_key(key), ""))

    def definition(self, without: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
        """The entry for the catalogue, leaving out the servers in `without`
        (the user switched the tool off there). None when no app is left."""
        off = set(without)
        apps = sorted(app for app, sid in self.servers.items() if sid not in off)
        if not apps:
            return None
        schema = dict(self.tool.get("input_schema") or {})
        params = _params(schema)
        schema["type"] = "object"
        schema["properties"] = {self.app_param: {"type": "string", "enum": apps,
                                                 "description": "Which app to ask."}, **params}
        required = sorted(_required(schema))
        # A hoard:// address already says whose it is.
        schema["required"] = required if "uri" in required else [self.app_param, *required]
        return {**self.tool, "name": self.name, "input_schema": schema}


@dataclass
class AliasBook:
    """What the catalogue has to know about folded connectors."""

    #: old qualified name -> the host's qualified name
    target: Dict[str, str] = field(default_factory=dict)
    #: old server id -> names of its tools the host offers
    hidden: Dict[str, Set[str]] = field(default_factory=dict)
    #: old server id -> host server id, for every folded connector with a host here
    host_of: Dict[str, str] = field(default_factory=dict)
    #: host's qualified name -> [(old qualified name, old connector's display name)]
    former: Dict[str, List[Tuple[str, str]]] = field(default_factory=dict)
    #: tool name -> the one entry for a tool every app carries
    common: Dict[str, "CommonTool"] = field(default_factory=dict)

    def resolve(self, name: str) -> str:
        return self.target.get(name, name)

    def catalog_name(self, name: str) -> str:
        """The entry of the catalogue that stands for `name`."""
        now = self.resolve(name)
        sid, tool = split_name(now)
        entry = self.common.get(tool)
        return entry.qualified_name if entry is not None and sid in entry.servers.values() else now

    def route(self, name: str, arguments: Any) -> Tuple[str, Any, str]:
        """`(qualified name, arguments, error)` of the call to make. Only a
        tool every app carries changes: its `app` picks the connector."""
        now = self.resolve(name)
        sid, tool = split_name(now)
        entry = self.common.get(tool) if sid == FAMILY_SERVER else None
        if entry is None:
            return now, arguments, ""
        given = dict(arguments) if isinstance(arguments, Mapping) else {}
        app = given.pop(entry.app_param, "")
        if not app:
            found = _HOARD_URI.match(str(given.get("uri") or ""))
            app = found.group(1) if found else ""
        server = entry.server_for(app)
        if server is None:
            return now, arguments, (f"{entry.app_param} must name one of the apps that have {tool}: "
                                    + ", ".join(sorted(entry.servers)))
        return qualified(server, tool), given, ""

    def is_hidden(self, server_id: str, tool: str) -> bool:
        return tool in self.hidden.get(server_id, ())


EMPTY = AliasBook()


def _index(tools: Iterable[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    return {str(t.get("name")): t for t in tools or () if t.get("name")}


def match_tools(old_tools: Iterable[Mapping[str, Any]], host_tools: Iterable[Mapping[str, Any]],
                prefixes: Iterable[str] = ()) -> Dict[str, str]:
    """Old tool name -> name of the host tool that is the same tool."""
    host = _index(host_tools)
    shapes = {name: shape(t.get("input_schema")) for name, t in host.items()}
    by_content: Dict[Tuple[str, str], List[str]] = {}
    for name, tool in host.items():
        by_content.setdefault((shapes[name], " ".join(str(tool.get("description") or "").split())), []).append(name)
    prefixes = [p for p in dict.fromkeys(prefixes) if p]

    def same(old: Mapping[str, Any], name: str, *, exact: bool) -> bool:
        candidate = host.get(name)
        if candidate is None:
            return False
        schema = old.get("input_schema")
        if exact:
            fits = shapes[name] == shape(schema)
        else:
            fits = accepts(candidate.get("input_schema"), schema)
        if not fits:
            return False
        # An unprefixed name shared by both apps ("settings_get") with nothing
        # to send says nothing about what it answers.
        if _params(schema) and exact:
            return True
        return _same_text(old.get("description"), candidate.get("description"))

    out: Dict[str, str] = {}
    for name, old in _index(old_tools).items():
        names = [name, *(f"{p}_{name}" for p in prefixes)]
        found = next((n for n in names if same(old, n, exact=True)), None)
        if found is None:
            text = " ".join(str(old.get("description") or "").split())
            twins = by_content.get((shape(old.get("input_schema")), text), []) if text and _params(
                old.get("input_schema")) else []
            found = twins[0] if len(twins) == 1 else None
        if found is None:
            found = next((n for n in names if same(old, n, exact=False)), None)
        if found is not None:
            out[name] = found
    return out


def renamed_twins(tools: Iterable[Mapping[str, Any]]) -> Dict[str, str]:
    """Tools one app offers under two names: `old_page_move` beside
    `pdf_page_move`, word for word the same. A module that changed its prefix
    kept the old names; three pairs with the same two prefixes make it a
    rename and not a coincidence. Old name -> the name that stays (the shorter
    prefix)."""
    groups: Dict[Tuple[str, str, str], List[str]] = {}
    for name, tool in _index(tools).items():
        prefix, _, rest = name.partition("_")
        text = " ".join(str(tool.get("description") or "").split())
        if rest and text:
            groups.setdefault((rest, text, shape(tool.get("input_schema"))), []).append(name)
    pairs: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    for names in groups.values():
        kept, *others = sorted(names, key=lambda n: (len(n), n))
        for other in others:
            pairs.setdefault((kept.partition("_")[0], other.partition("_")[0]), []).append((other, kept))
    return {old: new for found in pairs.values() if len(found) >= 3 for old, new in found}


def build(catalog: Mapping[str, List[Dict[str, Any]]], names: Mapping[str, str],
          presets: Mapping[str, str], absorbed: Mapping[str, Tuple[str, str]],
          *, preferred: Iterable[str] = ()) -> AliasBook:
    """The alias book for the servers in `catalog` (server id -> definitions).

    Only a host that is in the catalogue can answer for another app: with the
    host missing or switched off, the old connector keeps offering its tools.
    `preferred` server ids win when an app has more than one connector.
    """
    first = set(preferred)
    servers: Dict[str, List[str]] = {}
    for sid in sorted(catalog, key=lambda s: (s not in first, s)):
        if catalog.get(sid) and presets.get(sid):
            servers.setdefault(presets[sid], []).append(sid)
    book = AliasBook()
    for sid, tools in catalog.items():
        for old, new in renamed_twins(tools).items():
            book.target[qualified(sid, old)] = qualified(sid, new)
            book.hidden.setdefault(sid, set()).add(old)
            book.former.setdefault(qualified(sid, new), []).append((qualified(sid, old), str(names.get(sid) or sid)))
    for sid, tools in catalog.items():
        pid = presets.get(sid)
        if not pid or pid not in absorbed or not tools:
            continue
        host_pid, module = absorbed[pid]
        prefixes, seen = [module, pid], {pid}
        while host_pid not in servers and host_pid in absorbed and host_pid not in seen:
            seen.add(host_pid)                       # folded into an app that was folded in its turn
            prefixes.append(host_pid)
            host_pid = absorbed[host_pid][0]
        host_sid = next((s for s in servers.get(host_pid, ()) if s != sid), None)
        if host_sid is None:
            continue
        book.host_of[sid] = host_sid
        for old, new in match_tools(tools, catalog[host_sid], prefixes).items():
            target = qualified(host_sid, new)
            book.target[qualified(sid, old)] = target
            book.hidden.setdefault(sid, set()).add(old)
            book.former.setdefault(target, []).append((qualified(sid, old), str(names.get(sid) or pid)))
    # A host that was itself folded: follow it to the end.
    for old in list(book.target):
        seen, new = {old}, book.target[old]
        while new in book.target and new not in seen:
            seen.add(new)
            new = book.target[new]
        if new != book.target[old]:
            book.former.setdefault(new, []).extend(
                row for row in book.former.get(book.target[old], ()) if row[0] == old)
            book.target[old] = new
    return book


def _alike(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """A call written for `a` works in `b` too."""
    return shape(a.get("input_schema")) == shape(b.get("input_schema")) or accepts(
        b.get("input_schema"), a.get("input_schema"))


def add_common(book: AliasBook, catalog: Mapping[str, List[Dict[str, Any]]], names: Mapping[str, str],
               presets: Mapping[str, str]) -> AliasBook:
    """Fold the tools every app carries into one entry each."""
    rows: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for sid in sorted(catalog):
        for tool in catalog[sid] or ():
            name = str(tool.get("name") or "")
            if name and not book.is_hidden(sid, name):
                rows.setdefault(name, []).append((sid, tool))
    absorbed_labels: Dict[str, List[str]] = {}
    for old, host in book.host_of.items():
        absorbed_labels.setdefault(host, []).extend([presets.get(old, ""), names.get(old, "")])
    for name, found in rows.items():
        marked = [row for row in found if row[1].get("x-common")]
        if len(marked) < 2 and len(found) < COMMON_MIN:
            continue
        pool = marked if len(marked) >= 2 else found
        groups: Dict[Tuple[str, str], List[Tuple[str, Dict[str, Any]]]] = {}
        for row in pool:
            text = "" if row[1].get("x-common") else " ".join(str(row[1].get("description") or "").split())
            groups.setdefault((shape(row[1].get("input_schema")), text), []).append(row)
        model = max(groups.values(), key=len)
        if len(marked) < 2 and len(model) < COMMON_MIN:
            continue
        lead = model[0][1]
        members = [row for row in found if _alike(lead, row[1]) and (
            row[1].get("x-common") or _same_text(lead.get("description"), row[1].get("description")))]
        if len(members) < 2:
            continue
        entry = CommonTool(name=name, servers={}, tool=lead,
                           app_param="app" if "app" not in _params(lead.get("input_schema")) else "family_app")
        for sid, _ in members:
            app = presets.get(sid) or _app_key(names.get(sid)) or sid
            if app in entry.servers:
                continue                                # a second connector of the same app keeps its own entry
            entry.servers[app] = sid
            for label in (app, names.get(sid), *absorbed_labels.get(sid, ())):
                if _app_key(label):
                    entry.spellings.setdefault(_app_key(label), app)
            book.hidden.setdefault(sid, set()).add(name)
            book.former.setdefault(entry.qualified_name, []).append(
                (qualified(sid, name), str(names.get(sid) or app)))
        book.common[name] = entry
    return book


# --- the live book ----------------------------------------------------------

def _manager() -> Any:
    from src.tool_utils import get_mcp_manager
    return get_mcp_manager()


def canonical(name: Any) -> str:
    """The name a tool is offered under today, for a name that may be the one
    of a folded connector. Anything else comes back unchanged. Never raises."""
    text = str(name or "")
    if not text.startswith("mcp__"):
        return text
    try:
        manager = _manager()
        resolve = getattr(manager, "resolve_tool_name", None)
        return str(resolve(text)) if callable(resolve) else text
    except Exception:  # noqa: BLE001 - an alias is a convenience, never a failure
        logger.debug("mcp alias lookup failed for %s", text, exc_info=True)
        return text


def catalog_name(name: Any) -> str:
    """The catalogue's entry for a tool: `canonical`, and for a tool every app
    carries its single entry. For choosing tools; a call needs `canonical`."""
    text = str(name or "")
    if not text.startswith("mcp__"):
        return text
    try:
        book = getattr(_manager(), "alias_book", None)
        return str(book().catalog_name(text)) if callable(book) else text
    except Exception:  # noqa: BLE001
        logger.debug("mcp catalogue lookup failed for %s", text, exc_info=True)
        return text


def catalog_names(names: Optional[Iterable[str]]) -> Optional[Set[str]]:
    """`names` as the catalogue lists them today (None stays None)."""
    return None if names is None else {catalog_name(n) for n in names}


def routed_call(name: Any, content: Any) -> Tuple[str, Any]:
    """A call as it has to be made: today's name and, for a tool every app
    carries, the connector its `app` names. `content` is the JSON text of the
    arguments and comes back as such. A call that cannot be routed is returned
    unchanged, for the manager to answer with what is missing."""
    text = canonical(name)
    if split_name(text)[0] != FAMILY_SERVER:
        return text, content
    try:
        arguments = json.loads(content) if isinstance(content, str) and content.strip() else (content or {})
        target, rest, error = _manager().alias_book().route(text, arguments)
        if error:
            return text, content
        return target, json.dumps(rest, ensure_ascii=False) if isinstance(content, str) else rest
    except Exception:  # noqa: BLE001
        logger.debug("family call could not be routed: %s", text, exc_info=True)
        return text, content


def former_names(name: Any) -> List[str]:
    """The names this tool had in the connectors its app absorbed. A rule, a
    grant or an allowlist written for one of them still means this tool."""
    text = str(name or "")
    if not text.startswith("mcp__"):
        return []
    try:
        book = getattr(_manager(), "alias_book", None)
        return [old for old, _ in book().former.get(text, ())] if callable(book) else []
    except Exception:  # noqa: BLE001
        return []


def host_server(server_id: str) -> str:
    """The connector that answers today for `server_id` (itself, unless its
    app was folded into another one)."""
    try:
        book = getattr(_manager(), "alias_book", None)
        return book().host_of.get(server_id, server_id) if callable(book) else server_id
    except Exception:  # noqa: BLE001
        return server_id


def served_as(item: Mapping[str, Any], app: str) -> bool:
    """Whether a `get_all_tools` row belongs to `app` (lower case), under its
    own connector or as part of the app that took it over."""
    labels = [item.get("server_name"), *(item.get("former_names") or ())]
    return any(str(label or "").casefold().startswith(app) for label in labels)
