"""Copilot turns from a Hoard: what "this" means and which app tools to offer.

A turn sent from a Hoard's Faustus panel carries the page context (origin app,
view, active objects, unsaved form fields). Two things keep the agent on that
context instead of wandering to desktop windows or other apps:

* ``origin_hint_message`` tells the model, in plain words, that deictic
  references ("this", "here", "what I have open") mean the objects in the
  context, and that it should answer from the context when it suffices and use
  the origin app's own tools to read or change them.
* ``origin_app_tools`` finds the connected MCP server of the origin app and
  returns its read tools (``*_get``, lists, status/overview, search) so they are
  offered in the turn even when tool retrieval would not pick them. A canvas
  with a verified data space also gets its own editing tools.

The turn also uses native edit receipts to stop consecutive rejected writes to
its open canvas. These helpers never dispatch a tool.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import math
import os
import re
import time
import unicodedata
from threading import Lock
from typing import Any, Callable, Dict, Iterable, Mapping, NamedTuple, Optional, Set

#: Read tools offered up front for the origin app (the rest stay reachable
#: through ``lookup_tools``).
ORIGIN_TOOL_LIMIT = 12

_CANVAS_TOOLS = {
    "app_project_canvas_view",
    "app_project_selection",
    # Layout and appearance on the selected pieces (material, size, scroll, pinning, nesting): the same
    # operations as the canvas handles. Without it in the first round the model patches HTML instead.
    "app_project_canvas_operate",
    "app_project_canvas_edit",
    "app_project_edit_source",
    "app_project_patch",
}

_CANVAS_EDITS = (_CANVAS_TOOLS - {"app_project_canvas_view", "app_project_selection"}) | {
    "app_project_update",
    "app_project_edit_template_data",
}
# Native application errors can lack a diagnostic ID when the browser turn
# identifier did not reach the tool. A transport or approval failure is not
# an application rejection.
_CANVAS_REJECTION_CODES = {
    "form_control_removed", "literal_match", "no_source_change", "source_position",
    "invalid_html", "invalid_match", "invalid_path", "invalid_text",
    "unsupported_file", "not_found", "conflict",
}

_READ = {"get": 0, "show": 0, "detail": 0, "view": 0, "status": 1, "overview": 1, "summary": 1, "dashboard": 1,
         "list": 2, "search": 2, "find": 2, "query": 2}
_WRITE = {"set", "update", "patch", "delete", "remove", "create", "add", "import", "apply", "run", "start", "stop",
          "send", "save", "write", "edit", "move", "rename", "mark", "archive", "clear", "reset", "upload"}


def _norm(text: Any) -> str:
    """'Kafka's Hoard' -> 'kafka'; 'phileas_hoard' -> 'phileas'; 'Dürer's Hoard' -> 'durer'."""
    value = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()
    value = re.sub(r"['’]s\b", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    words = [w for w in value.split() if w not in {"hoard", "the", "s"}]
    return "".join(words)


def origin_of(context: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    origin = (context or {}).get("origin") if isinstance(context, Mapping) else None
    return dict(origin) if isinstance(origin, Mapping) else {}


def _family(sid: str, name: Any, keys: Set[str]) -> bool:
    """The server is that app, or another instance of it ("Tantalus QA", "tantalus-b")."""
    return any(_norm(value) == key or _norm(value).startswith(key) for value in (sid, name) for key in keys)


def _origin_family(servers: Mapping[str, Any], context: Optional[Mapping[str, Any]]) -> list[str]:
    origin = origin_of(context)
    keys = {_norm(origin.get("tool_server_id")), _norm(origin.get("app_id")), _norm(origin.get("app_name"))} - {""}
    return [sid for sid, name in servers.items() if keys and _family(sid, name, keys)]


def _resolve_origin_server(
    servers: Mapping[str, Any],
    context: Optional[Mapping[str, Any]],
    spaces: Optional[Callable[[Iterable[str]], Mapping[str, str]]],
) -> tuple[Optional[str], bool]:
    """Return the server and whether it reported the panel's data space."""
    family = _origin_family(servers, context)
    space = str(origin_of(context).get("data_space_id") or "").strip()
    known: Mapping[str, str] = {}
    if family and space and spaces is not None:
        try:
            known = spaces(family) or {}
        except Exception:  # noqa: BLE001 - an unreachable app only means no match
            known = {}
    same = [sid for sid in family if space and known.get(sid) == space]
    if len(same) == 1:
        return same[0], True
    if len(family) == 1 and not known.get(family[0]):
        return family[0], False
    return None, False


def find_origin_server(servers: Mapping[str, Any], context: Optional[Mapping[str, Any]],
                       spaces: Optional[Callable[[Iterable[str]], Mapping[str, str]]] = None) -> Optional[str]:
    """Identify the connected instance serving this panel.

    Multiple instances need one positive data-space match. A sole instance
    with unknown data space remains usable by existing callers.
    """
    return _resolve_origin_server(servers, context, spaces)[0]


#: The MCP server of the Hoard a panel turn comes from, for the rest of that turn
#: (``lookup_tools`` lists its matches first). Task-local like the turn itself.
_ORIGIN_SERVER: contextvars.ContextVar = contextvars.ContextVar("hoard_origin_server", default="")


_CANVAS_TARGET: contextvars.ContextVar[Optional[tuple[str, frozenset[str]]]] = (
    contextvars.ContextVar("hoard_canvas_target", default=None)
)
#: (first-round diagnosis, origin server) of this panel turn; the server never leaves the process.
_PANEL_TOOLS: contextvars.ContextVar[Optional[tuple[dict, str]]] = contextvars.ContextVar("hoard_panel_tools", default=None)


