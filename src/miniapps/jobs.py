"""src/miniapps/jobs.py -- making and changing an app outside a conversation, with its progress.

The window of an app, the Mini apps screen, the Hub and any other caller start a job and look at it: the work goes on
although the window that asked for it is closed, and although Faustus restarts: what is asked for is written down in
DATA_DIR/panels/_jobs until it ends, and started again by `resume()`. One job at a time per app; the last ones that ended
are kept in memory.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from src import panels

from . import maker

logger = logging.getLogger(__name__)
KEEP = 60
TRIES = 3                  # a request that was there each time Faustus fell is not started a fourth time; a tidy stop does not count
OLD_S = maker.AWAY_S
_jobs: Dict[str, Dict[str, Any]] = {}
_tasks: Dict[str, "asyncio.Task[Any]"] = {}


def _shown(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if not k.startswith("_")} | {"seconds": round((job.get("ended") or time.time()) - job["started"])}


def _note(job_id: str) -> Path:
    return panels.root() / "_jobs" / f"{job_id}.json"


def _write(row: Dict[str, Any]) -> None:
    panels._write(_note(row["id"]), json.dumps(row, ensure_ascii=False))  # noqa: SLF001


def _noted() -> List[Dict[str, Any]]:
    """What was asked for and has not ended, the oldest first."""
    rows = []
    for f in panels.root().glob("_jobs/m*.json"):
        try:
            row = json.loads(f.read_text(encoding="utf-8"))
            rows.append(row | {"id": f.stem, "started": float(row["started"])})
        except (OSError, ValueError, KeyError, TypeError):
            f.unlink(missing_ok=True)
    return sorted(rows, key=lambda r: r["started"])


def _job(row: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": row["id"], "kind": row["kind"], "app": row.get("app") or None, "request": str(row["request"])[:2000], "state": "running", "step": "write", "text": "", "started": row["started"], "log": []}


def get(job_id: str) -> Optional[Dict[str, Any]]:
    if job_id in _jobs:
        return _shown(_jobs[job_id])
    return next((_shown(_job(r)) for r in _noted() if r["id"] == job_id), None)          # Faustus is starting: it goes on in a moment


def running(app_id: str = "") -> List[Dict[str, Any]]:
    return [_shown(j) for j in _jobs.values() if j["state"] == "running" and (not app_id or j.get("app") == app_id)]


def start(kind: str, request: str, *, app_id: str = "", owner: str = "", **more: Any) -> Dict[str, Any]:
    """`kind`: make | change | fix. Has to be called from the event loop; answers at once."""
    if app_id and running(app_id):
        raise panels.PanelError("Ya se está cambiando esta app: espera a que acabe.", "miniapp.busy")
    row = {"id": "m" + uuid.uuid4().hex[:10], "kind": kind, "app": app_id, "request": request, "owner": owner, "more": more, "started": time.time(), "tries": 1}
    _write(row)
    return _run(row)


def resume() -> int:
    """Start again what Faustus was doing when it stopped. Called once, from the event loop, on starting."""
    count = 0
    for row in _noted():
        if row["id"] in _jobs:
            continue
        row["tries"] = int(row.get("tries") or 1) + 1
        if row["tries"] > TRIES or time.time() - row["started"] > OLD_S:
            _note(row["id"]).unlink(missing_ok=True)
            _jobs[row["id"]] = _job(row) | {"state": "failed", "error": "Faustus se ha reiniciado a mitad. Pídelo otra vez.", "ended": time.time()}
            continue
        _write(row)
        contextvars.copy_context().run(_again, row)
        count += 1
    if count:
        logger.info("miniapps: %d requests go on after the restart", count)
    return count


def _again(row: Dict[str, Any]) -> None:
    try:
        from src.hoard_link import modelq
        modelq.open_turn("miniapps", "faustus")          # a person is still waiting for it
    except Exception:  # noqa: BLE001 - without the queue it is asked all the same
        logger.debug("miniapps: no queue to tell", exc_info=True)
    _run(row)


def _run(row: Dict[str, Any]) -> Dict[str, Any]:
    kind, request, app_id, owner, more = row["kind"], row["request"], row.get("app") or "", row.get("owner") or "", row.get("more") or {}
    job = _job(row)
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
            if not job.get("_stop"):          # it is Faustus that stops, and nobody has said to leave it
                _write(row | {"tries": max(0, int(row.get("tries") or 1) - 1)})
                return
            job.update(state="stopped", error="Parado")
        except (maker.MakerError, panels.PanelError) as exc:
            job.update(state="failed", error=getattr(exc, "detail", None) or str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("miniapps: job %s failed", job["id"])
            job.update(state="failed", error=f"{type(exc).__name__}: {exc}"[:400])
        finally:
            _tasks.pop(job["id"], None)
        job["ended"] = time.time()
        _note(job["id"]).unlink(missing_ok=True)
    _tasks[job["id"]] = asyncio.get_running_loop().create_task(work())
    return _shown(job)


def stop(job_id: str) -> bool:
    task = _tasks.get(job_id)
    if task:
        _jobs[job_id]["_stop"] = True
        task.cancel()
    elif job_id not in _jobs:
        _note(job_id).unlink(missing_ok=True) if job_id.isalnum() else None
    return bool(task)
