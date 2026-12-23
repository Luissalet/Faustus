"""Saved procedures over HTTP — /api/procedures (src/procedures).

GET  /api/procedures?status=&q=            the list, and what repeats without being a procedure yet
POST /api/procedures                       {name, steps, params?, phrases?, answer?, intent?, status?, origin?, source_ref?, note?}
GET  /api/procedures/{id}?version=         one in full, with its cases and last runs
POST /api/procedures/compile               {cases?, name?, scan?, days?, read_pages?}
POST /api/procedures/{id}/run              {inputs, mode?, version?, workspace?}
POST /api/procedures/{id}/edit             {changes?, step?, note?}
POST /api/procedures/{id}/status           {status}
POST /api/procedures/{id}/version          {version}
POST /api/procedures/{id}/delete
GET  /api/procedures/{id}/versions, /runs
GET  /api/procedures/runs/{run_id}         POST /api/procedures/runs/{run_id}/resume {answer?}
POST /api/procedures/call/{tool}           {arguments}: any of the chat's procedure tools, answered as text (the MCP server uses it)
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict

from fastapi import APIRouter, HTTPException, Request

from core.middleware import require_admin
from src import procedures
from src.auth_helpers import effective_user
from src.procedures import ProcedureError, ops


def _owner(request: Request) -> str:
    require_admin(request)
    try:
        return str(effective_user(request) or "")
    except Exception:  # noqa: BLE001 - attribution must not 500 the route
        return ""


def _refused(exc: ProcedureError) -> HTTPException:
    return HTTPException(404 if exc.code == "procedures.not_found" else 400, str(exc))


def setup_procedures_routes() -> APIRouter:
    router = APIRouter(prefix="/api/procedures", tags=["procedures"])

    async def do(work: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(work, *args, **kwargs)
        except ProcedureError as exc:
            raise _refused(exc) from exc

    @router.get("")
    async def listing(request: Request, status: str = "", q: str = ""):
        return await do(ops._read, "procedures_list", {"status": status, "query": q}, _owner(request))

    @router.post("")
    async def create(request: Request, body: Dict[str, Any]):
        owner = _owner(request)
        if not body.get("name") or not body.get("steps"):
            raise HTTPException(400, "name and steps are required")
        known = {k: body[k] for k in (*procedures.FIELDS, "origin", "source_ref", "status", "note") if k in body}
        return await do(procedures.create, owner, **known)

    @router.post("/compile")
    async def compile_now(request: Request, body: Dict[str, Any]):
        return await do(ops._read, "procedures_compile", body, _owner(request))

    @router.post("/call/{tool}")
    async def call(request: Request, tool: str, body: Dict[str, Any]):
        owner = _owner(request)
        if tool not in ops.TOOLS:
            raise HTTPException(404, "unknown tool")
        try:
            out = await ops.call(tool, body.get("arguments") or {}, owner=owner, trigger="mcp")
        except ProcedureError as exc:
            raise _refused(exc) from exc
        out.pop("document", None)
        return {"text": ops.render(tool, out), "result": out}

    @router.get("/runs/{run_id}")
    async def run_report(request: Request, run_id: str):
        return (await do(ops._read, "procedures_get", {"run_id": run_id}, _owner(request)))["run"]

    @router.post("/runs/{run_id}/resume")
    async def resume(request: Request, run_id: str, body: Dict[str, Any]):
        try:
            return await procedures.resume(_owner(request), run_id, answer=body.get("answer"), allow=body.get("allow") if body.get("allow") in (True, False, "task") else None)
        except ProcedureError as exc:
            raise _refused(exc) from exc

    @router.get("/{ref}")
    async def read(request: Request, ref: str, version: int = 0):
        return await do(ops.full, _owner(request), ref, version or None)

    @router.get("/{ref}/versions")
    async def versions(request: Request, ref: str):
        return {"versions": await do(procedures.versions, _owner(request), ref)}

    @router.get("/{ref}/runs")
    async def runs(request: Request, ref: str, limit: int = 50):
        from src.procedures import store
        owner = _owner(request)
        proc = await do(store.get, owner, ref)
        return {"runs": await do(store.runs, owner, proc["id"], limit)}

    @router.post("/{ref}/run")
    async def run(request: Request, ref: str, body: Dict[str, Any]):
        try:
            return await procedures.run(_owner(request), ref, body.get("inputs") or {}, mode=str(body.get("mode") or "run"), version=body.get("version") or None,
                                        workspace=body.get("workspace") or None, trigger="screen")
        except ProcedureError as exc:
            raise _refused(exc) from exc

    @router.post("/{ref}/{action}")
    async def act(request: Request, ref: str, action: str, body: Dict[str, Any]):
        owner = _owner(request)
        if action == "edit":
            changes = {**(body.get("changes") or {}), **({"step": body["step"]} if body.get("step") else {})}
            await do(procedures.edit, owner, ref, changes, note=str(body.get("note") or ""))
        elif action == "status":
            await do(procedures.set_status, owner, ref, str(body.get("status") or ""))
        elif action == "version":
            await do(procedures.use_version, owner, ref, int(body.get("version") or 0))
        elif action == "delete":
            return await do(procedures.delete, owner, ref)
        else:
            raise HTTPException(404, "unknown action")
        return await do(ops.full, owner, ref)

    return router


__all__ = ["setup_procedures_routes"]