class _SpaceObservation(NamedTuple):
    space: str
    session: Any
    timed_out: bool = False
    closed_server: Optional[str] = None


class _PanelOffer(NamedTuple):
    context: Optional[Mapping[str, Any]]
    servers: Mapping[str, Any]
    offered: frozenset[str]
    observations: Mapping[str, _SpaceObservation]


_PANEL_OFFER: contextvars.ContextVar[Optional[_PanelOffer]] = contextvars.ContextVar("hoard_panel_offer", default=None)


def current_origin_server() -> str:
    return _ORIGIN_SERVER.get() or ""


def _panel_tools_diagnosis(servers: Mapping[str, Any], context: Optional[Mapping[str, Any]],
                           server: Optional[str], offered: Optional[Iterable[str]],
                           spaces: Callable[[Iterable[str]], Mapping[str, str]], *,
                           timed_out: frozenset[str] = frozenset(),
                           closed_sessions: frozenset[str] = frozenset()) -> dict:
    """Whether the canvas edit tools were offered in the first round and, if not, why.
    Only a reason code and a count: no names, paths or ids."""
    family = _origin_family(servers, context)
    offered = set(offered or ())
    pinned = bool(server) and any(f"mcp__{server}__{name}" in offered for name in _CANVAS_EDITS)
    view = context.get("view") if isinstance(context, Mapping) else None
    route = view.get("route") if isinstance(view, Mapping) else None
    space = str(origin_of(context).get("data_space_id") or "").strip()
    if pinned:
        reason = "ok"
    elif not (isinstance(route, str) and route.startswith("/canvas/")):
        reason = "route_not_canvas"
    elif not _has_canvas_project(context):
        reason = "no_active_project"
    elif not family:
        reason = "no_app_server"
    elif not space:
        reason = "panel_without_data_space"
    else:
        known = spaces(family)  # the lookup this turn's origin was chosen with
        if sum(1 for sid in family if known.get(sid) == space) > 1:
            reason = "several_servers_match"
        elif any(known.get(sid) == space for sid in family):
            reason = "edit_tools_not_published"
        elif not known and closed_sessions.intersection(family):
            reason = "data_space_session_closed"
        elif not known and timed_out.intersection(family):
            reason = "data_space_timeout"
        elif len(family) > 1:
            reason = "several_servers_unverified"
        elif family[0] not in known:
            reason = "data_space_unanswered"
        else:
            reason = "data_space_mismatch"
    return {"type": "panel_tools", "edit_tools": pinned, "reason": reason, "candidates": len(family)}


def current_panel_tools() -> Optional[dict]:
    """The first-round diagnosis of this panel turn, if it is one."""
    held = _PANEL_TOOLS.get()
    return dict(held[0]) if held else None


def panel_tools_event(schemas: Optional[Iterable[Any]]) -> Optional[dict]:
    """The diagnosis checked against the tool schemas the first round really sends."""
    held = _PANEL_TOOLS.get()
    if not held:
        return None
    diagnosis, server = dict(held[0]), held[1]
    names = set()
    for row in schemas or ():
        function = row.get("function") if isinstance(row, Mapping) else None
        name = (function or row).get("name") if isinstance(function or row, Mapping) else None
        if isinstance(name, str):
            names.add(name)
    sent = bool(server) and any(f"mcp__{server}__{name}" in names for name in _CANVAS_EDITS)
    if sent:
        diagnosis.update(edit_tools=True, reason="ok")
    elif diagnosis["edit_tools"]:
        diagnosis.update(edit_tools=False, reason="edit_tools_filtered")
    return diagnosis


def has_panel_tool_offer() -> bool:
    """Whether this turn will check the origin's first-round tool offer."""
    return _PANEL_OFFER.get() is not None


def panel_edit_shape_origin() -> str:
    """The origin connector of an explicit panel turn on an open canvas."""
    target = _CANVAS_TARGET.get()
    return target[0] if _PANEL_OFFER.get() is not None and target else ""


def has_panel_canvas_project() -> bool:
    """Whether the current request started from an open application canvas."""
    offer = _PANEL_OFFER.get()
    return offer is not None and _has_canvas_project(offer.context)


def finalize_panel_tool_offer(manager: Any) -> frozenset[str]:
    """Decide which origin editing tools cannot be offered in the first round."""
    offer = _PANEL_OFFER.get()
    if offer is None:
        return frozenset()
    connections = getattr(manager, "_connections", {}) or {}
    servers = {sid: (connections.get(sid) or {}).get("name", sid)
               for sid in getattr(manager, "_tools", {}) or {}}
    # An already prepared schema may survive disconnection or a renamed connector.
    for sid in _origin_family(offer.servers, offer.context):
        servers[sid] = offer.servers[sid]
    family = _origin_family(servers, offer.context)
    known = current_origin_data_spaces(manager, offer.observations, family)

    def spaces(_ids: Iterable[str]) -> Mapping[str, str]:
        return known

    server, verified = _resolve_origin_server(servers, offer.context, spaces)
    allowed = server if verified and _has_canvas_project(offer.context) else None
    sessions = getattr(manager, "_sessions", {}) or {}
    timed_out = frozenset(
        sid for sid in family if (observed := offer.observations.get(sid))
        and observed.timed_out and sessions.get(sid) is observed.session
    )
    closed_sessions = frozenset(
        sid for sid in family if (observed := offer.observations.get(sid))
        and observed.closed_server is not None
        and (sid not in sessions or sessions[sid] is observed.session)
    )
    diagnosis = _panel_tools_diagnosis(
        servers, offer.context, allowed, offer.offered, spaces,
        timed_out=timed_out, closed_sessions=closed_sessions,
    )
    _PANEL_TOOLS.set((diagnosis, allowed or ""))
    return frozenset(f"mcp__{sid}__{name}" for sid in family if sid != allowed for name in _CANVAS_EDITS)


