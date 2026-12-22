"""Tasks shown once, over HTTP -- /api/teach/lessons (src/teach_mode/lessons.py).

GET  /api/teach/lessons                        the lessons, Baird's demonstrations and what it is recording now
POST /api/teach/lessons                        {demo_id?, second_for?}: learn from a demonstration
GET  /api/teach/lessons/{id}                   what the person did beside what the procedure does
POST /api/teach/lessons/{id}/answer            {answers?, values?}
POST /api/teach/lessons/{id}/try               {inputs?}
POST /api/teach/lessons/{id}/go_on             {reply?}
POST /api/teach/lessons/{id}/keep              {name?, phrases?}
POST /api/teach/lessons/{id}/discard
GET  /api/teach/lessons/{id}/shot/{of}/{name}  a picture of the demonstration or of the rehearsal
POST /api/teach/baird/{watch|note|done|status} the recorder, from Studio
POST /api/teach/call                           {arguments}: `teach_task` answered as text (the MCP server uses it)
"""
from __future__ import annotations

from typing import Any, Awaitable, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from core.middleware import require_admin
from src.auth_helpers import effective_user
from src.procedures import ProcedureError
from src.teach_mode import lessons, ops


def _owner(request: Request) -> str:
    require_admin(request)
    try:
        return str(effective_user(request) or "")
    except Exception:  # noqa: BLE001 - attribution must not 500 the route
        return ""


async def _do(work: Awaitable[Any]) -> Any:
    try:
        return await work
    except ProcedureError as exc:
        raise HTTPException({"teach.not_found": 404, "procedures.not_found": 404, "teach.app": 502}.get(exc.code, 400), str(exc)) from exc


def setup_teach_lessons_routes() -> APIRouter:
    router = APIRouter(prefix="/api/teach", tags=["teach"])

    @router.get("/lessons")
    async def listing(request: Request):
        return await _do(ops.call({"action": "list"}, owner=_owner(request)))

    @router.post("/lessons")
    async def learn(request: Request, body: Dict[str, Any]):
        return await _do(lessons.learn(_owner(request), str(body.get("demo_id") or ""), second_for=str(body.get("second_for") or "")))

    @router.get("/lessons/{lesson_id}")
    async def read(request: Request, lesson_id: str):
        return await _do(ops.call({"action": "get", "id": lesson_id}, owner=_owner(request)))

    @router.get("/lessons/{lesson_id}/shot/{of}/{name}")
    async def shot(request: Request, lesson_id: str, of: str, name: str):
        async def picture():
            lesson = lessons.get(_owner(request), lesson_id)
            if of not in (*lesson["demos"], *(lesson["session"] + end for end in ("", "-ensayo", "-pc", "-pc-ensayo"))):
                raise lessons.LessonError("There is no such picture", "teach.not_found")
            return await lessons.picture(of, name)
        data, kind = await _do(picture())
        return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=600"})

    @router.post("/lessons/{lesson_id}/{action}")
    async def act(request: Request, lesson_id: str, action: str, body: Dict[str, Any]):
        if action not in ("answer", "try", "go_on", "keep", "discard"):
            raise HTTPException(404, "unknown action")
        return await _do(ops.call({**body, "action": action, "id": lesson_id}, owner=_owner(request)))

    @router.post("/baird/{action}")
    async def recorder(request: Request, action: str, body: Dict[str, Any]):
        if action not in ("watch", "note", "done", "status"):
            raise HTTPException(404, "unknown action")
        return await _do(ops.call({**body, "action": action}, owner=_owner(request)))

    @router.post("/call")
    async def call(request: Request, body: Dict[str, Any]):
        out = await _do(ops.call(body.get("arguments") or {}, owner=_owner(request)))
        return {"text": ops.render(out)}

    return router


__all__ = ["setup_teach_lessons_routes"]
