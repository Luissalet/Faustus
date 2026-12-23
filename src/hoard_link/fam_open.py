"""«Family links»: open a ``hoard://<app>/<type>/<id>`` URI from any app's page, and name it.

Every item the family keeps in the central memory has a URI. They show up as dead text in many places (the assistant's
answers, notes, minutes, descriptions, the Agora). The Hub knows where each one lives (``GET /api/open``) and can open
it in the owning app's usual window (``POST /api/open``), but it refuses browser calls from another origin, so a page
asks its own server, which relays with the app's token. This module is that relay, plus a cheap «what is it» lookup::

    from .hoard_link import fam_open
    fam_open.open_target("hoard://kafka/document/41", "page:3")
    # {"ok": True, "url": "http://127.0.0.1:5200/#/documentos/41?p=3", "app": "kafka", "state": "running",
    #  "exact": True, "via": "hub"}                       (full=True adds uri, locator, app_name, action, note)
    fam_open.open_in_app("hoard://kafka/document/41", start=True)   # the Hub's POST /api/open, relayed
    fam_open.describe("hoard://kafka/document/41")
    # {"ok": True, "uri", "app", "kind", "id", "locator", "title": "Lease 2026" | None, "app_name": "Kafka's Hoard" | None,
    #  "known": True, "reason": None}

    fam_open.install_fastapi(app)   # GET/POST /api/family/open, GET /api/family/open/describe, GET /api/family/uri-links.js

and in the page ``<script type="module" src="/api/family/uri-links.js"></script>`` then either
``<hoard-links>...text with hoard:// URIs...</hoard-links>`` or ``hoardLinks.enhance(element)`` (the script lives in
:mod:`hoard_link.uri_links_element`; its Node copy is ``js/hoard-commons/uri-links.js``; the Node twin of this module is
``js/hoard-commons/fam-open.js``).

:func:`open_target` is what ``fam_related.open_target`` runs (the «Related across the family» panel opens through it).

Never raises and never waits long: the hub gets ``timeout_s`` (1.5 s by default); :func:`describe` gives the memory
:data:`DESCRIBE_TIMEOUT_S` in a daemon thread of its own (at most :data:`MAX_INFLIGHT` at once, then ``reason: "busy"``)
and keeps answers :data:`DESCRIBE_CACHE_S` seconds (a miss or a failure :data:`DESCRIBE_FAIL_CACHE_S`). Without the
memory, ``describe`` still answers the app and type read from the URI (``known: False``). Standard library only;
``starlette`` is imported only by :func:`install_fastapi`.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote, urlsplit

from . import fam_know as _know
from . import family as _family
from ._hubclient import fetch as _fetch

OPEN_PATH = "/api/family/open"
DESCRIBE_SUFFIX = "/describe"
SCRIPT_PATH = "/api/family/uri-links.js"
#: what a session guard must let through for the script to load (the JSON routes stay behind it)
OPEN_PUBLIC_PATHS = (SCRIPT_PATH,)

#: the Hub's grammar for a family URI (``hoard_link/hub/open_uri.py`` ``URI_RE``)
URI_RE = re.compile(r"^hoard://([a-z0-9][a-z0-9_-]{0,63})/([^#\s]+)(?:#(.*))?$")
MAX_URI = 2048
MAX_LOCATOR = 512
MAX_TITLE = 200
DEFAULT_TIMEOUT_S = 1.5
#: how long :func:`describe` waits for the memory (it runs while a link is on screen: short)
DESCRIBE_TIMEOUT_S = 1.2
DESCRIBE_CACHE_S = 300.0
DESCRIBE_FAIL_CACHE_S = 15.0
APPS_CACHE_S = 60.0
FAIL_CACHE_S = 5.0
#: how long :func:`open_in_app` waits for the hub, which may start the app first (``start: true``)
START_TIMEOUT_S = 45.0
MAX_INFLIGHT = 8
_CACHE_SIZE = 512
_HTTP = re.compile(r"^https?://\S+$", re.IGNORECASE)
_PASS_STATUS = frozenset({200, 400, 401, 403, 404, 409, 502})

_lock = threading.Lock()
_apps_cache: dict[str, tuple[float, dict]] = {}
_describe_cache: dict[tuple, tuple[float, dict]] = {}
_slots = threading.BoundedSemaphore(MAX_INFLIGHT)


# ---------------------------------------------------------------------------------------------------------------------
# the URI
# ---------------------------------------------------------------------------------------------------------------------

def parse(uri: Any) -> Optional[dict[str, Any]]:
    """``{"uri", "app", "kind", "id", "locator"}`` of a family URI (``uri`` without its ``#fragment``; ``locator`` is
    the decoded fragment or ``None``); ``None`` when it is not one (the Hub's own grammar, at most :data:`MAX_URI`
    characters). ``kind`` is the first path segment and ``id`` the rest (``""`` for ``hoard://app/kind``)."""
    text = str(uri if uri is not None else "").strip()
    if not text or len(text) > MAX_URI:
        return None
    match = URI_RE.match(text)
    if not match:
        return None
    body = match.group(2)
    kind, _, rest = body.partition("/")
    fragment = match.group(3)
    return {"uri": f"hoard://{match.group(1)}/{body}", "app": match.group(1), "kind": unquote(kind),
            "id": unquote(rest), "locator": unquote(fragment) if fragment else None}


_SEG = "[^\\s/#<>\"'`()\\[\\]{}|\\\\^«»“”]+"
#: a family URI inside free text (the browser script ``uri-links.js`` uses the same expression)
TEXT_URI_RE = re.compile(r"(?<![A-Za-z0-9_.+-])hoard://([a-z0-9][a-z0-9_-]{0,63})/(" + _SEG + "(?:/" + _SEG + r")+)"
                         r"(?:#([^\s<>\"'`()\[\]{}|\\^«»“”]*))?")
_TRAILING = re.compile(r"[.,;:!?…*~]+$")
_TEXT_URI_SHAPE = re.compile(r"^hoard://[a-z0-9][a-z0-9_-]{0,63}/[^/]+/.")


def _decode(text: str) -> str:
    try:
        return unquote(text, errors="strict")
    except UnicodeDecodeError:
        return text


def find_uris(text: Any) -> list[dict[str, Any]]:
    """Every family URI written in ``text``: ``[{"uri", "locator", "start", "end"}]`` (``uri`` without its fragment,
    ``locator`` decoded or None, ``start``/``end`` the span in ``text``). Trailing punctuation (``.,;:!?…*~``) is not
    part of a URI; a URI needs ``hoard://<app>/<type>/<id>`` and at most :data:`MAX_URI` characters. The browser
    script finds exactly the same ones."""
    value = str(text if text is not None else "")
    out: list[dict[str, Any]] = []
    if "hoard://" not in value:
        return out
    for match in TEXT_URI_RE.finditer(value):
        raw = _TRAILING.sub("", match.group(0))
        if raw.endswith("#"):
            raw = raw[:-1]
        if len(raw) > MAX_URI:
            continue
        uri, hash_, fragment = raw.partition("#")
        if not _TEXT_URI_SHAPE.match(uri):
            continue
        out.append({"uri": uri, "locator": _decode(fragment) if hash_ and fragment else None,
                    "start": match.start(), "end": match.start() + len(raw)})
    return out


def _locator(value: Any) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    return text[:MAX_LOCATOR] if text else None


# ---------------------------------------------------------------------------------------------------------------------
# the hub
# ---------------------------------------------------------------------------------------------------------------------

def forget() -> None:
    """Drop the cached app list and descriptions (tests; a page that knows the memory changed)."""
    with _lock:
        _apps_cache.clear()
        _describe_cache.clear()


def apps(timeout_s: float = DEFAULT_TIMEOUT_S, *, fetch: Optional[Callable[..., Any]] = None) -> dict[str, dict[str, str]]:
    """``{app_id: {"name", "url"}}`` from the hub's app list, kept :data:`APPS_CACHE_S` seconds ({} when unknown)."""
    try:
        hub = _family._hub()
        now = time.monotonic()
        with _lock:
            saved = _apps_cache.get(hub)
            if saved and saved[0] > now:
                return saved[1]
        if timeout_s <= 0:
            return {}
        status, body = (fetch or _fetch)(hub + "/api/apps", timeout=max(0.2, float(timeout_s)), headers=_family._headers())
        listing: dict[str, dict[str, str]] = {}
        if status == 200 and isinstance(body, dict) and isinstance(body.get("apps"), list):
            for row in body["apps"]:
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    url = str(row.get("url") or "").rstrip("/")
                    listing[row["id"].lower()] = {"name": str(row.get("name") or row["id"]),
                                                  "url": url if _HTTP.match(url) else ""}
        with _lock:
            _apps_cache[hub] = (now + (APPS_CACHE_S if listing else FAIL_CACHE_S), listing)
        return listing
    except Exception:  # noqa: BLE001 - the contract: never raise
        return {}


def _note(value: Any) -> Optional[dict[str, str]]:
    if isinstance(value, dict) and isinstance(value.get("es"), str) and isinstance(value.get("en"), str):
        return {"es": value["es"][:300], "en": value["en"][:300]}
    return None


def open_target(uri: Any, locator: Any = None, *, timeout_s: float = DEFAULT_TIMEOUT_S, full: bool = False,
                fetch: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    """Where to open ``uri`` (at ``locator`` when given): ``{ok, url, app, state, exact, via}``.

    Asks the hub (``GET /api/open?uri=&locator=``) with this app's token, because the hub refuses browser calls from
    other origins. When the hub has no such route or cannot say, falls back to the app's own address from the hub's
    app list (``exact: False``, ``via: "app"``). ``{ok: False, reason}`` when neither knows (``no_uri``,
    ``no_target``, ``error``). Only ``http(s)`` addresses are ever returned.

    ``full=True`` adds ``uri``, ``locator``, ``app_name``, ``action`` (``open`` | ``start`` | ``unavailable``, or
    ``open`` when only the app's address is known), ``note`` (``{es, en}`` or None) and ``reason`` as the hub says
    them; a URI the hub rejects answers ``reason: "bad_uri"``. ``fetch`` replaces the HTTP call (``fam_related`` passes
    its own, so the tests that stand in for it keep working). Never raises."""
    try:
        uri = str(uri or "").strip()
        if not uri:
            return {"ok": False, "reason": "no_uri"}
        locator = _locator(locator)
        app = _app_of(uri)
        hub = _family._hub()
        started = time.monotonic()
        query = "uri=" + quote(uri, safe="") + ("&locator=" + quote(str(locator), safe="") if locator else "")
        status, body = (fetch or _fetch)(f"{hub}/api/open?{query}", timeout=max(0.2, float(timeout_s)),
                                         headers=_family._headers())
        if status == 200 and isinstance(body, dict) and _HTTP.match(str(body.get("url") or "")):
            out = {"ok": True, "url": str(body["url"]), "app": str(body.get("app") or app),
                   "state": str(body.get("state") or ""), "exact": bool(body.get("exact")), "via": "hub"}
            if full:
                action = str(body.get("action") or "open")
                out.update(uri=uri, locator=locator, app_name=str(body.get("app_name") or "") or None,
                           action=action if action in ("open", "start", "unavailable") else "open",
                           note=_note(body.get("note")), reason=body.get("reason"))
            return out
        if full and status == 400:
            return {"ok": False, "uri": uri, "app": app, "reason": "bad_uri"}
        known = apps(max(0.2, float(timeout_s) - (time.monotonic() - started)), fetch=fetch).get(app, {})
        if known.get("url"):
            out = {"ok": True, "url": known["url"], "app": app, "state": "unknown", "exact": False, "via": "app"}
            if full:
                out.update(uri=uri, locator=locator, app_name=known.get("name") or None, action="open", note=None,
                           reason="hub_unknown")
            return out
        return {"ok": False, "app": app, "reason": "no_target", **({"uri": uri} if full else {})}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}


def _app_of(uri: str) -> str:
    match = re.match(r"^hoard://([^/?#]+)/", uri, re.IGNORECASE)
    return match.group(1).lower() if match else ""


def page_origin(origin: Any, referer: Any = None) -> dict[str, Any]:
    """Where the page that opens something is, for the way back: what it sends (``window.hoardGestures.here()``:
    ``{page, title, uri, row, scroll}``), or the page the browser names in ``Referer``. ``{}`` when neither says it."""
    if isinstance(origin, dict) and str(origin.get("page") or "").startswith("/"):
        return {k: origin[k] for k in ("page", "title", "uri", "row", "scroll", "view") if origin.get(k)}
    if _HTTP.match(str(referer or "")):
        parts = urlsplit(str(referer))
        if len(parts.path or "/") > 1 or parts.query:          # "/" may be any page of an app that routes with #
            return {"page": (parts.path or "/") + (f"?{parts.query}" if parts.query else "")}
    return {}


def open_in_app(uri: Any, locator: Any = None, *, start: bool = False, mode: str = "window",
                timeout_s: Optional[float] = None, origin: Any = None, title: Any = None) -> dict[str, Any]:
    """Open ``uri`` in the owning app's usual window: the hub's ``POST /api/open {uri, locator, start, mode}``,
    relayed with this app's token. Answers the hub's body plus ``status`` (its HTTP status): ``opened``, ``mode``,
    ``url``, ``exact``, ``action``... A stopped app is only started with ``start=True`` (otherwise ``status: 409``,
    ``code: "not_running"``). ``mode="browser"`` asks for a browser tab,
    ``"page"`` only for the address: the page that asks goes there itself, as on a phone. ``origin``
    (:func:`page_origin`) and ``title`` let the page that opens offer the way back. ``{ok: False, reason: "bad_uri"}`` before
    asking anyone when ``uri`` is not a family URI; ``reason: "hub_unavailable"`` when the hub does not answer.
    ``timeout_s`` defaults to :data:`DEFAULT_TIMEOUT_S` (or :data:`START_TIMEOUT_S` with ``start``). Never raises."""
    try:
        parsed = parse(uri)
        if parsed is None:
            return {"ok": False, "status": 400, "reason": "bad_uri"}
        body: dict[str, Any] = {"uri": str(uri).strip(), "start": bool(start) is True}
        if (loc := _locator(locator)) is not None:
            body["locator"] = loc
        if mode in ("browser", "page"):
            body["mode"] = mode
        if back := page_origin(origin):
            body["origin"] = back
        if title:
            body["title"] = str(title)[:MAX_TITLE]
        wait = float(timeout_s) if timeout_s is not None else (START_TIMEOUT_S if start else DEFAULT_TIMEOUT_S)
        status, answer = _fetch(_family._hub() + "/api/open", body, method="POST", timeout=max(0.2, wait),
                                headers=_family._headers())
        if status is None or not isinstance(answer, dict):
            return {"ok": False, "status": 502, "reason": "hub_unavailable", "uri": body["uri"]}
        out = {k: v for k, v in answer.items() if k not in ("pattern",)}
        if out.get("url") and not _HTTP.match(str(out["url"])):
            out.pop("url")
        out["status"] = status if status in _PASS_STATUS else 502
        out["ok"] = bool(answer.get("ok", status == 200)) and status == 200
        if status == 401:
            out.setdefault("reason", "auth")
        return out
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": 502, "reason": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}


# ---------------------------------------------------------------------------------------------------------------------
# what it is
# ---------------------------------------------------------------------------------------------------------------------

def _from_memory(answer: Any) -> Optional[str]:
    """The title in ``fam_know.where``'s answer (``{ok, result: {title, ...}}``), else None."""
    if not isinstance(answer, dict) or not answer.get("ok"):
        return None
    result = answer.get("result")
    title = result.get("title") if isinstance(result, dict) else None
    title = " ".join(str(title).split()) if isinstance(title, str) else ""
    return title[:MAX_TITLE] or None


def _ask_memory(uri: str, timeout_s: float) -> tuple[str, Optional[str]]:
    """``(reason, title)``: ``("ok", title)``, ``("not_found", None)``, ``("timeout" | "busy" |
    "memory_unavailable", None)``. Runs the memory's ``where`` in a daemon thread so a hung call never holds the page."""
    slots = _slots
    if not slots.acquire(blocking=False):
        return "busy", None
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["answer"] = _know.where(uri, timeout_s=max(1.0, timeout_s))
        except Exception as exc:  # noqa: BLE001
            box["answer"] = {"ok": False, "kind": "client_error", "error": str(exc)}
        finally:
            slots.release()

    thread = threading.Thread(target=work, name="fam-open-describe", daemon=True)
    thread.start()
    thread.join(max(0.05, timeout_s))
    if "answer" not in box:
        return "timeout", None
    answer = box["answer"]
    title = _from_memory(answer)
    if title is not None:
        return "ok", title
    if isinstance(answer, dict) and answer.get("ok"):
        return "not_found", None
    kind = str((answer or {}).get("kind") or "") if isinstance(answer, dict) else ""
    result = (answer or {}).get("result") if isinstance(answer, dict) else None
    if kind == "tool_error" and isinstance(result, dict) and result.get("kind") == "not_found":
        return "not_found", None
    if kind == "timeout":
        return "timeout", None
    return "memory_unavailable", None


def describe(uri: Any, *, timeout_s: float = DESCRIBE_TIMEOUT_S) -> dict[str, Any]:
    """What ``uri`` names, for a link's label: ``{ok, uri, app, kind, id, locator, title, app_name, known, reason}``.

    ``title`` comes from the central memory (``fam_know.where``, one cheap call by URI) and ``app_name`` from the hub's
    app list; both are ``None`` when unknown, and ``known`` says whether the memory has the item. ``reason``: ``None``
    (found), ``"not_found"``, ``"timeout"``, ``"busy"``, ``"memory_unavailable"``. ``{ok: False, reason: "bad_uri"}``
    when ``uri`` is not a family URI. Answers are cached per URI; never raises."""
    try:
        parsed = parse(uri)
        if parsed is None:
            return {"ok": False, "reason": "bad_uri"}
        started = time.monotonic()
        key = (_family._hub(), str(_family.status().get("app") or ""), parsed["uri"])
        now = time.monotonic()
        with _lock:
            saved = _describe_cache.get(key)
            if saved and saved[0] > now:
                return {**saved[1], "locator": parsed["locator"], "cached": True}
        reason, title = _ask_memory(parsed["uri"], max(0.05, float(timeout_s)))
        remaining = float(timeout_s) - (time.monotonic() - started)
        listing = apps(remaining if remaining > 0.2 else 0)
        out = {"ok": True, **parsed, "title": title, "app_name": (listing.get(parsed["app"]) or {}).get("name"),
               "known": reason == "ok", "reason": None if reason == "ok" else reason}
        if reason != "busy":
            ttl = DESCRIBE_CACHE_S if reason == "ok" else DESCRIBE_FAIL_CACHE_S
            with _lock:
                if len(_describe_cache) >= _CACHE_SIZE:
                    _describe_cache.pop(next(iter(_describe_cache)))
                _describe_cache[key] = (now + ttl, {k: v for k, v in out.items() if k != "locator"})
        return out
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}