def remember_origin_server(manager: Any, context: Optional[Mapping[str, Any]],
                           offered: Optional[Iterable[str]] = None, *,
                           data_spaces: Optional[Callable[[Iterable[str]], Mapping[str, str]]] = None,
                           observations: Optional[Mapping[str, _SpaceObservation]] = None) -> str:
    """Resolve and keep the origin server for this turn; '' when unknown.

    ``offered`` are tools prepared for the first round. Panel routes retain their
    observations so the loop can decide against the current connector sessions."""
    servers: Mapping[str, Any] = {}
    looked_up: dict = {}

    def spaces(ids: Iterable[str]) -> Mapping[str, str]:
        # One lookup per set of servers for this call: the diagnosis reads what the choice read.
        key = tuple(ids)
        if key not in looked_up:
            looked_up[key] = (data_spaces or server_data_spaces)(key)
        return looked_up[key]

    try:
        connections = getattr(manager, "_connections", {}) or {}
        tools = getattr(manager, "_tools", {}) or {}
        servers = {sid: (connections.get(sid) or {}).get("name", sid) for sid in tools}
        server, verified = _resolve_origin_server(servers, context, spaces)
    except Exception:  # noqa: BLE001
        server, verified = None, False
    _ORIGIN_SERVER.set(server or "")
    diagnosis = None
    offer = None
    if offered is not None and observations is not None:
        # A failed reconnect can remove the candidate and its tool catalogue.
        offer_servers = dict(servers)
        for sid, observed in observations.items():
            if observed.closed_server is not None:
                offer_servers.setdefault(sid, observed.closed_server)
        offer = _PanelOffer(context, offer_servers, frozenset(offered), observations)
    elif offered is not None:
        try:
            diagnosis = (_panel_tools_diagnosis(servers, context, server, offered, spaces), server or "")
        except Exception:  # noqa: BLE001 - a diagnosis never affects the turn
            diagnosis = None
    _PANEL_TOOLS.set(diagnosis)
    _PANEL_OFFER.set(offer)
    target = None
    # A sole connector of the panel's family counts too: its own receipts name the project.
    if server and _has_canvas_project(context):
        projects = frozenset(str(item["object_id"]) for item in context["active_objects"]
                             if isinstance(item, Mapping) and item.get("kind") == "app_project"
                             and item.get("object_id"))
        target = (server, projects, bool(verified))
    _CANVAS_TARGET.set(target)
    return server or ""


def _receipt_object(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, Mapping) else {}


def _short_receipt_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _plain_reason(reason: str, code: str) -> str:
    """The app's reason as plain words: no JSON, no rejection code, no markup characters."""
    text = " ".join(str(reason or "").split())
    if not text or text[0] in "{[" or '":' in text:
        return ""
    if code:
        text = text.replace(code, "")
    text = " ".join(text.translate(str.maketrans("", "", "`{}[]")).split()).strip(" .,;:")
    return text


class CanvasEditRejections:
    """Count application refusals for the open project in one turn.

    With a verified data space the third refusal in a row ends the turn. Either
    way, a refusal that says the app's retry limit was reached ends it, and a turn
    that ends without words after a refusal gets a one-sentence explanation."""

    def __init__(self, server: str, projects: frozenset[str], verified: bool = True):
        self.prefix = f"mcp__{server}__"
        self.projects = projects
        self.verified = verified
        self.attempted = False
        self.rejections: list[tuple[str, str, str, str]] = []

    @classmethod
    def for_turn(cls) -> Optional[CanvasEditRejections]:
        target = _CANVAS_TARGET.get()
        return cls(*target) if target else None

    def tracks(self, tool: str) -> bool:
        return tool.startswith(self.prefix) and tool[len(self.prefix):] in _CANVAS_EDITS

    def observe(self, tool: str, content: str, result: Mapping[str, Any], language: str) -> Optional[str]:
        if not self.tracks(tool):
            return None
        args = _receipt_object(content)
        if str(args.get("id", "")) not in self.projects or args.get("operation") == "plan":
            return None
        if result.get("blocked") or result.get("approval_required") or result.get("effect_not_dispatched"):
            return None
        self.attempted = True
        status = result.get("exit_code")
        payload = _receipt_object(result.get("structured_content"))
        if not payload:
            payload = _receipt_object(result.get("stdout" if status == 0 else "stderr"))
        if status == 0:
            saved_receipt = _receipt_object(payload.get("result")) or payload
            previous, saved = args.get("expected_revision"), saved_receipt.get("revision")
            if previous and saved and saved != previous and saved_receipt.get("changed") is not False:
                self.rejections.clear()
            return None

        code = _short_receipt_text(payload.get("code"), 64)
        reason = _short_receipt_text(payload.get("error"), 220)
        if not status or not code or not reason or payload.get("outcome_unknown"):
            return None
        if code not in _CANVAS_REJECTION_CODES and not (
            payload.get("rejection_id") or payload.get("diagnostic_unavailable") is True
        ):
            return None
        name = tool[len(self.prefix):]
        replacements = args.get("replacements")
        first_file = (_receipt_object(replacements[0]).get("file")
                      if isinstance(replacements, list) and replacements else None)
        where = _short_receipt_text(payload.get("file") or first_file or args.get("vsrc") or args.get("path"), 80)
        self.rejections.append((name, where, code, reason))
        if payload.get("retry_limit_reached") is True or (self.verified and len(self.rejections) >= 3):
            return self.explanation(language, stopped=True)
        return None

    _LABELS = {
        "app_project_patch": ("aplicar un parche", "apply a patch"),
        "app_project_edit_source": ("editar el código fuente", "edit the source"),
        "app_project_canvas_edit": ("editar en el lienzo", "edit on the canvas"),
        "app_project_update": ("actualizar los archivos", "update the files"),
        "app_project_edit_template_data": ("editar los campos del proyecto", "edit the project fields"),
    }

    def explanation(self, language: str, *, stopped: bool = False) -> str:
        """One sentence, no codes: what was tried last and why the app refused it."""
        name, where, _code, reason = self.rejections[-1]
        spanish = language == "es"
        label = self._LABELS[name][0 if spanish else 1]
        count = len(self.rejections)
        reason = _plain_reason(reason, _code)
        if spanish:
            location = f" en {where}" if where else ""
            times = f" {count} veces seguidas" if count > 1 else ""
            head = "Detuve el turno sin guardar el cambio" if stopped else "No se guardó el cambio"
            why = f" (motivo: {reason})" if reason else ""
            return f"{head}: intenté {label}{location} y la aplicación lo rechazó{times}{why}."
        location = f" in {where}" if where else ""
        times = f" {count} times in a row" if count > 1 else ""
        head = "I stopped the turn without saving the change" if stopped else "The change was not saved"
        why = f" (reason: {reason})" if reason else ""
        return f"{head}: I tried to {label}{location} and the app refused it{times}{why}."


