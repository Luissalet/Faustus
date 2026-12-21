"""The night round: a few visits, the worst snag of all, and its film with the fix when there is one.

``src/night`` calls :func:`work` once its own pieces are done, and hands decisions on ``visit`` pieces to
:func:`decide`. Keeping a piece puts its change on a branch of the app's repository; taking it back removes it.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.test_users import errands, mend, service

logger = logging.getLogger(__name__)

VISITS = 4
WALKS = 2
LABEL = {"es": "Usuario de prueba", "en": "Test user"}


def _due(owner: str) -> List[tuple]:
    """Errands in the order they deserve: never visited, then the app changed since, then the oldest visit."""
    here = service.checkouts()
    book = errands.catalogue(service._data_dir())
    rows = service.sessions(owner, limit=200)
    ranked = []
    for app, row in book.items():
        for errand in row["errands"]:
            last = next((item for item in rows if item["app"] == app and item.get("errand") == errand["id"] and item["state"] == "done" and not item.get("note")), None)
            changed = bool(last and app in here and last.get("commit") != service.source_commit(here[app]))
            ranked.append((0 if last is None else 1 if changed else 2, last["created"] if last else 0, app, errand["id"]))
    ranked.sort()
    out: List[tuple] = []
    for turn in range(3):                                     # one of each app before a second one of any
        for _, _, app, errand_id in ranked:
            if (app, errand_id) not in out and sum(item[0] == app for item in out) <= turn:
                out.append((app, errand_id))
    return out


def snag_key(record: Dict[str, Any]) -> str:
    snag = record["snag"]
    label = re.sub(r"\W+", "-", errands.plain(snag.get("label") or snag["where"]))[:40].strip("-")
    return f"visit:{record['app']}:{record['errand']}:{label}"


async def work(brain: Any, owner: str, day: str) -> List[Dict[str, Any]]:
    """Visit, choose the worst snag that is not already on the table, try to mend it and leave the piece."""
    from src.night import store
    if not service._setting("test_users_night", True):
        return []
    loop = asyncio.get_running_loop()
    halted: List[BaseException] = []

    async def visit(app: str, errand_id: str, **extra: Any) -> Dict[str, Any]:
        brain.check()
        chooser = service.model_chooser(owner, loop, brain=brain)
        plain_ask = chooser.ask

        def ask(talk: Any, picture: Any) -> str:
            try:
                return plain_ask(talk, picture)
            except Exception as exc:
                if type(exc).__name__ == "Stopped":
                    halted.append(exc)
                raise
        chooser.ask = ask
        record = await asyncio.to_thread(lambda: service.visit(owner, app, errand_id, chooser, stop=lambda: bool(halted), **extra))
        if halted:
            raise halted[0]
        return record

    seen: List[Dict[str, Any]] = []
    failures = 0
    for app, errand_id in _due(owner):
        if len(seen) >= VISITS or failures >= 3:
            break
        record = await visit(app, errand_id)
        if record["state"] == "done":
            seen.append(record)
        else:
            failures += 1
            logger.info("test_users: %s/%s could not be visited: %s", app, errand_id, record.get("error"))
    known = {piece["key"] for piece in store.pieces(owner, limit=200) if piece.get("kind") == "visit"
             and (piece["state"] in ("ready", "discarded") or time.time() - piece["created"] < 14 * 86400)}
    worst = sorted((row for row in seen if row.get("snag") and snag_key(row) not in known), key=lambda row: -row["snag"]["points"])
    pieces = []
    if worst and worst[0]["snag"]["points"] >= 4:
        pieces.append(await _piece(brain, owner, day, worst[0], len(seen), visit))
    await _walks(brain, owner)
    return pieces


async def _walks(brain: Any, owner: str) -> None:
    here = service.checkouts()
    stale = []
    for app, checkout in here.items():
        found = service.signals_of(app)
        if found is None or found.get("commit") != service.source_commit(checkout):
            stale.append((found["at"] if found else 0, app))
    for _, app in sorted(stale)[:WALKS]:
        brain.check()
        await asyncio.to_thread(service.walk, owner, app)


async def _piece(brain: Any, owner: str, day: str, record: Dict[str, Any], visits: int, visit: Any) -> Dict[str, Any]:
    from src.night import store
    snag, measured = record["snag"], record["measures"]
    name = (errands.catalogue(service._data_dir()).get(record["app"]) or {}).get("name") or record["app_name"]
    fix, refusal = None, ""
    loop = asyncio.get_running_loop()
    try:
        def ask(system: str, user: str) -> str:
            return asyncio.run_coroutine_threadsafe(brain.ask(system, user, max_tokens=5000), loop).result()

        def again(copied: Any) -> Dict[str, Any]:
            return asyncio.run_coroutine_threadsafe(visit(record["app"], record["errand"], checkout=copied, note="mend"), loop).result()
        checkout = await asyncio.to_thread(service.fetch, record["app"])
        fix = await asyncio.to_thread(mend.mend, ask, again, checkout, record["diary"], service.root() / "mend" / record["id"])
    except mend.NoMend as exc:
        refusal = str(exc)
    except Exception as exc:  # noqa: BLE001 - without a fix the film is still worth it
        if type(exc).__name__ == "Stopped":
            refusal = f"there was no time to try a change: {exc}"[:200]
        else:
            logger.warning("test_users: no change for %s", record["id"], exc_info=True)
            refusal = str(exc)[:200]
    piece = {
        "id": store.new_id("p_"), "owner": store.owner_key(owner), "day": day, "state": "ready", "created": record["created"], "finished": time.time(),
        "key": snag_key(record), "source": "visit", "kind": "visit", "title": f"{name}: {record['text'].rstrip('.')}", "summary": snag["text"][record["lang"]],
        "why": {"es": f"el peor atasco de {visits} visitas", "en": f"the worst snag of {visits} visits"} if visits > 1 else {"es": "se atascó en su visita", "en": "got stuck on their visit"},
        "ref": {"app": record["app"], "app_name": name, "visit": record["id"]}, "visit": record["id"], "film": record["film"], "measures": measured, "snag": snag,
        "changes": [{"n": n, "kind": "changed", "where": edit["file"], "words": len(edit["replace"].split()), "why": (fix or {}).get("why", ""), "before": edit["find"], "after": edit["replace"]}
                    for n, edit in enumerate((fix or {}).get("edits") or [], 1)],
        "checks": _checks(record, fix), "refusal": refusal, "fix": fix and {"summary": fix["summary"], "second": fix["second"], "commit": record["commit"]}}
    if fix:
        path = Path(store.folder(piece["id"])) / "change.patch"
        path.write_bytes(fix["patch"].encode("utf-8", "surrogateescape"))
    return store.save_piece(piece)


def _checks(record: Dict[str, Any], fix: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    first = record["measures"]
    if not fix:
        return []
    second = fix["second_measures"]
    return [{"name": "builds", "ok": True, "es": "la app compila y arranca con el cambio", "en": "the app compiles and starts with the change"},
            {"name": "second_visit", "ok": True, "es": f"otro usuario con el mismo encargo lo hace en {second['steps']} pasos (el primero, {first['steps']}{'' if first['done'] else ' sin acabar'})",
             "en": f"another user with the same errand gets it done in {second['steps']} steps (the first one, {first['steps']}{'' if first['done'] else ' without finishing'})"},
            {"name": "app_tests", "ok": False, "es": "las pruebas de la app no se han pasado", "en": "the app's own tests have not been run"}]


def view(piece: Dict[str, Any]) -> Dict[str, Any]:
    base = f"/api/test-users/visits/{piece['visit']}/files"
    fix = piece.get("fix")
    ready = {"actions": ["keep", "discard", "continue"] if fix else ["discard", "continue"]} if piece["state"] == "ready" else {}
    return {"kind": "visit", "kind_label": LABEL, "video": f"{base}/{piece['film']['video']}", "poster": f"{base}/{piece['film']['poster']}", "snag": piece["snag"]["text"], "measures": piece["measures"],
            "fix": fix and fix["summary"], "refusal": piece.get("refusal") or "", "second": fix and fix["second"], **ready,
            "changes_text": fix["summary"] if fix else {"es": "sin arreglo propuesto", "en": "no fix proposed"},
            "thing": {"title": piece["ref"]["app_name"], "source": "visit", "app": piece["ref"]["app"], "app_name": piece["ref"]["app_name"], "uri": None, "type": None,
                      "url": f"/test-users?visit={piece['visit']}"},
            "preview": {"text": piece["snag"]["text"]["es"], "truncated": False, "format": "text", "url": None, "image": f"{base}/{piece['film']['poster']}"}}


def decide(owner: str, piece: Dict[str, Any], decision: str, reason: str = "") -> Dict[str, Any]:
    from src.night import store
    from src.night.targets import DecisionError
    where = {"kind": "visit", "url": f"/test-users?visit={piece['visit']}"}
    if decision == "continue":
        return where
    if decision == "discard":
        return {"kind": "nothing"}
    app = piece["ref"]["app"]
    if decision == "undo":
        applied = piece.get("applied") or {}
        if applied.get("kind") != "branch":
            return {"kind": "nothing"}
        try:
            return service.hub_json("POST", f"/api/app-source/{app}/branch/remove", {"branch": applied["branch"], "commit": applied["commit"]})
        except service.ServiceError as exc:
            raise DecisionError(str(exc), "conflict") from exc
    if not piece.get("fix"):
        raise DecisionError("There is no change to keep: only the film", "nothing")
    body = (Path(store.folder(piece["id"])) / "change.patch").read_bytes().decode("utf-8", "surrogateescape")
    name = "test-users/" + re.sub(r"[^a-z0-9]+", "-", f"{piece['ref']['visit'][2:8]}-{piece['key'].split(':')[2]}".lower()).strip("-")
    message = (piece["fix"]["summary"].get("en") or "Get a first-time user through").rstrip(".").split("\n")[0][:72]
    try:
        made = service.hub_json("POST", f"/api/app-source/{app}/branch", {"branch": name, "patch": body, "message": message, "base": piece["fix"]["commit"]})
    except service.ServiceError as exc:
        raise DecisionError(str(exc), "conflict") from exc
    return {"kind": "branch", "app": app, **{key: made[key] for key in ("branch", "commit", "on", "current", "files")}, "url": where["url"]}
