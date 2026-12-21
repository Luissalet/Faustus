"""Test users -- /api/test-users/* (src/test_users/).

  GET  /api/test-users                               apps, errands, last results, live sessions
  POST /api/test-users/sessions                      {app, errand, persona?, device?, lang?, by?, model?} or {app, kind: "signals"}
  GET  /api/test-users/sessions?app=                 recent sessions
  GET  /api/test-users/sessions/{id}                 one session with its diary
  POST /api/test-users/sessions/{id}/stop | /delete
  GET  /api/test-users/visits/{id}/files/{name}      pictures and film
  GET  /api/test-users/signals/{app}                 the last walk without a model (?format=md)
  POST /api/test-users/errands/{app}                 save an errand (undo in the answer)
  POST /api/test-users/errands/{app}/{id}/reset      drop the edit

Admin-only: a session installs and runs an app on this machine.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse

from routes.night_shift_routes import _owner
from src.test_users import apps, errands, service, signals


async def _run(work: Callable[[], Any]) -> Any:
    try:
        return await asyncio.to_thread(work)
    except (service.ServiceError, errands.ErrandError, apps.AppError) as exc:
        raise HTTPException(404 if str(exc).startswith(("Unknown", "No errand")) else 400, str(exc)) from exc


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "a JSON body is required") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "the body must be a JSON object")
    return body


def setup_test_users_routes() -> APIRouter:
    router = APIRouter(prefix="/api/test-users", tags=["test-users"])

    @router.get("")
    async def index(request: Request):
        owner = _owner(request)
        return await _run(lambda: service.overview(owner))

    @router.post("/sessions")
    async def start(request: Request):
        owner, body = _owner(request), await _body(request)
        try:
            record = service.start(owner, body)
        except (service.ServiceError, errands.ErrandError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - no route to a model, worded by whoever knows
            raise HTTPException(409, str(exc)[:400]) from exc
        return {key: value for key, value in record.items() if key != "diary"}

    @router.get("/sessions")
    async def sessions(request: Request, app: str = "", limit: int = 40):
        owner = _owner(request)
        return {"sessions": await _run(lambda: service.sessions(owner, app=app, limit=limit))}

    @router.get("/sessions/{ident}")
    async def session(request: Request, ident: str):
        owner = _owner(request)
        return await _run(lambda: service.get(owner, ident))

    @router.post("/sessions/{ident}/stop")
    async def stop(request: Request, ident: str):
        owner = _owner(request)
        return await _run(lambda: service.stop(owner, ident))

    @router.post("/sessions/{ident}/delete")
    async def delete(request: Request, ident: str):
        owner = _owner(request)
        await _run(lambda: service.remove(owner, ident))
        return {"ok": True}

    @router.get("/visits/{ident}/files/{name}")
    async def file(request: Request, ident: str, name: str):
        owner = _owner(request)
        return FileResponse(await _run(lambda: service.file(owner, ident, name)))

    @router.get("/signals/{app}")
    async def found(request: Request, app: str, format: str = ""):
        _owner(request)
        report = await _run(lambda: service.signals_of(app))
        if report is None:
            raise HTTPException(404, "That app has not been walked yet")
        return PlainTextResponse(signals.to_markdown(report["name"], report), media_type="text/markdown") if format == "md" else report

    @router.post("/errands/{app}")
    async def save(request: Request, app: str):
        _owner(request)
        body = await _body(request)
        undo = await _run(lambda: errands.save(app, body, service._data_dir()))
        return {"ok": True, "undo": undo}

    @router.post("/errands/{app}/{errand_id}/reset")
    async def reset(request: Request, app: str, errand_id: str):
        _owner(request)
        return {"ok": True, "removed": await _run(lambda: errands.forget(app, errand_id, service._data_dir()))}

    return router