#: preset id -> monotonic time of the last automatic connection attempt.
_CONNECT_TRIED: Dict[str, float] = {}
#: One automatic attempt per app every this many seconds (an app that is off
#: is not probed again on every turn of its panel).
CONNECT_RETRY_S = 300.0


def _connected_family(manager: Any, keys: Set[str]) -> list:
    connections = getattr(manager, "_connections", {}) or {}
    tools = getattr(manager, "_tools", {}) or {}
    return [sid for sid in tools if _family(sid, (connections.get(sid) or {}).get("name", sid), keys)]


def origin_preset(context: Optional[Mapping[str, Any]], presets: Optional[Iterable[Mapping[str, Any]]] = None) -> str:
    """Id of the connector preset (an installed plugin manifest) of the panel's
    app: by app id or tool server id, else by name; '' when there is none."""
    origin = origin_of(context)
    keys = {_norm(origin.get("tool_server_id")), _norm(origin.get("app_id")), _norm(origin.get("app_name"))} - {""}
    if not keys:
        return ""
    if presets is None:
        try:
            from src import connectors
            presets = connectors.list_presets()
        except Exception:  # noqa: BLE001
            return ""
    rows = [p for p in presets or [] if isinstance(p, Mapping) and p.get("id")]
    for p in rows:
        if _norm(p["id"]) in keys:
            return str(p["id"])
    for p in rows:
        if _norm(p.get("name")) in keys:
            return str(p["id"])
    return ""


async def _internal_post(path: str, body: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """POST to Faustus's own API as the in-process tool layer (admin routes)."""
    import httpx
    from core.constants import internal_api_base
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
    async with httpx.AsyncClient(timeout=90.0, trust_env=False) as client:
        response = await client.post(internal_api_base() + path, json=dict(body),
                                     headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN})
        return response.json() if response.status_code == 200 else None


async def connect_origin_app(manager: Any, context: Optional[Mapping[str, Any]], *,
                             post: Optional[Callable[..., Any]] = None, find: Optional[Callable[..., Any]] = None,
                             connectors_of: Optional[Callable[[str], list]] = None,
                             presets: Optional[Iterable[Mapping[str, Any]]] = None,
                             clock: Callable[[], float] = time.monotonic) -> str:
    """A panel turn from a Hoard whose tools are not connected to Faustus although
    its plugin manifest is installed: connect an available connector or adopt
    the running app, so the turn gets the app's tools. Respect a disabled or
    manually disconnected connector.

    Live 17-10-2026: Silver's Hoard had a manifest but no connector, and its
    copilot answered with nothing but web searches. Returns "connected",
    "adopted" or "" (already connected, no manifest, app not running, or tried a
    moment ago). Never raises: a turn always goes ahead."""
    try:
        from src import connector_discovery

        if not connector_discovery.app_discovery_enabled():
            return ""
        origin = origin_of(context)
        keys = {_norm(origin.get("tool_server_id")), _norm(origin.get("app_id")), _norm(origin.get("app_name"))} - {""}
        if not keys or _connected_family(manager, keys):
            return ""
        preset_id = origin_preset(context, presets)
        if not preset_id:
            return ""
        now = clock()
        if now - _CONNECT_TRIED.get(preset_id, float("-inf")) < CONNECT_RETRY_S:
            return ""
        if connectors_of is None:
            def connectors_of(pid: str) -> list:
                from src import connector_sidecar
                return [e for e in connector_sidecar.list_connectors(redact=True) if e.get("preset_id") == pid]
        existing = connectors_of(preset_id)
        connector = next((e for e in existing
                          if e.get("is_enabled") is not False and not e.get("manually_disconnected")), None)
        if existing and connector is None:
            return ""
        _CONNECT_TRIED[preset_id] = now
        post = post or _internal_post
        if connector is not None:
            result = await post(f"/api/app-connectors/{connector['id']}/connect?automatic=true", {})
            return "connected" if isinstance(result, Mapping) and result.get("connected") else ""
        if find is None:
            from src import connectors
            preset = connectors.get_preset(preset_id)
            if preset is None:
                return ""
            candidate = await connector_discovery.find_app(preset)
        else:
            candidate = await find(preset_id)
        port = int(getattr(candidate, "port", 0) or 0) if candidate is not None else 0
        if not port:
            return ""
        result = await post("/api/app-connectors/adopt", {"port": port, "preset_id": preset_id})
        return "adopted" if isinstance(result, Mapping) and result.get("id") else ""
    except Exception:  # noqa: BLE001 - connecting is a convenience; the turn goes on without it
        import logging
        logging.getLogger(__name__).debug("[hoard-copilot] connecting the origin app failed", exc_info=True)
        return ""



