"""Night shift API -- /api/night-shift/* (src/night_shift.py).

  POST /api/night-shift              {tasks, workspace, budget?, model?, verify?}
                                     -> the queued shift
  GET  /api/night-shift              recent shifts for this owner
  GET  /api/night-shift/{id}         one shift's current state + results
  POST /api/night-shift/{id}/stop    ask a running shift to stop after its
                                     current task
  GET  /api/night-shift/{id}/report  the Markdown report

The night turn (src/night), which chooses by itself what to finish:

  GET  /api/night-shift/deliveries            last night's pieces, questions and today's suggestion
  GET  /api/night-shift/deliveries/{id}       one piece whole; /preview (a page) and /preview.png
  POST /api/night-shift/deliveries/{id}/decide  {decision: keep|discard|continue|undo, reason?, changes?}
  GET  /api/night-shift/plan                  settings, next night, queue and how the current one goes
  GET  /api/night-shift/pick                  what it would choose now, and what it leaves out and why
  GET|POST /api/night-shift/queue             what is marked for tonight; mark something
  POST /api/night-shift/queue/{id}/remove
  POST /api/night-shift/tonight               {action: start|stop|skip|resume, minutes?, max_pieces?}
  POST /api/night-shift/settings              {enabled?, start?, end?, max_pieces?, ...}
  POST /api/night-shift/suggestion/{id}/decide  {decision: order|dismiss, when?: now|tonight}

Admin-only: a shift dispatches real workers on this machine, the same trust
class as POST /api/dispatch (routes/dispatch_routes.py).
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from src import night_shift
from src.auth_helpers import require_user

logger = logging.getLogger(__name__)


def _is_admin(owner: str) -> bool:
    try:
        from src import tool_security as ts
        return bool(ts.owner_is_admin_or_single_user(owner or None))
    except Exception:  # pragma: no cover
        return False


def _owner(request: Request) -> str:
    owner = require_user(request)
    if not _is_admin(owner):
        raise HTTPException(403, "night shift dispatches workers on this machine: admins only")
    return owner


async def _body(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "a JSON body is required")
    if not isinstance(body, dict):
        raise HTTPException(400, "the body must be a JSON object")
    return body


#: A piece is shown on a page of its own that can run what it brings and reach nothing (core/middleware.py keeps it as the page's policy).
PREVIEW_CSP = ("sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; "
               "script-src 'unsafe-inline'; frame-ancestors 'self'")
_PREVIEW_HEADERS = {"Content-Security-Policy": PREVIEW_CSP, "Cache-Control": "no-store"}


def _night_routes(router: APIRouter) -> None:
    """The fixed paths of the night turn. They go before `/{shift_id}`, which would take them for a shift."""
    from src.night import choose, offers, shift, store, targets

    def _piece(request: Request, piece_id: str) -> Dict[str, Any]:
        found = store.piece(_owner(request), piece_id)
        if found is None:
            raise HTTPException(404, "There is no piece with that id")
        return found

    @router.get("/deliveries")
    async def deliveries(request: Request, night: str = ""):
        return await asyncio.to_thread(shift.deliveries, _owner(request), day=night)

    @router.get("/deliveries/{piece_id}")
    async def delivery(request: Request, piece_id: str):
        return {"ok": True, "piece": targets.view(_piece(request, piece_id), full=True)}

    @router.get("/deliveries/{piece_id}/preview")
    async def preview(request: Request, piece_id: str):
        page = store.read_file(_piece(request, piece_id)["id"], "preview.html")
        if page is None:
            raise HTTPException(404, "This piece has no preview")
        return HTMLResponse(page, headers=_PREVIEW_HEADERS)

    @router.get("/deliveries/{piece_id}/preview.png")
    async def picture(request: Request, piece_id: str):
        path = os.path.join(store.folder(_piece(request, piece_id)["id"]), "preview.png")
        if not os.path.exists(path):
            raise HTTPException(404, "This piece has no picture")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})

    @router.post("/deliveries/{piece_id}/decide")
    async def decide(request: Request, piece_id: str):
        owner, body = _owner(request), await _body(request)
        try:
            done = await asyncio.to_thread(targets.decide, owner, piece_id, str(body.get("decision") or ""), reason=str(body.get("reason") or ""),
                                           changes=body.get("changes") if isinstance(body.get("changes"), list) else None)
        except targets.DecisionError as exc:
            raise HTTPException({"not_found": 404, "refused": 400}.get(exc.code, 409), str(exc))
        return {"ok": True, "piece": targets.view(done["piece"]), "result": done["result"]}

    @router.get("/plan")
    async def plan(request: Request):
        return await asyncio.to_thread(shift.overview, _owner(request))

    @router.get("/pick")
    async def pick(request: Request):
        chosen = await choose.plan(_owner(request), limit=shift.config()["max_pieces"], spare=0)
        return {"ok": True, "chosen": [c.public() for c in chosen["chosen"]], "left_out": chosen["left_out"], "failed_sources": chosen["failed_sources"]}

    @router.get("/queue")
    async def queue(request: Request):
        return {"ok": True, "queue": shift.overview(_owner(request))["queue"]}

    @router.post("/queue")
    async def mark(request: Request):
        owner, body = _owner(request), await _body(request)
        try:
            found = shift.queue(owner, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"ok": True, "mark": found, "next": shift.overview(owner)["next"]}

    @router.post("/queue/{mark_id}/remove")
    async def unmark(request: Request, mark_id: str):
        if store.set_mark(_owner(request), mark_id, "removed") is None:
            raise HTTPException(404, "That is not in the queue")
        return {"ok": True}

    @router.post("/tonight")
    async def tonight(request: Request):
        owner, body = _owner(request), await _body(request)
        try:
            return shift.tonight(owner, str(body.get("action") or ""), minutes=int(body.get("minutes") or 0), max_pieces=int(body.get("max_pieces") or 0))
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @router.get("/settings")
    async def settings(request: Request):
        _owner(request)
        return {"ok": True, "settings": shift.config()}

    @router.post("/settings")
    async def configure(request: Request):
        _owner(request)
        try:
            return {"ok": True, "settings": shift.configure(await _body(request))}
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc))

    @router.get("/suggestion")
    async def suggestion(request: Request):
        return {"ok": True, "suggestion": offers.view(offers.today(_owner(request)))}

    @router.post("/suggestion/{offer_id}/decide")
    async def answer(request: Request, offer_id: str):
        owner, body = _owner(request), await _body(request)
        what = str(body.get("decision") or "")
        if what not in ("order", "dismiss"):
            raise HTTPException(400, "decision is order or dismiss")
        if what == "dismiss":
            done: Any = offers.dismiss(owner, offer_id)
        else:
            done = await asyncio.to_thread(offers.order, owner, offer_id, when="tonight" if body.get("when") == "tonight" else "now")
        if done is None:
            raise HTTPException(404, "There is no open suggestion with that id")
        return {"ok": True, "suggestion": offers.view(done if what == "dismiss" else done["offer"]), "mark": None if what == "dismiss" else done["mark"]}


def setup_night_shift_routes() -> APIRouter:
    router = APIRouter(prefix="/api/night-shift", tags=["night-shift"])

    @router.post("")
    async def create(request: Request):
        owner = _owner(request)
        body = await _body(request)
        try:
            shift = night_shift.start(owner, body)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return shift

    @router.get("")
    async def index(request: Request, limit: int = 20):
        owner = _owner(request)
        return {"shifts": night_shift.list_for(owner, limit=max(1, min(int(limit or 20), 100)))}

    _night_routes(router)

    def _get(request: Request, shift_id: str) -> Dict[str, Any]:
        owner = _owner(request)
        shift = night_shift.get(owner, shift_id)
        if shift is None:
            raise HTTPException(404, "no such night shift")
        return shift

    @router.get("/{shift_id}")
    async def status(request: Request, shift_id: str):
        return _get(request, shift_id)

    @router.post("/{shift_id}/stop")
    async def stop(request: Request, shift_id: str):
        owner = _owner(request)
        ok = night_shift.stop(owner, shift_id)
        if not ok and night_shift.get(owner, shift_id) is None:
            raise HTTPException(404, "no such night shift")
        return {"id": shift_id, "stopped": ok}

    @router.get("/{shift_id}/report")
    async def report(request: Request, shift_id: str):
        owner = _owner(request)
        if night_shift.get(owner, shift_id) is None:
            raise HTTPException(404, "no such night shift")
        return PlainTextResponse(night_shift.report(owner, shift_id), media_type="text/markdown")

    return router
