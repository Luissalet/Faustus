"""src/miniapps/health.py -- the round that keeps today's apps opening in years.

Once a week (and after an update that brings a new kit) every kept app is tried again on a copy of its data, with the
build of the kit it was made with and, when there is a newer one, with that too:

* passes with the newest: it moves to it;
* passes only with its own: it stays on its own, which is kept beside the apps for as long as one uses it;
* passes with neither, having passed before: it is marked, and its window offers to mend it or to go back.

Nothing is changed in the code or the data. `state.json` beside the kits says when the last round was.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

from src import panels

from . import kits, maker, store

logger = logging.getLogger(__name__)
EVERY_S = 7 * 24 * 3600.0
FIRST_S = 15 * 60.0
_running = asyncio.Lock()


def _state_path():
    return panels.root() / "_kits" / "state.json"


def state() -> Dict[str, Any]:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def due(now: Optional[float] = None) -> bool:
    s = state()
    return bool(store.list_apps(drafts=False)) and ((now or time.time()) - float(s.get("at") or 0) > EVERY_S or s.get("build") != kits.current())


async def look(app_id: str) -> Dict[str, Any]:
    """One app: with its own build and, if there is a newer one, with that. Returns and notes `{ok, build, moved, problems}`."""
    own, newest = store.meta(app_id)["app"].get("build"), kits.current()
    found = await maker.check(app_id, build=newest)
    out: Dict[str, Any] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "tested": found.get("tested"), "ok": True, "build": own}
    if not found.get("tested"):
        return {**out, "ok": None, "why": found.get("why")}
    if found["ok"]:
        if own != newest:
            store.set_app(app_id, build=kits.pin())
            out.update(build=newest, moved=True)
    elif own == newest or not kits.exists(own):
        out.update(ok=False, problems=found["problems"])
    else:
        mine = await maker.check(app_id, build=own)
        out.update(ok=bool(mine["ok"]), problems=mine["problems"], stays=True, with_newest=found["problems"])
    store.set_app(app_id, health=out)
    return out


async def round_(force: bool = False) -> Dict[str, Any]:
    """Every kept app, one after another."""
    if _running.locked() or not (force or due()):
        return {"ok": True, "skipped": True}
    async with _running:
        rows: List[Dict[str, Any]] = []
        for app in store.list_apps(drafts=False):
            try:
                rows.append({"id": app["id"], "name": app["name"], **await look(app["id"])})
            except Exception as exc:  # noqa: BLE001 - one app must not stop the round
                logger.warning("miniapps: could not try %s: %s", app["id"], exc)
        panels._write(_state_path(), json.dumps({"at": time.time(), "build": kits.current(), "apps": len(rows), "failing": [r["id"] for r in rows if r["ok"] is False]}))  # noqa: SLF001
        return {"ok": True, "apps": rows}


async def watch() -> None:
    """Background task of the server."""
    await asyncio.sleep(FIRST_S)
    while True:
        try:
            await round_()
        except Exception:  # noqa: BLE001
            logger.exception("miniapps: the round failed")
        try:
            from . import things
            await asyncio.to_thread(things.new_day)
        except Exception:  # noqa: BLE001
            logger.exception("miniapps: the new day")
        await asyncio.sleep(3600)