class _SpaceProbe(NamedTuple):
    space: str = ""
    answered: bool = False
    timed_out: bool = False
    session_closed: bool = False


class _SpaceCacheEntry(NamedTuple):
    result: _SpaceProbe
    checked_at: float
    urls: tuple[str, ...]
    session: Any


#: (server ID, probe may use MCP) -> result tied to its HTTP URLs and session
_SPACE_CACHE: Dict[tuple[str, bool], _SpaceCacheEntry] = {}
_SPACE_CACHE_LOCK = Lock()
_SPACE_TTL_S = 600.0
_SPACE_RETRY_S = 15.0
_MCP_SPACE_TOOL = "app_copilot_space_get"
_MCP_SPACE_TIMEOUT_S = 3.0


def _app_urls(env: Mapping[str, Any]) -> list:
    urls = []
    for key, value in (env or {}).items():
        text = str(value or "").strip()
        name = str(key).upper()
        if name.endswith("_URL") and "OPENAPI" not in name and text.startswith(("http://", "https://")):
            base = text.rstrip("/")
            if name == "VITRUVIUS_URL" and not base.endswith("/design"):
                urls.append(base + "/design")
            urls.append(base)
    return urls


def _space_id(info: Any) -> str:
    value = info.get("data_space_id") if isinstance(info, Mapping) else None
    return value.strip() if isinstance(value, str) else ""


def _cached_space(entry, urls, session) -> Optional[_SpaceProbe]:
    if entry is None or entry.urls != urls or entry.session is not session:
        return None
    result = entry.result
    ttl = _SPACE_TTL_S if result.answered and not result.timed_out else _SPACE_RETRY_S
    return result if time.monotonic() - entry.checked_at < ttl else None


def _remember_space(key, previous, urls, session, result):
    entry = _SpaceCacheEntry(result, time.monotonic(), urls, session)
    # A probe without proof must not displace a result published while it was waiting.
    with _SPACE_CACHE_LOCK:
        if result.space or _SPACE_CACHE.get(key) is previous:
            _SPACE_CACHE[key] = entry


def _probe_http_space(urls, fetch) -> _SpaceProbe:
    answered = timed_out = False
    for url in urls:
        try:
            info = fetch(url + "/api/copilot/info")
        except TimeoutError:
            timed_out = True
            continue
        if isinstance(info, Mapping) and info.get("ok") is not False:
            answered = True
            space = _space_id(info)
            if space:
                return _SpaceProbe(space, answered=True)
    return _SpaceProbe(answered=answered, timed_out=timed_out)


def server_data_spaces(server_ids: Iterable[str], env_of: Optional[Callable[[str], Mapping[str, Any]]] = None,
                       fetch: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None) -> Dict[str, str]:
    """Read the identity HTTP endpoint for callers outside the asynchronous panel route."""
    env_of = env_of or _server_env
    fetch = fetch or _fetch_info
    out = {}
    for sid in server_ids:
        key = (sid, False)
        urls = tuple(_app_urls(env_of(sid) or {}))
        previous = _SPACE_CACHE.get(key)
        result = _cached_space(previous, urls, None)
        if result is None:
            result = _probe_http_space(urls, fetch)
            _remember_space(key, previous, urls, None, result)
        if result.space:
            out[sid] = result.space
    return out


def _mcp_space_timeout() -> float:
    try:
        seconds = float(os.environ.get("FAUSTUS_MCP_SPACE_TIMEOUT_S", ""))
    except ValueError:
        return _MCP_SPACE_TIMEOUT_S
    return seconds if math.isfinite(seconds) and seconds > 0 else _MCP_SPACE_TIMEOUT_S


async def _mcp_data_space(session: Any) -> _SpaceProbe:
    """Ask the existing session for its identity without starting or reconnecting an app."""
    from httpx import TimeoutException
    from mcp.shared.exceptions import McpError

    try:
        result = await asyncio.wait_for(session.call_tool(_MCP_SPACE_TOOL, {}), timeout=_mcp_space_timeout())
    except (TimeoutError, TimeoutException):
        return _SpaceProbe(timed_out=True)
    except McpError as exc:
        from src.mcp_manager import mcp_session_closed

        # The SDK reports an expired request read as a protocol error with code 408.
        return _SpaceProbe(timed_out=exc.error.code == 408, session_closed=mcp_session_closed(exc))
    if result.isError:
        return _SpaceProbe()
    payload = getattr(result, "structuredContent", None)
    if payload is None:
        text = [part.text for part in result.content if part.type == "text"]
        if len(text) != 1:
            return _SpaceProbe()
        payload = json.loads(text[0])
    if not isinstance(payload, Mapping) or payload.get("ok") is False:
        return _SpaceProbe()
    body = payload.get("result", payload)
    return _SpaceProbe(_space_id(body), answered=isinstance(body, Mapping))


