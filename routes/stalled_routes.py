"""What is stopped because it kept failing the same way: /api/stalled (src/stalled_requests.py).

  GET    /api/stalled?lang=es&all=0   the list: who asked, why it fails, what to do, when it is tried again
  POST   /api/stalled/{id}/try        check the cause now; when only a real run can tell, let the next one through
                                      (a scheduled task runs at once)
  DELETE /api/stalled/{id}            forget it: the count starts again from zero
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict

from fastapi import APIRouter, HTTPException, Request

from src import stalled_requests
from src.auth_helpers import _auth_disabled, effective_user

logger = logging.getLogger(__name__)


def setup_stalled_routes(scheduler: Callable[[], Any] = lambda: None) -> APIRouter:
    router = APIRouter(prefix="/api/stalled", tags=["budget"])

    def signed_in(request: Request) -> None:
        if not effective_user(request) and not _auth_disabled():
            raise HTTPException(401, "Authentication required")

    @router.get("")
    async def index(request: Request, lang: str = "", all: bool = False) -> Dict[str, Any]:
        signed_in(request)
        items = stalled_requests.listing(lang=lang, everything=all)
        return {"items": items, "stopped": sum(1 for i in items if i["stopped"]), "after": stalled_requests.after()}

    @router.post("/{entry_id}/try")
    async def try_now(request: Request, entry_id: str, lang: str = "") -> Dict[str, Any]:
        signed_in(request)
        task_id = stalled_requests.key_of(entry_id)
        found = await stalled_requests.try_now(entry_id, lang=lang)
        if found is None:
            raise HTTPException(404, "Nothing is stopped with that id")
        if found["outcome"] != "still_failing" and found["kind"] == "schedule":
            runner = scheduler()
            if runner is not None and task_id:
                try:
                    await runner.run_task_now(task_id)
                    found["outcome"] = "running"
                except Exception:  # noqa: BLE001 - it runs at its next time anyway
                    logger.debug("stopped task not started", exc_info=True)
        return found

    @router.delete("/{entry_id}")
    async def forget(request: Request, entry_id: str) -> Dict[str, Any]:
        signed_in(request)
        if not stalled_requests.forget(entry_id):
            raise HTTPException(404, "Nothing is stopped with that id")
        return {"ok": True}

    return router