# ---------------------------------------------------------------------------------------------------------------------
# the routes
# ---------------------------------------------------------------------------------------------------------------------

_installed_script: Optional[str] = None


def installed_script() -> Optional[str]:
    """The address of the «family links» browser script this process serves (after :func:`install_fastapi` with its
    script, or :func:`declare_script`), else None. The assistant's launcher reads it through ``/api/copilot/info``
    (``family_links``) and only then asks for the script, so an app without these routes is never asked."""
    return _installed_script


def declare_script(path: Optional[str] = SCRIPT_PATH) -> None:
    """For an app that serves the script and the routes by its own means (no FastAPI): say where the script is, or
    None to take it back."""
    global _installed_script
    _installed_script = path if isinstance(path, str) and path.startswith("/") and not path.startswith("//") else None


def install_fastapi(app: Any, *, path: str = OPEN_PATH, script: bool = True, timeout_s: float = DEFAULT_TIMEOUT_S,
                    describe_timeout_s: float = DESCRIBE_TIMEOUT_S) -> dict[str, Any]:
    """Add to a FastAPI/Starlette app, ahead of any catch-all the app registered (and, like the rest of its API, behind
    the app's guard middleware):

    * ``GET <path>?uri=&locator=`` → :func:`open_target` with ``full=True`` (resolve; opens nothing),
    * ``POST <path> {uri, locator?, start?, mode?}`` → :func:`open_in_app` (the hub opens it in the app's usual window;
      the HTTP status is the hub's: 409 when the app is stopped and ``start`` was not sent),
    * ``GET <path>/describe?uri=`` → :func:`describe`,
    * ``GET /api/family/uri-links.js`` → the browser script (``script=False`` leaves it out).

    Every answer is JSON with ``Cache-Control: no-store``; a malformed URI is ``400 {ok: False, reason: "bad_uri"}``.
    Returns ``{"installed", "path", "script"}``."""
    try:
        from starlette.responses import JSONResponse, Response
    except Exception:  # noqa: BLE001
        return {"installed": False, "path": path, "error": "starlette is not installed"}
    from .uri_links_element import URI_LINKS_JS
    import asyncio

    headers = {"Cache-Control": "no-store"}

    async def resolve_route(request: Any) -> Any:
        q = request.query_params
        uri = q.get("uri") or ""
        if parse(uri) is None:
            return JSONResponse({"ok": False, "reason": "bad_uri"}, status_code=400, headers=headers)
        body = await asyncio.to_thread(open_target, uri, q.get("locator") or None, timeout_s=timeout_s, full=True)
        return JSONResponse(body, status_code=400 if body.get("reason") == "bad_uri" else 200, headers=headers)

    async def open_route(request: Any) -> Any:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = None
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "reason": "bad_request"}, status_code=400, headers=headers)
        start = payload.get("start") is True
        body = await asyncio.to_thread(open_in_app, payload.get("uri"), payload.get("locator"), start=start,
                                       mode=payload["mode"] if payload.get("mode") in ("browser", "page") else "window",
                                       timeout_s=START_TIMEOUT_S if start else max(timeout_s, 3.0), title=payload.get("title"),
                                       origin=page_origin(payload.get("origin"), request.headers.get("referer")))
        return JSONResponse(body, status_code=int(body.get("status") or 200), headers=headers)

    async def describe_route(request: Any) -> Any:
        uri = request.query_params.get("uri") or ""
        if parse(uri) is None:
            return JSONResponse({"ok": False, "reason": "bad_uri"}, status_code=400, headers=headers)
        body = await asyncio.to_thread(describe, uri, timeout_s=describe_timeout_s)
        return JSONResponse(body, status_code=200, headers=headers)

    async def script_route(request: Any) -> Any:
        return Response(URI_LINKS_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    routes = getattr(getattr(app, "router", None), "routes", None)
    before = len(routes) if isinstance(routes, list) else 0
    app.add_route(path, resolve_route, methods=["GET"], include_in_schema=False)
    app.add_route(path, open_route, methods=["POST"], include_in_schema=False)
    app.add_route(path + DESCRIBE_SUFFIX, describe_route, methods=["GET"], include_in_schema=False)
    if script:
        app.add_route(SCRIPT_PATH, script_route, methods=["GET"], include_in_schema=False)
        # The page's default endpoint is OPEN_PATH: the assistant's panel is only told about the links when both match.
        declare_script(SCRIPT_PATH if path == OPEN_PATH else None)
    if isinstance(routes, list) and len(routes) > before:
        ours = routes[before:]
        del routes[before:]
        routes[0:0] = ours
    return {"installed": True, "path": path, "script": SCRIPT_PATH if script else None}


__all__ = ["OPEN_PATH", "DESCRIBE_SUFFIX", "SCRIPT_PATH", "OPEN_PUBLIC_PATHS", "URI_RE", "MAX_URI", "parse",
           "find_uris", "TEXT_URI_RE", "open_target", "open_in_app", "describe", "apps", "forget", "install_fastapi", "installed_script", "declare_script", "DESCRIBE_TIMEOUT_S",
           "DEFAULT_TIMEOUT_S", "MAX_INFLIGHT"]