async def _retry_closed_relay_space(
    manager: Any, sid: str, failed_session: Any, closed: _SpaceProbe,
) -> tuple[Any, _SpaceProbe]:
    session = failed_session
    try:
        if await manager.reconnect_live_relay(sid, failed_session):
            session = manager._sessions.get(sid) or failed_session
            if (session is not failed_session
                    and manager.annotated_readonly_tool_allowed(f"mcp__{sid}__{_MCP_SPACE_TOOL}")):
                return session, await _mcp_data_space(session)
    except Exception:  # noqa: BLE001 - a failed recovery leaves identity unverified
        pass
    return session, closed


def current_origin_data_spaces(manager: Any, observations: Mapping[str, _SpaceObservation],
                               server_ids: Iterable[str]) -> Dict[str, str]:
    """Use a turn's proof only while the same connector session can consume it."""
    sessions = getattr(manager, "_sessions", {}) or {}
    return {sid: observed.space for sid in server_ids if (observed := observations.get(sid))
            and observed.space and sessions.get(sid) is observed.session}


async def prepare_origin_data_spaces(manager: Any, context: Optional[Mapping[str, Any]], *,
                                     allow_mcp: bool = True) -> Dict[str, _SpaceObservation]:
    """Resolve each live candidate once for this turn and retain the session observed."""
    origin = origin_of(context)
    if not str(origin.get("data_space_id") or "").strip():
        return {}
    keys = {_norm(origin.get("tool_server_id")), _norm(origin.get("app_id")), _norm(origin.get("app_name"))} - {""}
    connections = getattr(manager, "_connections", {}) or {}
    tools = getattr(manager, "_tools", {}) or {}
    family = [sid for sid in tools if keys and _family(sid, (connections.get(sid) or {}).get("name", sid), keys)]

    async def probe(sid):
        name = (connections.get(sid) or {}).get("name", sid)
        session = (getattr(manager, "_sessions", {}) or {}).get(sid)
        if session is None:
            return sid, None
        try:
            read_only = getattr(manager, "annotated_readonly_tool_allowed", None)
            fallback = bool(allow_mcp and read_only and read_only(f"mcp__{sid}__{_MCP_SPACE_TOOL}"))
            key = (sid, fallback)
            urls = await asyncio.to_thread(lambda: tuple(_app_urls(_server_env(sid) or {})))
            previous = _SPACE_CACHE.get(key)
            result = _cached_space(previous, urls, session)
            if result is None:
                result = await asyncio.to_thread(_probe_http_space, urls, _fetch_info)
                if (getattr(manager, "_sessions", {}) or {}).get(sid) is not session:
                    return sid, None
                if not result.space and fallback:
                    try:
                        reply = await _mcp_data_space(session)
                    except Exception:  # noqa: BLE001 - an unresolved identity is never proof
                        reply = _SpaceProbe()
                    if reply.session_closed:
                        session, reply = await _retry_closed_relay_space(manager, sid, session, reply)
                        if reply.session_closed:
                            return sid, _SpaceObservation("", session, closed_server=name)
                    result = reply if reply.space else _SpaceProbe(
                        answered=result.answered or reply.answered,
                        timed_out=result.timed_out or reply.timed_out,
                    )
                if (getattr(manager, "_sessions", {}) or {}).get(sid) is not session:
                    return sid, None
                _remember_space(key, previous, urls, session, result)
            observed = _SpaceObservation(result.space, session, result.timed_out)
            return sid, observed if result.space or result.timed_out else None
        except Exception:  # noqa: BLE001 - an unresolved identity is never proof
            return sid, None

    return {sid: observed for sid, observed in await asyncio.gather(*(probe(sid) for sid in family)) if observed}


def _server_env(server_id: str) -> Mapping[str, Any]:
    try:
        from core.database import McpServer, SessionLocal
        with SessionLocal() as db:
            row = db.query(McpServer).filter(McpServer.id == server_id).first()
            return json.loads(row.env) if row is not None and row.env else {}
    except Exception:  # noqa: BLE001
        return {}


def _fetch_info(url: str) -> Optional[Mapping[str, Any]]:
    import httpx

    try:
        response = httpx.get(url, timeout=0.8, trust_env=False)
        return response.json() if response.status_code == 200 else None
    except httpx.TimeoutException as exc:
        raise TimeoutError from exc
    except Exception:  # noqa: BLE001
        return None


def _tokens(tool_name: str) -> list:
    return [t for t in re.split(r"[^a-z0-9]+", str(tool_name).lower()) if t]


def _rank(tool_name: str) -> Optional[int]:
    """Read rank of a tool name, or None when it is not a plain read
    (any write verb in the name wins: ``comment_set_status`` is a write)."""
    tokens = _tokens(tool_name)
    if any(t in _WRITE for t in tokens):
        return None
    ranks = [_READ[t] for t in tokens if t in _READ]
    return min(ranks) if ranks else None


def _stems(context: Optional[Mapping[str, Any]]) -> Set[str]:
    """Name stems of what is open: kind 'document' -> {'document', 'doc'}."""
    out: Set[str] = set()
    objects = (context or {}).get("active_objects") if isinstance(context, Mapping) else None
    for obj in objects or []:
        kind = _norm(obj.get("kind")) if isinstance(obj, Mapping) else ""
        if len(kind) >= 3:
            out |= {kind, kind[:3], kind.rstrip("s")}
    return out


