"""Resumable assignments over HTTP — /api/assignments (src/assignments.py).

GET  /api/assignments?state=&q=&limit=            latest, unfinished first
GET  /api/assignments/examples?goal=&result_kind= checked runs to start from
GET  /api/assignments/{id}?full=1                 where it stands
POST /api/assignments                             {goal, steps, inputs?, result_kind?, assignment_id?, project?}
POST /api/assignments/reuse                       {goal, example?, inputs?, assignment_id?}
POST /api/assignments/{id}/{run|record|amend|keep}  the tool's own arguments
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request

from core.middleware import require_admin
from src import assignments
from src.auth_helpers import effective_user


def setup_assignments_routes() -> APIRouter:
    router = APIRouter(prefix="/api/assignments", tags=["assignments"])

    async def call(request: Request, arguments: Dict[str, Any]) -> Dict[str, Any]:
        require_admin(request)
        try:
            owner = str(effective_user(request) or "")
        except Exception:  # noqa: BLE001 - attribution must not 500 the route
            owner = ""
        try:
            return {"ok": True, **await asyncio.to_thread(assignments.call, arguments, owner=owner)}
        except assignments.AssignmentError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("")
    async def recent(request: Request, state: str = "", q: str = "", limit: int = 20):
        return await call(request, {"action": "list", "state": state, "goal": q, "limit": limit})

    @router.get("/examples")
    async def examples(request: Request, goal: str, result_kind: str = ""):
        return await call(request, {"action": "examples", "goal": goal, "result_kind": result_kind})

    @router.get("/{assignment_id}")
    async def read(request: Request, assignment_id: str, full: bool = False):
        return await call(request, {"action": "get", "assignment_id": assignment_id, "full": full})

    @router.post("")
    async def begin(request: Request, body: dict):
        return await call(request, {**body, "action": "begin"})

    @router.post("/reuse")
    async def reuse(request: Request, body: dict):
        return await call(request, {**body, "action": "reuse"})

    @router.post("/{assignment_id}/{action}")
    async def act(request: Request, assignment_id: str, action: str, body: dict):
        if action not in ("run", "record", "amend", "keep"):
            raise HTTPException(404, "unknown action")
        return await call(request, {**body, "action": action, "assignment_id": assignment_id})

    return router


__all__ = ["setup_assignments_routes"]
