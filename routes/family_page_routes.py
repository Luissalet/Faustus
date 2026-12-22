"""The family's shared page modules inside Studio, and the few routes of the Hub they ask.

Studio has its own palette, previews and tray. What it takes from the shared package is the voice: hold and talk, see what
was understood, do it and take it back (``docs/commons/talk.md`` of the Hub). The modules are read from the Hub, so they are
the ones it understands; the last good copy of each stays for when it is away. The Hub's token never reaches the page.
"""
from __future__ import annotations

import asyncio
import re
import urllib.error
import urllib.request
from typing import Dict, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from core.middleware import require_admin

GET_ALLOWED = re.compile(r"/api/(?:apps|open|talk|tray|things/(?:one|preview|asset|thumb)(?:/.*)?)")
POST_ALLOWED = re.compile(r"/api/(?:open|apps/[^/]+/open|talk/.+)")
MODULE = re.compile(r"[a-z][a-z-]{0,40}")
MAX_BODY = 12 * 1024 * 1024
_kept: Dict[str, Tuple[str, bytes]] = {}


def ask_hub(method: str, path: str, body: Optional[bytes] = None, *, timeout: float = 30.0) -> Tuple[int, str, bytes]:
    """``(status, content type, body)`` of the Hub; status 0 when it does not answer."""
    from src import hoard_hub
    where = hoard_hub.hub_location()
    token = hoard_hub._read_text(where["token_file"]) if where["token_file"] else ""
    headers = {**({"Authorization": "Bearer " + token} if token else {}), **({"Content-Type": "application/json"} if body is not None else {})}
    request = urllib.request.Request(where["url"] + path, data=body, method=method, headers=headers)
    try:
        with hoard_hub._opener.open(request, timeout=timeout) as answer:
            return answer.status, answer.headers.get("content-type") or "", answer.read(64 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.headers.get("content-type") or "", exc.read(1024 * 1024)
    except Exception:  # noqa: BLE001 - off, slow or half-way: the page says that the Hub does not answer
        return 0, "", b""


def setup_family_page_routes() -> APIRouter:
    router = APIRouter(tags=["family"])

    async def shared(path: str) -> Response:
        """One of the shared files: from the Hub, or the last one it gave."""
        status, kind, body = await asyncio.to_thread(ask_hub, "GET", path, timeout=8.0)
        if status == 200 and body:
            _kept[path] = (kind, body)
        if path not in _kept:
            raise HTTPException(status_code=503 if status == 0 else 404, detail="The Hub does not have it now")
        kind, body = _kept[path]
        return Response(body, media_type=kind, headers={"Cache-Control": "no-cache"})

    @router.get("/api/family/{name}.js")
    async def module(name: str, request: Request):
        require_admin(request)
        if not MODULE.fullmatch(name):
            raise HTTPException(status_code=404, detail="Not found")
        return await shared(f"/api/family/{name}.js")

    @router.get("/api/family/theme.css")
    async def theme(request: Request):
        require_admin(request)
        return await shared("/api/family/theme.css")

    @router.get("/api/family/fonts/{name}.woff2")
    async def font(name: str, request: Request):
        require_admin(request)
        if not MODULE.fullmatch(name):
            raise HTTPException(status_code=404, detail="Not found")
        return await shared(f"/api/family/fonts/{name}.woff2")

    @router.get("/api/family/gestures/info")
    async def info(request: Request):
        require_admin(request)
        return {"ok": True, "app": "faustus", "name": "Faustus", "hub": "/api/family/hub", "things": False, "open": []}

    @router.api_route("/api/family/hub/{path:path}", methods=["GET", "POST"], include_in_schema=False)
    async def hub(path: str, request: Request):
        require_admin(request)
        target = "/" + path
        if ".." in target or not (GET_ALLOWED if request.method == "GET" else POST_ALLOWED).fullmatch(target):
            return JSONResponse({"ok": False, "error": "Not found.", "code": "not_found"}, status_code=404)
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"ok": False, "code": "too_large"}, status_code=413)
        body = await request.body() if request.method == "POST" else None
        query = request.url.query
        status, kind, answer = await asyncio.to_thread(ask_hub, request.method, target + ("?" + query if query else ""), body, timeout=90.0 if target.startswith("/api/talk/") else 30.0)
        if not status:
            # What waits for a connection needs a status that says so; the rest is an answer the page reads.
            return JSONResponse({"ok": False, "reason": "hub_unavailable"}, status_code=503 if target == "/api/talk/later" else 200, headers={"Cache-Control": "no-store"})
        return Response(answer, status_code=status, media_type=kind or None, headers={"Cache-Control": "no-store"})

    return router