def _relevance(tool_name: str, stems: Set[str], app: str) -> int:
    """0: about an open object's kind; 1: the app's own overview; 2: anything else."""
    first = (_tokens(tool_name) or [""])[0]
    if stems and any(first.startswith(st) or (len(first) >= 3 and st.startswith(first)) for st in stems):
        return 0
    if app and first.startswith(app):
        return 1
    return 2


def pick_read_tools(tool_names: Iterable[str], limit: int = ORIGIN_TOOL_LIMIT,
                    context: Optional[Mapping[str, Any]] = None) -> list:
    """The app's plain read tools, those about the open objects first, then the
    app's own status/overview, then the rest; capped at ``limit``."""
    stems = _stems(context)
    origin = origin_of(context)
    app = _norm(origin.get("tool_server_id") or origin.get("app_id") or origin.get("app_name"))
    ranked = sorted({n for n in tool_names if _rank(n) is not None},
                    key=lambda n: (_relevance(n, stems, app), _rank(n), len(n), n))
    return ranked[:max(0, int(limit))]


def _has_canvas_project(context: Optional[Mapping[str, Any]]) -> bool:
    if not isinstance(context, Mapping):
        return False
    view = context.get("view")
    route = view.get("route") if isinstance(view, Mapping) else None
    objects = context.get("active_objects")
    return (
        isinstance(route, str) and route.startswith("/canvas/")
        and isinstance(objects, list)
        and any(isinstance(obj, Mapping) and obj.get("kind") == "app_project" and obj.get("object_id")
                for obj in objects)
    )


def origin_app_tools(manager: Any, context: Optional[Mapping[str, Any]], limit: int = ORIGIN_TOOL_LIMIT, *,
                     spaces: Optional[Callable[[Iterable[str]], Mapping[str, str]]] = None) -> Set[str]:
    """Qualified names of the origin reads and any tools pinned for the open canvas."""
    try:
        connections = getattr(manager, "_connections", {}) or {}
        tools = getattr(manager, "_tools", {}) or {}
        servers = {sid: (connections.get(sid) or {}).get("name", sid) for sid in tools}
        server, verified_space = _resolve_origin_server(servers, context, spaces or server_data_spaces)
        if not server:
            return set()
        names = {t["name"] for t in tools.get(server) or [] if isinstance(t, Mapping) and t.get("name")}
        selected = set(pick_read_tools(names, limit, context))
        if verified_space and _has_canvas_project(context):
            selected.update(names & _CANVAS_TOOLS)
        return {f"mcp__{server}__{name}" for name in selected}
    except Exception:  # noqa: BLE001 - tool selection must never break a turn
        return set()


def _refs_from(tool: str, args: Any, result: Mapping[str, Any]) -> list:
    """Typed references a tool call names: ``*_id`` arguments, and the object a creation returns."""
    refs, seen = [], set()

    def add(kind: str, object_id: Any, title: Any = "") -> None:
        oid = str(object_id or "").strip()
        if oid and oid not in seen and len(oid) <= 200:
            seen.add(oid)
            refs.append({"kind": kind, "object_id": oid, "title": str(title or "")[:200]})

    first = (_tokens(tool) or [""])[0]
    try:
        parsed = json.loads(args) if isinstance(args, str) and args.strip().startswith("{") else args
    except ValueError:
        parsed = None
    if isinstance(parsed, Mapping):
        for key, value in parsed.items():
            if str(key).endswith("_id") and isinstance(value, (str, int)):
                add(str(key)[:-3], value, parsed.get("title") or parsed.get("name"))
    output = result.get("output")
    try:
        body = json.loads(output or "") if isinstance(output, str) else output
    except ValueError:
        body = None
    if isinstance(body, Mapping) and isinstance(body.get("result"), Mapping):
        body = body["result"]
    if isinstance(body, Mapping):
        candidates = [(first, body)] + [(str(k), v) for k, v in body.items() if isinstance(v, Mapping)]
        for kind, item in candidates:
            if item.get("id") and (item.get("title") or item.get("name")):
                add(kind, item.get("id"), item.get("title") or item.get("name"))
    elif isinstance(output, str):
        # A long result arrives cut for the model; its head still names the object.
        head = re.match(r'\s*\{\s*"id"\s*:\s*"([^"]{1,200})"', output)
        title = re.search(r'"(?:title|name)"\s*:\s*"([^"]{1,200})"', output[:2000])
        if head:
            add(first, head.group(1), title.group(1) if title else "")
    if isinstance(output, str):
        # Typed references the Hoards print (hoard://<app>/<kind>/<id>).
        for match in re.finditer(r"hoard://[a-z0-9_-]+/([a-z0-9_-]+)/([A-Za-z0-9_.:-]{1,200})", output[:20000]):
            add(match.group(1), match.group(2))
    return refs[:8]


def note_participation(manager: Any, session_id: str, tool_name: str, args: Any, result: Mapping[str, Any]) -> bool:
    """After a successful MCP call in a Hoard conversation, keep which other app took part and with what."""
    try:
        name = str(tool_name or "")
        if not session_id or not name.startswith("mcp__") or (result or {}).get("exit_code") not in (0, None):
            return False
        _, server, tool = name.split("__", 2)
        connections = getattr(manager, "_connections", {}) or {}
        app = _norm((connections.get(server) or {}).get("name") or server)
        if not app:
            return False
        effect = "read" if _rank(tool) is not None else ("write" if any(t in _WRITE for t in _tokens(tool)) else "read")
        from services.hoard_copilot import get_store
        return get_store().record_participation(session_id, app, server, _refs_from(tool, args, result or {}), effect, tool)
    except Exception:  # noqa: BLE001 - bookkeeping must never break a turn
        return False


