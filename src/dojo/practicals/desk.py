"""The rounds of practicals this Faustus keeps: started in a practice house, stopped, brought from a file and read again.

A round is ``<data>/dojo/rounds/<name>.jsonl``, one line per errand as `sitting.sit` leaves it, and ``<name>.json`` beside it with
where it ran, with which model and how it ended. One round runs at a time: the errands of a house share its apps.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.hoard_link.atomic import replace_with_retry
from . import rounds
from .cases import SUBJECTS, pick
from .folder import open_folder
from .house import HouseError
from .sitting import sit

logger = logging.getLogger(__name__)

NAME = re.compile(r"^[\w][\w .-]{0,59}$")
RESULT_CHARS = 1200


class RoundError(ValueError):
    """What stops a round, said for the person: `says` has both languages."""

    def __init__(self, es: str, en: str, status: int = 422):
        super().__init__(en)
        self.says, self.status = {"es": es, "en": en}, status


class _Running:
    def __init__(self, name: str, total: int):
        self.name, self.total, self.done, self.now = name, total, 0, ""
        self.stop = threading.Event()


_lock = threading.Lock()
_running: Optional[_Running] = None


def folder() -> Path:
    from src.constants import DATA_DIR
    return Path(DATA_DIR) / "dojo" / "rounds"


def _file(name: str, suffix: str = ".jsonl") -> Path:
    if not NAME.match(name or ""):
        raise RoundError("Un nombre corto, sin barras.", "A short name, without slashes.")
    return folder() / (name + suffix)


def _about(name: str) -> Dict[str, Any]:
    try:
        return json.loads(_file(name, ".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _keep(name: str, about: Mapping[str, Any]) -> None:
    path = _file(name, ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_suffix(".tmp").write_text(json.dumps(about, ensure_ascii=False, indent=1), encoding="utf-8")
    replace_with_retry(path.with_suffix(".tmp"), path)


# -- what there is ----------------------------------------------------------------------------------------------------------------
def errands() -> List[Dict[str, Any]]:
    """The errands as they read today: what is asked, what it is easy to get wrong and what is looked at to mark it."""
    today = dt.date.today()
    out = []
    for case in pick():
        case = case.on(today)
        out.append({"id": case.id, "subject": case.subject, "group": case.group, "apps": case.apps, "title": case.title, "ask": case.ask,
                    "trap": case.trap, "checks": [{"id": c.id, "says": c.says, "points": c.points, "must": c.must} for c in case.checks]})
    return out


def _row(name: str) -> Dict[str, Any]:
    about, path = _about(name), _file(name)
    records = rounds.read(path) if path.is_file() else []
    now = _running if _running and _running.name == name else None
    state = "running" if now else "interrupted" if about.get("state") == "running" else about.get("state") or "completed"
    return {"name": name, "model": about.get("model", ""), "house": about.get("house", ""), "language": about.get("language", "es"),
            "created": about.get("created") or (path.stat().st_mtime if path.is_file() else 0), "state": state, "error": about.get("error"),
            "total": now.total if now else about.get("total") or len(records), "done": now.done if now else len(records),
            "now": now.now if now else "", "marks": rounds.summary(records)}


def overview() -> Dict[str, Any]:
    names = sorted({p.stem for p in folder().glob("*.json*") if p.suffix in (".jsonl", ".json")}) if folder().is_dir() else []
    rows = sorted((_row(name) for name in names), key=lambda r: -float(r["created"] or 0))
    house = next((r["house"] for r in rows if r["house"]), "")
    return {"subjects": SUBJECTS, "errands": errands(), "rounds": rows, "house": house, "running": _running.name if _running else ""}


def exists(name: str) -> bool:
    return _file(name).is_file() or _file(name, ".json").is_file()


def one(name: str) -> Dict[str, Any]:
    """A round errand by errand: the mark, each check, what was answered and every call, with long results cut."""
    path = _file(name)
    if not path.is_file():
        raise RoundError("Esa ronda no está.", "That round is not here.", 404)
    out = []
    for r in rounds.read(path):
        turn = r.get("turn") or {}
        out.append({"case": r["case"], "subject": r["subject"], "group": r["group"], "state": r["state"], "error": r.get("error", ""),
                    "passed": bool(r.get("passed")), "score": r.get("score"), "language": r.get("language"),
                    "checks": [{"id": c["id"], "passed": c["passed"], "points": c.get("points"), "says": c.get("says"),
                                "found": _short(c.get("found"), 400)} for c in r.get("checks") or []],
                    "answer": turn.get("answer", ""), "asked": turn.get("asked") or [], "errors": turn.get("errors") or [], "stopped": turn.get("stopped", ""),
                    "seconds": turn.get("seconds"), "rounds": turn.get("rounds"), "tokens": turn.get("tokens"),
                    "calls": [{"app": c.get("app"), "tool": c.get("tool"), "ok": c.get("ok", True), "arguments": c.get("args"),
                               "result": _short(c.get("result"), RESULT_CHARS)} for c in turn.get("calls") or []]})
    return {**_row(name), "errands": out}


def compared(before: str, after: str) -> Dict[str, Any]:
    paths = [_file(before), _file(after)]
    if not all(p.is_file() for p in paths):
        raise RoundError("Falta una de las dos rondas.", "One of the two rounds is missing.", 404)
    return rounds.compare(*(rounds.read(p) for p in paths))


def _short(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


# -- running one ------------------------------------------------------------------------------------------------------------------
def start(name: str, *, house: str, url: str, model: str, language: str = "es", group: str = "", subject: str = "",
          ids: Sequence[str] = ()) -> Dict[str, Any]:
    """Ask the errands to the Faustus of a practice house. A round with that name goes on with what it lacks."""
    global _running
    path = _file(name)
    try:
        cases = pick(ids=list(ids), group=group, subject=subject)
    except KeyError as exc:
        raise RoundError(f"No hay ningún encargo {exc}.", f"There is no errand {exc}.") from exc
    if not cases:
        raise RoundError("No hay encargos así.", "There are no errands like that.")
    try:
        place = open_folder(house)
        endpoint = place.connect(url, model)
    except (HouseError, OSError, ValueError, KeyError) as exc:
        raise RoundError(f"La casa de prácticas no contesta: {exc}", f"The practice house does not answer: {exc}") from exc
    done = {r["case"] for r in rounds.read(path) if r["state"] == "done"} if path.is_file() else set()
    left = [c for c in cases if c.id not in done]
    with _lock:
        if _running:
            raise RoundError(f"Ya hay una ronda en marcha: {_running.name}.", f"A round is already running: {_running.name}.", 409)
        _running = mine = _Running(name, len(left))
    about = {**_about(name), "house": str(house), "model": model, "language": language, "state": "running", "error": None,
             "total": len(done) + len(left)}
    about.setdefault("created", time.time())
    _keep(name, about)

    def work() -> None:
        global _running
        state, error = "completed", None
        try:
            for case in left:
                if mine.stop.is_set():
                    state = "stopped"
                    break
                mine.now = case.id
                record = sit(place, case, language=language, route={"url": url, "model": model, "endpoint_id": endpoint}, cancelled=mine.stop.is_set)
                if mine.stop.is_set():
                    state = "stopped"
                    break
                with open(path, "a", encoding="utf-8") as out:
                    out.write(json.dumps(record, ensure_ascii=False) + "\n")
                mine.done += 1
        except Exception as exc:  # noqa: BLE001 - the round ends and says why
            logger.exception("a round of practicals ended early")
            state, error = "failed", str(exc)[:400]
        finally:
            try:
                _keep(name, {**about, "state": state, "error": error})
            finally:                            # whatever happens to its file, the next round can start
                with _lock:
                    _running = None

    threading.Thread(target=work, name="dojo-round", daemon=True).start()
    return _row(name)


def stop(name: str) -> Dict[str, Any]:
    if not _running or _running.name != name:
        raise RoundError("Esa ronda no está en marcha.", "That round is not running.", 409)
    _running.stop.set()
    return {"name": name, "state": "stopping"}


def bring(name: str, source: str) -> Dict[str, Any]:
    """Keep a round made elsewhere (``python -m src.dojo.practicals sit --out``)."""
    path, origin = _file(name), Path(source).expanduser()
    if path.exists():
        raise RoundError("Ya hay una ronda con ese nombre.", "There is already a round with that name.", 409)
    try:
        records = rounds.read(origin)
        assert records and all({"case", "subject", "group", "state"} <= set(r) for r in records)
    except (OSError, ValueError, KeyError, AssertionError) as exc:
        raise RoundError("Ese fichero no es una ronda de encargos.", "That file is not a round of errands.") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
    _keep(name, {"created": origin.stat().st_mtime, "state": "completed", "total": len(records), "from": str(origin),
                 "house": "", "model": next((r["model"] for r in records if r.get("model")), ""), "language": records[0].get("language", "es")})
    return _row(name)


def remove(name: str) -> Dict[str, Any]:
    """Take a round out of the list. Its files wait in ``removed`` and `restore` brings them back."""
    if _running and _running.name == name:
        raise RoundError("Párala antes de quitarla.", "Stop it before removing it.", 409)
    found = [p for p in (_file(name), _file(name, ".json")) if p.is_file()]
    if not found:
        raise RoundError("Esa ronda no está.", "That round is not here.", 404)
    for path in found:
        kept = path.parent / "removed" / path.name
        kept.parent.mkdir(exist_ok=True)
        path.replace(kept)
    return {"name": name, "removed": True}


def restore(name: str) -> Dict[str, Any]:
    kept = [p for p in ((folder() / "removed" / _file(name, s).name) for s in (".jsonl", ".json")) if p.is_file()]
    if not kept:
        raise RoundError("No hay nada que devolver con ese nombre.", "There is nothing to bring back with that name.", 404)
    if any((folder() / p.name).exists() for p in kept):
        raise RoundError("Ya hay una ronda con ese nombre.", "There is already a round with that name.", 409)
    for path in kept:
        path.replace(folder() / path.name)
    return _row(name)
