"""What was marked with «turn it into …, tonight»: one of the family's own conversions, run while nobody waits for it.

A conversion makes a new thing and leaves the original as it is, so the piece is that new thing. Keeping it changes
nothing more; discarding it takes it out of its app, unless somebody has changed it since. No model of the night takes
part, so these are made even when there is none."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

from src.night import checks, family, store
from src.night.brain import Brain
from src.night.sources import Candidate, Signal

logger = logging.getLogger(__name__)

_ASKED = re.compile(r"^\s*(?:Convertir en|Turn into)\s*:?\s+(.+?)\s*(?:\.\s+.*|\.?)$", re.S | re.I)
POLL_S = 2.0


def wanted(mark: Dict[str, Any]) -> bool:
    return bool((mark.get("ref") or {}).get("uri")) and bool((mark.get("brief") or {}).get("convert") or _ASKED.match(str(mark.get("ask") or "")))


def named(mark: Dict[str, Any]) -> str:
    """The kind of thing a mark asks for in its words («Convertir en: Presentación»), as they say it."""
    said = _ASKED.match(str(mark.get("ask") or "")) if (mark.get("ref") or {}).get("uri") else None
    return said.group(1).strip()[:60] if said else ""


def route_of(uri: str, asked: Dict[str, Any], words: str = "") -> Optional[Dict[str, Any]]:
    """The route that was chosen, or the best one to what was named: a type, or its label in either language."""
    rows = family.routes(uri=uri)
    if asked.get("route"):
        return next((r for r in rows if r.get("id") == asked["route"]), None)
    to = str(asked.get("to") or "").strip().lower()
    if to:
        return next((r for r in rows if to in (str(r.get("to") or "").lower(), str(r.get("to_type") or "").lower())), None)
    said = _ASKED.match(words or "")
    if not said:
        return None
    named = said.group(1).strip().lower()
    alike = [r for r in rows if named in [str(x).lower() for x in (r.get("to_label") or {}).values()]]
    return next((r for r in alike if any(d and str(d) in words for d in (r.get("does") or {}).values())), alike[0] if alike else None)


def candidate(mark: Dict[str, Any]) -> Optional[Candidate]:
    """The marked conversion, or None when the family has no such way and it has to be written instead."""
    if not wanted(mark):
        return None
    uri, asked, ask = mark["ref"]["uri"], dict((mark.get("brief") or {}).get("convert") or {}), str(mark.get("ask") or "")
    if not mark.get("job"):
        route = route_of(uri, asked, ask)
        if route is None:
            return None
        asked = {"route": route["id"], "to": route.get("to"), "label": route.get("to_label") or {}, "does": route.get("does") or {}, "app": route.get("app"),
                 "app_name": route.get("app_name"), "args": asked.get("args") if isinstance(asked.get("args"), dict) else {}}
    row = family.thing(uri) or {}
    return Candidate(key=f"convert:{uri}:{asked.get('route') or asked.get('to')}", source="mark", title=str(row.get("title") or mark.get("title") or uri)[:120], missing=ask, kind="conversion",
                     ref={"uri": uri, "app": str(row.get("app") or ""), "app_name": str(row.get("app_name") or row.get("app") or ""), "kind": row.get("kind"), "type": row.get("type")},
                     signals=[Signal("marked", 100, "lo pediste para esta noche", "you asked for it tonight")], finish=0.9, check=0.9, group="mark",
                     mark_id=mark["id"], brief={"convert": asked, "english": ask.lower().startswith("turn")})


def _error(answer: Any, otherwise: str) -> str:
    return (str(answer.get("error") or "") if isinstance(answer, dict) else "")[:300] or otherwise


async def make(brain: Brain, owner: str, cand: Candidate, piece: Dict[str, Any]) -> Dict[str, Any]:
    """Run it and look at what came out. If the night is cut, the mark remembers the job and the next one goes on with it."""
    from src.night.make import _end
    mark = store.mark(owner, cand.mark_id) or {}
    asked, job = {**(mark.get("brief") or {}).get("convert", {}), **cand.brief["convert"]}, str(mark.get("job") or "")
    if not job:
        body = {"uri": cand.ref["uri"], "route": asked["route"], "args": asked.get("args") or {}, "lang": "en" if cand.brief.get("english") else "es"}
        status, answer = await asyncio.to_thread(family.hub, "POST", "/api/materials/convert", body, 40)
        if status != 200 or not isinstance(answer, dict) or not answer.get("id"):
            return _end(piece, "dropped", _error(answer, "el Hub no contesta"))
        job = str(answer["id"])
        store.set_mark(owner, cand.mark_id, mark.get("state") or "queued", job=job, brief={**(mark.get("brief") or {}), "convert": asked})
    misses = 0
    while True:
        status, now = await asyncio.to_thread(family.hub, "GET", f"/api/materials/convert?id={job}", None, 20)
        state = str(now.get("state") or "") if status == 200 and isinstance(now, dict) else ""
        misses = 0 if state else misses + 1
        if state and state not in ("running", "waiting") or misses > 30:
            break
        brain.check()                       # the hour, or the person said stop; the job itself goes on in the Hub
        await asyncio.sleep(POLL_S)
    if state == "needs_input":
        asks = ", ".join(str((a.get("label") or {}).get("es") or a.get("arg")) for a in now.get("asks") or [])
        return _end(piece, "needs_you", f"Falta un dato para convertirlo: {asks}" if asks else "Falta un dato para convertirlo")
    result = now.get("result") if state == "done" and isinstance(now, dict) else None
    if not isinstance(result, dict):
        return _end(piece, "dropped", _error(now, "la conversión no terminó"))
    made = (await asyncio.to_thread(family.thing, result["uri"]) if result.get("uri") else None) or {}
    label, does = asked.get("label") or {}, asked.get("does") or {}
    app_name = str(made.get("app_name") or asked.get("app_name") or "")
    seen = True
    if result.get("uri"):
        status, shown = await asyncio.to_thread(family.hub, "GET", "/api/things/preview?" + family.urllib.parse.urlencode({"uri": result["uri"]}), None, 60)
        seen = status == 200 and isinstance(shown, dict) and bool(shown.get("blocks"))
    piece.update({"title": str(result.get("title") or cand.title)[:160], "summary": str(does.get("en" if cand.brief.get("english") else "es") or "")[:400], "label": label, "changes": [],
                  "made": {k: v for k, v in {**{k: result.get(k) for k in ("uri", "type", "title", "open", "url", "revision", "kind")}, "app": made.get("app") or result.get("app") or asked.get("app"),
                                             "app_name": app_name, "job": job}.items() if v not in (None, "")},
                  "checks": [checks.row("made", True, f"está en {app_name}" if app_name else "está hecho", f"it is in {app_name}" if app_name else "it is made"),
                             checks.row("opens", seen, "se abre bien" if seen else "no se puede ver", "it opens cleanly" if seen else "it cannot be shown")]})
    if not seen:
        return _end(piece, "dropped", f"se hizo, pero {app_name or 'la app'} no la puede enseñar")
    return _end(piece, "ready")


def remove(made: Dict[str, Any], since: float) -> Dict[str, Any]:
    """Take out of its app a thing the night made, with the app's own tool, unless somebody has changed it: `{ok, error?}`."""
    uri = str(made.get("uri") or "")
    app, _, rest = uri.removeprefix("hoard://").partition("/")
    kind, _, ident = rest.partition("/")
    if not uri.startswith("hoard://") or not ident:
        return {"ok": False, "code": "unsupported", "error": "It is a file, not a thing of an app"}
    status, body = family.hub("GET", "/api/things/preview?" + family.urllib.parse.urlencode({"uri": uri}), None, 30)
    if status == 404:
        return {"ok": True, "gone": True}
    now = body if status == 200 and isinstance(body, dict) else {}
    touched, known = family.epoch(now.get("updated")), made.get("revision") and now.get("revision")
    edited = known and now["revision"] != made["revision"] and not (touched and touched <= since + 5) or not known and touched and touched > since + 5
    if not now or edited:
        return {"ok": False, "code": "edited", "error": f"«{now.get('title') or uri}» has changed since the night made it, so it stays in {made.get('app_name') or app}" if now
                else f"{made.get('app_name') or app} does not answer"}
    names = {f"{kind}_delete", f"delete_{kind}", *([] if kind != "document" else ["doc_delete"])}
    tool = next((t for t in family.app_tools(app) if t["name"] in names), None)
    schema = (tool or {}).get("inputSchema") or {}
    fields: List[str] = [f for f in schema.get("required") or [] if f not in ("reason", "confirm")]
    if tool is None or len(fields) != 1:
        return {"ok": False, "code": "unsupported", "error": f"It is in {made.get('app_name') or app}; remove it there"}
    known = schema.get("properties") or {}
    args = {fields[0]: ident, **({"reason": "Descartado en el turno de noche"} if "reason" in known else {}), **({"confirm": True} if "confirm" in known else {})}
    done = family.call(app, tool["name"], args)
    return {"ok": True} if done["ok"] else {"ok": False, "code": "app", "error": done["error"]}