def origin_server_note(manager: Any, context: Optional[Mapping[str, Any]], *,
                       spaces: Optional[Callable[[Iterable[str]], Mapping[str, str]]] = None) -> Optional[str]:
    """When the origin app is connected more than once (same tool names on several
    servers), name the server that serves this panel's data space."""
    try:
        connections = getattr(manager, "_connections", {}) or {}
        tools = getattr(manager, "_tools", {}) or {}
        servers = {sid: (connections.get(sid) or {}).get("name", sid) for sid in tools}
        origin = origin_of(context)
        keys = {_norm(origin.get("tool_server_id")), _norm(origin.get("app_id")), _norm(origin.get("app_name"))} - {""}
        family = [sid for sid, name in servers.items() if keys and _family(sid, name, keys)]
        app = str(origin.get("app_name") or origin.get("app_id") or "").strip()
        if not family:
            if not keys:
                return None
            # Live 17-10: with no Silver's Hoard server the copilot spent nine
            # minutes looking for Smogon sets on the web instead of saying so.
            return (f"{app} is not connected to Faustus as a tool server right now, so none of its tools can read or "
                    f"change anything in this turn. Say so plainly and that it is connected from Connectors (or by "
                    f"reopening the panel once the app is running); do not stand in for its tools with web searches "
                    f"or other apps, and do not claim any change was made in {app}.")
        server = find_origin_server(servers, context, spaces or server_data_spaces)
        if len(family) == 1:
            if server:
                return None
            return (f"The {app} tools connected to Faustus (mcp__{family[0]}__*) serve another {app} data space, not this "
                    f"panel's ({origin.get('data_space_id')}). Do not use them to read or change the objects of this "
                    f"panel; say that this {app} is not connected to Faustus as a tool server.")
        if server:
            others = ", ".join(f"mcp__{sid}__*" for sid in family if sid != server)
            return (f"{app} is connected more than once with the same tool names. This panel's data is served by "
                    f"mcp__{server}__* ({servers.get(server, server)}); use those tools for it. "
                    f"{others} belong to other {app} data spaces.")
        return (f"{app} is connected more than once with the same tool names and it is not known which one serves "
                f"this panel; before changing anything, read with each server's status tool and use the one whose "
                f"data space is {origin.get('data_space_id') or 'the panel'}'s, or ask.")
    except Exception:  # noqa: BLE001 - a hint must never break a turn
        return None


def origin_hint_message(context: Optional[Mapping[str, Any]], manager: Any = None, *,
                        spaces: Optional[Callable[[Iterable[str]], Mapping[str, str]]] = None) -> Optional[Dict[str, str]]:
    origin = origin_of(context)
    app = str(origin.get("app_name") or origin.get("app_id") or "").strip()
    if not app:
        return None
    view = (context or {}).get("view") if isinstance(context, Mapping) else None
    has_objects = bool((context or {}).get("active_objects")) if isinstance(context, Mapping) else False
    lines = [
        f"The user is talking to you from the {app} panel, inside that application.",
        "Words like \"this\", \"here\", \"the open one\", \"what I have open\" or \"this document\" refer to the "
        "objects in the Hoard context (active_objects, view and any unsaved editor fields), not to desktop windows, "
        "browser tabs or other applications.",
        "Answer from that context when it is enough. To read more or to change something, use "
        f"{app}'s own tools (find them with lookup_tools if they are not listed). Do not inspect desktop windows "
        "or other apps unless the user asks for them.",
        "For a requested change, call the tools directly, carry out the change and verify the result before the final "
        "reply. Announcing a call or a retry is not executing it; do not end with a promise of what you will do next.",
    ]
    if has_objects:
        refs = [{key: item[key] for key in ("kind", "object_id") if key in item}
                for item in (context or {}).get("active_objects", []) if isinstance(item, Mapping) and item.get("object_id")]
        lines.append("Active object references for this turn (literal tool ID arguments): " + json.dumps(refs, ensure_ascii=False) +
                     ". Copy each complete object_id character for character into the corresponding tool argument; "
                     "never shorten or reconstruct it. A not_found result for a different id does not mean the active "
                     "object is unavailable: compare the argument with these references and retry with the exact id.")
        lines.append("The context objects are identified by their ids, not their titles. If one of them can no longer be read "
                     "(deleted or unavailable), say that it is no longer available and do not act on another object because it "
                     "has the same title or name; ask which one the user means before changing anything else.")
    if not has_objects:
        lines.append("Right now no specific object is open in the app" +
                     (f" (page: {view.get('page')})" if isinstance(view, Mapping) and view.get("page") else "") +
                     "; say so if the user asks what is open.")
    if manager is not None:
        note = origin_server_note(manager, context, spaces=spaces)
        if note:
            lines.append(note)
    return {"role": "system", "content": " ".join(lines)}


__all__ = ["ORIGIN_TOOL_LIMIT", "origin_of", "find_origin_server", "pick_read_tools", "server_data_spaces",
           "origin_app_tools", "origin_server_note", "origin_hint_message", "current_origin_server",
           "remember_origin_server", "note_participation", "connect_origin_app", "origin_preset", "CONNECT_RETRY_S"]
