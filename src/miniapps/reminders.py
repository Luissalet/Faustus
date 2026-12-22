"""src/miniapps/reminders.py -- a notice an app leaves for later, also with the app closed.

`remind('lavadora', {minutes: 95, text: 'Tender'})` in an app writes a line in DATA_DIR/panels/_kits/reminders.json; a
task of the server tells it when its time comes, through the Hub (which decides where and whether it may interrupt) and
through Faustus' own notices. A server that was off at that moment tells it on starting, unless it is over a day late.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from src import panels

from . import store

logger = logging.getLogger(__name__)
LATE_S = 24 * 3600.0
_lock = threading.RLock()
_wake: Optional[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = None


def _path():
    return panels.root() / "_kits" / "reminders.json"


def pending() -> List[Dict[str, Any]]:
    try:
        rows = json.loads(_path().read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _save(rows: List[Dict[str, Any]]) -> None:
    panels._write(_path(), json.dumps(rows, ensure_ascii=False, indent=1))  # noqa: SLF001


def _when(at: Any, minutes: Any, seconds: Any) -> float:
    if seconds is not None:
        return time.time() + float(seconds)
    if minutes is not None:
        return time.time() + float(minutes) * 60
    if isinstance(at, (int, float)):
        return float(at) / (1000 if at > 1e11 else 1)
    try:
        at = str(at)
        return datetime.fromisoformat(f"{at}T09:00" if len(at) == 10 else at.replace("Z", "+00:00")).timestamp()         # a day alone: in the morning, and not at midnight
    except ValueError as exc:
        raise panels.PanelError("di cuándo: `at` (fecha y hora), `minutes` o `seconds`", "miniapp.bad_args") from exc


def set_(app_id: str, key: str, *, at: Any = None, minutes: Any = None, seconds: Any = None, text: str = "", off: bool = False, owner: str = "") -> Dict[str, Any]:
    """Leave, replace or take away the notice `key` of an app."""
    name = panels._read_meta(store._folder(app_id))["name"]  # noqa: SLF001
    key = str(key or "").strip()[:120] or "aviso"
    with _lock:
        rows = [r for r in pending() if (r["app"], r["key"]) != (app_id, key)]
        if not off:
            due = _when(at, minutes, seconds)
            rows.append({"app": app_id, "key": key, "due": due, "text": (text or name)[:300], "owner": owner})
        _save(rows)
    if _wake is not None and not _wake[0].is_closed():
        _wake[0].call_soon_threadsafe(_wake[1].set)          # one that is due in seconds does not wait for the next look
    return {"key": key, "due": None if off else rows[-1]["due"]}


def tell(app_id: str, text: str, *, detail: str = "", owner: str = "", expires: float = 0) -> Dict[str, Any]:
    """Say something now, through the Hub and Faustus."""
    text = str(text or "").strip()
    if not text:
        raise panels.PanelError("falta el texto del aviso", "miniapp.bad_args")
    name = panels._read_meta(store._folder(app_id))["name"]  # noqa: SLF001
    reached = False
    try:
        from src.night import family as night_family
        status, _body = night_family.hub("POST", "/api/notify", {"title": text[:200], "body": detail[:500] or name, "app": "faustus", "kind": "miniapp", "url": f"/apps/{app_id}",
                                                               "thing": f"hoard://faustus/miniapp/{app_id}", "expires": expires or time.time() + 3 * 3600}, 8)
        reached = status is not None and status < 400
    except Exception:  # noqa: BLE001 - without a Hub Faustus tells it alone
        logger.debug("miniapps: the Hub did not take a notice", exc_info=True)
    try:
        from src import notifications
        notifications.emit("miniapp", owner=owner or None, title=text, body=detail or name, data={"url": f"/apps/{app_id}", "app": app_id})
        reached = True
    except Exception:  # noqa: BLE001
        logger.debug("miniapps: Faustus did not take a notice", exc_info=True)
    return {"told": reached}


def due_now(now: float = 0) -> int:
    """Tell what is due. Returns how many."""
    now = now or time.time()
    with _lock:
        rows = pending()
        ready = [r for r in rows if float(r.get("due") or 0) <= now]
        if not ready:
            return 0
        _save([r for r in rows if r not in ready])
    told = 0
    for r in ready:
        if now - float(r["due"]) > LATE_S:
            continue
        try:
            tell(r["app"], r["text"], owner=r.get("owner") or "")
            told += 1
        except panels.PanelError:          # the app is gone
            continue
    return told


async def watch() -> None:
    """Background task of the server. Looks at the clock often only while something is waiting."""
    global _wake
    changed = asyncio.Event()
    _wake = (asyncio.get_running_loop(), changed)
    try:
        from . import jobs
        jobs.resume()                        # what was being made when the server stopped
    except Exception:  # noqa: BLE001
        logger.exception("miniapps: resuming")
    while True:
        changed.clear()
        try:
            if pending():
                await asyncio.to_thread(due_now)
        except Exception:  # noqa: BLE001
            logger.exception("miniapps: reminders")
        rows = pending()
        pause = max(1.0, min(15.0, min((float(r.get("due") or 0) for r in rows), default=0) - time.time())) if rows else 15.0
        try:
            await asyncio.wait_for(changed.wait(), pause)
        except asyncio.TimeoutError:
            pass
