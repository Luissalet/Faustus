"""routes/live_events_routes.py -- the one connection of events of a browser (src/live_events.py).

GET /api/live/events?chats=a,b&since=        server-sent events for all the chats its windows show. `live.stream` opens it
                                             ({boot, from, gap}; gap: what was told in between is not kept, read all again),
                                             `live.hello` says what each chat has docked ({chat, docked}), unnamed ones are what
                                             is told to a chat ({id, chat, from: dock|surface, event, data}), `live.beat` the rest
GET /api/live/events/since?chats=a&since=    the same for a window that missed something: {boot, last, gap, events}
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from core.middleware import require_admin
from src import app_dock, live_events

HEARTBEAT_S = 10.0


def _sse(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _from(since: str, chats: list) -> tuple:
    """``(position, gap)``: from where to go on, and whether something in between cannot be told."""
    if not since:
        return live_events.newest(), False
    after = live_events.position(since)
    if after is None or live_events.lost(after, chats):
        return live_events.newest(), True
    return after, False


def setup_live_events_routes() -> APIRouter:
    router = APIRouter(tags=["live"])

    @router.get("/api/live/events")
    async def events(request: Request, chats: str = "", since: str = ""):
        require_admin(request)
        mine = live_events.clean_chats(chats)
        if not mine:
            return JSONResponse(status_code=400, content={"error": "`chats` is required"})

        async def stream():
            listener = live_events.Listener(mine)
            try:
                last, gap = _from(since, mine)
                yield _sse("live.stream", {"boot": live_events.BOOT, "from": last, "gap": gap})
                for chat in mine:
                    yield _sse("live.hello", {"chat": chat, "docked": app_dock.get(chat)})
                back = True                                    # what it missed first; from then on, as it happens
                while not await request.is_disconnected():
                    listener.woken.clear()
                    upto = live_events.newest()
                    rows = live_events.since(last, mine, back=back)
                    back = False
                    for row in rows:
                        last = row.id
                        yield f"id: {row.id}\ndata: {row.body}\n\n"
                    if rows:
                        continue
                    last = max(last, upto)                     # what is left up to here is for other chats
                    try:
                        await asyncio.wait_for(listener.woken.wait(), timeout=HEARTBEAT_S)
                    except asyncio.TimeoutError:
                        yield _sse("live.beat", {"last": last})
            finally:
                listener.leave()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @router.get("/api/live/events/since")
    async def missed(request: Request, chats: str = "", since: str = ""):
        require_admin(request)
        mine = live_events.clean_chats(chats)
        newest = live_events.newest()
        after, gap = _from(since, mine)
        rows = [] if gap else live_events.since(after, mine, back=True)
        head = json.dumps({"boot": live_events.BOOT, "last": max([newest, *(r.id for r in rows)]), "gap": gap})
        return Response(content=f'{head[:-1]}, "events": [{", ".join(r.body for r in rows)}]}}', media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    return router
