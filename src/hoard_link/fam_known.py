"""«What is already known»: the memory's answer about the thing on screen, in any app.

The central memory (``mopple_known``) says, for an address or for the text at hand, which people, places and things it
names, their dated facts, the figures that clash with other places, what it was made from and what came of it, what was
noted about it and what is ahead. This module asks it on behalf of a detail view and files what the person adds there::

    from .hoard_link import fam_known
    fam_known.known(uri="hoard://cicero/deck/7", title="Consejo de enero", text=visible_text)
    fam_known.note("hoard://cicero/deck/7", "Pedir el plano nuevo", about="Consejo de enero")
    fam_known.settle("budget", "2.950 €", ["hoard://cicero/deck/7", "hoard://hermes/thread/9"])

    fam_known.install_fastapi(app)      # POST /api/family/known, /known/note, /known/settle and GET /api/family/known.js

An app that already calls ``fam_related.install_fastapi`` has these routes with the same ``scope`` rules, and its
``<hoard-related>`` panels show the answer on top of the list; nothing else to write. ``<hoard-known uri="..."
item-title="..." text-from="#body">`` is the panel on its own (:mod:`hoard_link.known_element`), which also marks in the
page's text the names it knows, without touching the text.

Never raises and never waits long: with no hub or no memory the answer is ``{"ok": False, "reason": ...}``. Answers are
kept :data:`CACHE_S` seconds; a note or a settled figure drops them. Standard library only; starlette is imported by
:func:`install_fastapi`.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable, Iterable, Optional

from . import family as _family

PATH = "/api/family/known"
SCRIPT_PATH = "/api/family/known.js"
PUBLIC_PATHS = (SCRIPT_PATH,)
MEMORY = "mopple"
PARTS = ("names", "facts", "differs", "links", "mentions", "ahead", "notes")
MAX_TEXT = 40_000
CACHE_S = 15.0
FAIL_CACHE_S = 5.0
_CACHE_SIZE = 200
_UNAVAILABLE = frozenset({"hub_down", "app_down", "app_missing", "tool_missing", "unreachable"})

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def forget() -> None:
    """Drop the kept answers."""
    with _lock:
        _cache.clear()


def _call(tool: str, arguments: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    try:
        answer = _family.call(MEMORY, tool, arguments, timeout=timeout_s)
    except Exception as exc:  # noqa: BLE001 - never into a detail view
        return {"ok": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}
    if not isinstance(answer, dict) or not answer.get("ok"):
        kind = str((answer or {}).get("kind") or (answer or {}).get("reason") or "")
        return {"ok": False, "reason": "memory_unavailable" if kind in _UNAVAILABLE or not kind else kind,
                "error": str((answer or {}).get("error") or "")[:300]}
    result = answer.get("result")
    if isinstance(result, dict) and isinstance(result.get("result"), dict) and "ok" not in result:
        result = result["result"]
    if not isinstance(result, dict):
        return {"ok": False, "reason": "memory_error", "error": "the memory answered something else"}
    if result.get("ok") is False:
        return {"ok": False, "reason": str(result.get("kind") or "memory_error"), "error": str(result.get("error") or "")[:300]}
    return result


def known(*, uri: Optional[str] = None, title: Optional[str] = None, text: Optional[str] = None, scope: Any = None,
          parts: Optional[Iterable[str]] = None, limit: int = 6, lang: str = "es", timeout_s: float = 2.5) -> dict[str, Any]:
    """What the memory knows about ``uri``, or about ``title`` and ``text`` as they are on screen (also unsaved)."""
    from .fam_related import ALL_SCOPE, normalize_scope
    arguments: dict[str, Any] = {"lang": "en" if str(lang).lower().startswith("en") else "es"}
    for name, value in (("uri", str(uri or "").strip()), ("title", " ".join(str(title or "").split())[:600]), ("text", str(text or "")[:MAX_TEXT])):
        if value:
            arguments[name] = value
    if len(arguments) == 1:
        return {"ok": False, "reason": "no_query"}
    try:
        wanted = normalize_scope(scope)
    except ValueError as exc:
        return {"ok": False, "reason": "bad_scope", "error": str(exc)}
    if isinstance(wanted, dict):
        arguments["scope"] = wanted
    elif wanted == ALL_SCOPE:
        pass
    chosen = [p for p in (parts or ()) if p in PARTS]
    if chosen:
        arguments["parts"] = chosen
    try:
        arguments["limit"] = max(1, min(30, int(limit)))
    except (TypeError, ValueError):
        arguments["limit"] = 6
    key = hashlib.sha256(json.dumps([_family._hub(), arguments], sort_keys=True, ensure_ascii=False).encode("utf-8", "replace")).hexdigest()
    now = time.monotonic()
    with _lock:
        saved = _cache.get(key)
        if saved and saved[0] > now:
            return {**saved[1], "cached": True}
    answer = _call("mopple_known", arguments, max(0.3, min(float(timeout_s or 2.5), 30.0)))
    with _lock:
        while len(_cache) >= _CACHE_SIZE:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (time.monotonic() + (CACHE_S if answer.get("ok") else FAIL_CACHE_S), answer)
    return answer


def note(uri: str, text: str, *, about: str = "", timeout_s: float = 8.0) -> dict[str, Any]:
    """File a note about ``uri``; it shows from then on wherever that thing is open."""
    done = _call("mopple_note", {"uri": str(uri or ""), "text": str(text or "")[:20_000], "about": str(about or "")[:300]}, timeout_s)
    forget()
    return done


def settle(label: str, value: str, uris: Iterable[str], *, source: str = "", timeout_s: float = 8.0) -> dict[str, Any]:
    """Say which value of a clashing figure holds, for the things that disagree."""
    done = _call("mopple_settle", {"label": str(label or ""), "value": str(value or "")[:300], "uris": [str(u) for u in uris if u][:20],
                                   "source": str(source or "")}, timeout_s)
    forget()
    return done


def install_fastapi(app: Any, *, path: str = PATH, scope: Any = None, script: bool = True, timeout_s: float = 2.5,
                    ask: Optional[Callable[..., dict[str, Any]]] = None, write_note: Optional[Callable[..., dict[str, Any]]] = None,
                    write_settle: Optional[Callable[..., dict[str, Any]]] = None) -> dict[str, Any]:
    """Add the routes to a FastAPI/Starlette app, ahead of any catch-all.

    ``scope``: as in ``fam_related.install_fastapi`` (fixed, or ``scope(request)``, which may decline). ``ask``,
    ``write_note`` and ``write_settle`` replace :func:`known`, :func:`note` and :func:`settle` (the memory answers itself)."""
    try:
        from starlette.responses import JSONResponse, Response
    except Exception:  # noqa: BLE001
        return {"installed": False, "path": path, "error": "starlette is not installed"}
    import asyncio

    from .fam_related import DECLINE, Declined
    asked, noted, settled = ask or known, write_note or note, write_settle or settle

    async def body_of(request: Any) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        return body if isinstance(body, dict) else {}

    def answer(body: dict[str, Any]) -> Any:
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    def scope_for(request: Any, body: dict[str, Any]) -> Any:
        try:
            return scope(request) if callable(scope) else scope if scope is not None else body.get("scope")
        except Declined:
            return DECLINE

    async def known_route(request: Any) -> Any:
        body = await body_of(request)
        wanted = scope_for(request, body)
        if wanted is DECLINE:
            return answer({"ok": False, "reason": "declined"})
        parts = body.get("parts") if isinstance(body.get("parts"), list) else None
        return answer(await asyncio.to_thread(
            asked, uri=str(body.get("uri") or ""), title=str(body.get("title") or ""), text=str(body.get("text") or ""), scope=wanted, parts=parts,
            limit=body.get("limit") or 6, lang=str(body.get("lang") or "es"), timeout_s=timeout_s))

    async def note_route(request: Any) -> Any:
        body = await body_of(request)
        if scope_for(request, body) is DECLINE:
            return answer({"ok": False, "reason": "declined"})
        return answer(await asyncio.to_thread(noted, str(body.get("uri") or ""), str(body.get("text") or ""), about=str(body.get("about") or "")))

    async def settle_route(request: Any) -> Any:
        body = await body_of(request)
        uris = body.get("uris") if isinstance(body.get("uris"), list) else []
        return answer(await asyncio.to_thread(settled, str(body.get("label") or ""), str(body.get("value") or ""), uris, source=str(body.get("source") or "")))

    async def script_route(_request: Any) -> Any:
        from .known_element import KNOWN_JS
        return Response(KNOWN_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    routes = getattr(getattr(app, "router", None), "routes", None)
    if isinstance(routes, list) and any(getattr(r, "path", None) == path for r in routes):
        return {"installed": True, "path": path, "already": True}
    before = len(routes) if isinstance(routes, list) else 0
    app.add_route(path, known_route, methods=["POST"], include_in_schema=False)
    app.add_route(path + "/note", note_route, methods=["POST"], include_in_schema=False)
    app.add_route(path + "/settle", settle_route, methods=["POST"], include_in_schema=False)
    if script:
        app.add_route(SCRIPT_PATH, script_route, methods=["GET"], include_in_schema=False)
    if isinstance(routes, list) and len(routes) > before:
        ours = routes[before:]
        del routes[before:]
        routes[0:0] = ours
    return {"installed": True, "path": path, "script": SCRIPT_PATH if script else None}


__all__ = ["PATH", "SCRIPT_PATH", "PUBLIC_PATHS", "PARTS", "known", "note", "settle", "forget", "install_fastapi"]
