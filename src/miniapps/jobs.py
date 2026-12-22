"""src/miniapps/jobs.py -- making and changing an app outside a conversation, with its progress.

The window of an app, the Mini apps screen, the Hub and any other caller start a job and look at it: the work goes on
although the window that asked for it is closed. One job at a time per app; the last ones are kept in memory.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from src import panels

from . import maker

logger = logging.getLogger(__name__)
KEEP = 60
_jobs: Dict[str, Dict[str, Any]] = {}
_tasks: Dict[str, "asyncio.Task[Any]"] = {}


def _shown(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if not k.startswith("_")} | {"seconds": round((job.get("ended") or time.time()) - job["started"])}


def get(job_id: str) -> Optional[Dict[str, Any]]:
    return _shown(_jobs[job_id]) if job_id in _jobs else None


def running(app_id: str = "") -> List[Dict[str, Any]]:
    return [_shown(j) for j in _jobs.values() if j["state"] == "running" and (not app_id or j.get("app") == app_id)]


def start(kind: str, request: str, *, app_id: str = "", owner: str = "", **more: Any) -> Dict[str, Any]:
    """`kind`: make | change | fix. Has to be called from the event loop; answers at once."""
    if app_id and running(app_id):
        raise panels.PanelError("Ya se está cambiando esta app: espera a que acabe.", "miniapp.busy")
    job: Dict[str, Any] = {"id": "m" + uuid.uuid4().hex[:10], "kind": kind, "app": app_id or None, "request": request[:2000], "state": "running", "step": "write", "text": "", "started": time.time(), "log": []}
    _jobs[job["id"]] = job
    for old in list(_jobs)[:-KEEP]:
        if _jobs[old]["state"] != "running":
            _jobs.pop(old, None)

    async def progress(p: Dict[str, Any]) -> None:
        if not job["log"] or job["log"][-1]["text"] != p["text"]:
            job["log"].append({"step": p["step"], "text": p["text"], "at": round(time.time() - job["started"])})
        job.update(step=p["step"], text=p["text"])

    async def work() -> None:
        try:
            if kind == "make":
                out = await maker.make(request, owner=owner, progress=progress, **more)
            else:
                out = await maker.change(app_id, request, owner=owner, progress=progress, fixing=kind == "fix", **more)
            job.update(state="done", app=out["id"], result=out)
        except asyncio.CancelledError:
            job.update(state="stopped", error="Parado")
        except (maker.MakerError, panels.PanelError) as exc:
            job.update(state="failed", error=getattr(exc, "detail", None) or str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("miniapps: job %s failed", job["id"])
            job.update(state="failed", error=f"{type(exc).__name__}: {exc}"[:400])
        finally:
            job["ended"] = time.time()
            _tasks.pop(job["id"], None)
    _tasks[job["id"]] = asyncio.get_running_loop().create_task(work())
    return _shown(job)


def stop(job_id: str) -> bool:
    task = _tasks.get(job_id)
    if task:
        task.cancel()
    return bool(task)
