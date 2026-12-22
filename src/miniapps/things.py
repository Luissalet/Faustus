"""src/miniapps/things.py -- the kept mini apps as things of the family.

The routes every app of the family answers (`src/hoard_link/fam_materials.py`): which there are, a look at one with the
picture of how it is now, and one of them as a file (`miniapp/html`, the whole app in one page with its data;
`table/csv`, its longest list; `data/json`, what it keeps). With them the Hub shows the apps on the Desk, opens each one in its window and offers them
to the other apps; an earlier version can be compared with the one of today.

The picture is taken again some seconds after the last change (`touched`), and then the Hub is told.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src import panels
from src.hoard_link import fam_materials as fm

from . import data, house, probe, store

logger = logging.getLogger(__name__)
KIND = "miniapp"
MANIFEST = Path(__file__).with_name("family.json")
QUIET_S = 12.0              # a picture waits for this long without changes
LONGEST_S = 120.0           # and never longer than this
_waiting: Dict[str, List[float]] = {}
_lock = threading.Lock()
_wake = threading.Event()
_worker: Optional[threading.Thread] = None


def uri(app_id: str) -> str:
    return fm.uri_of("faustus", KIND, app_id)


def _card(app_id: str) -> Dict[str, Any]:
    try:
        return json.loads((store._folder(app_id) / "card.json").read_text(encoding="utf-8"))  # noqa: SLF001
    except (OSError, ValueError):
        return {}


def _when(*values: Any) -> str:
    """The latest of some dates, in UTC. One without a zone is of this computer (`panels` writes them like that)."""
    found = []
    for v in values:
        try:
            found.append(datetime.fromisoformat(str(v or "")).astimezone(timezone.utc))
        except ValueError:
            continue
    return max(found).isoformat(timespec="seconds") if found else ""


def things(q: fm.Query) -> List[Dict[str, Any]]:
    out = []
    for a in store.list_apps(drafts=False):
        if q.id and a["id"] != q.id:
            continue
        card = _card(a["id"])
        out.append(fm.thing(KIND, a["id"], a["name"], updated=_when(a["changed"], card.get("at")), created=_when(a["created"]),
                            revision=f"{a['version']}.{card.get('seq', 0)}" + (f".{card['turn']}" if card.get("turn") else ""), summary=a["summary"] or a["description"]))
    return out


def _fields(rows: List[Dict[str, Any]]) -> List[str]:
    seen: Dict[str, int] = {}
    for r in rows:
        for k, v in r.items():
            if k not in ("id", "pos") and not isinstance(v, (dict, list)):
                seen[k] = seen.get(k, 0) + 1
    return sorted(seen, key=lambda k: (k == "at", -seen[k]))[:7]


_INSTANT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d")


def _said(value: Any) -> Any:
    """A cell to be read: a moment without its seconds nor its zone, as this computer says it."""
    if isinstance(value, str) and _INSTANT.match(value):
        try:
            when = datetime.fromisoformat(value)
            return (when.astimezone() if when.tzinfo else when).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return value
    return value


def _tables(kept: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for name, rows in sorted(kept["lists"].items(), key=lambda p: -len(p[1]))[:3]:
        cols = _fields(rows[-200:])
        if cols:
            out.append(fm.table(cols, [[_said(r.get(c)) for c in cols] for r in reversed(rows[-50:])], total=len(rows)))
    return out


def preview(ref: fm.Ref) -> Optional[List[Dict[str, Any]]]:
    try:
        a = store.get(ref.id, code=False)
        folder, kept = store._folder(ref.id), data.read(ref.id)  # noqa: SLF001
    except panels.PanelError:
        return None
    if not (folder / "card.json").is_file() and not (folder / "card.png").is_file():
        shoot(ref.id)                                    # just kept: its first picture is taken now
    shot = next((f for f in (folder / "card.png", folder / "check.png") if f.is_file()), None)
    size = a["size"] if shot and shot.name == "card.png" else (900, 720)
    blocks = [fm.image(shot, alt=a["name"], width=size[0], height=size[1])] if shot else []
    blocks.append(fm.facts([(("Ahora", "Now"), a["summary"]), (("Qué hace", "What it does"), a["description"]), (("Se pidió", "Asked for"), a["request"]), (("Versión", "Version"), a["version"]),
                            (("Usa", "Uses"), ", ".join(a["uses"]))]))
    return blocks + _tables(kept)


def _sheet(kept: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The longest list of an app, for a spreadsheet."""
    name, rows = max(kept["lists"].items(), key=lambda p: len(p[1]), default=("", []))
    if not rows:
        return None
    fields = [k for k in dict.fromkeys(k for r in rows for k in r) if k not in ("id", "pos")]
    out = io.StringIO()
    sheet = csv.writer(out, lineterminator="\n")
    sheet.writerow(fields)
    sheet.writerows([json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else "" if v is None else _said(v) for v in (r.get(k) for k in fields)] for r in rows)
    return fm.content(out.getvalue(), "table/csv", title=name)


def material(ref: fm.Ref, wanted: str) -> Optional[Dict[str, Any]]:
    try:
        if wanted == "miniapp/html":
            return fm.content(store.single_file(ref.id), "miniapp/html")
        kept = data.read(ref.id)
        if wanted == "table/csv":
            return _sheet(kept)
        return fm.data({"app": store.meta(ref.id)["name"], "lists": kept["lists"], "values": {k: v for k, v in kept["values"].items() if not k.startswith(data.CACHED)}}, "data/json")
    except panels.PanelError:
        return None


def past(ref: fm.Ref, revision: str, at: str) -> Optional[Dict[str, Any]]:
    """The code of an earlier version, and what had been asked for then."""
    try:
        rows = store.versions(ref.id)
        if revision:
            row = next((r for r in rows if str(r["version"]) == revision.split(".")[0]), None)
        else:
            when = fm.iso(at) or ""
            row = next((r for r in rows if (fm.iso(r["at"]) or "") <= when), None)
        if row is None:
            return None
        code = store.get(ref.id, version=row["version"])["code"]
    except panels.PanelError:
        return None
    return {"revision": f"{row['version']}.0", "updated": row["at"], "blocks": [fm.code(code, "javascript"), fm.facts([(("Versión", "Version"), row["version"]), (("Se pidió", "Asked for"), row["note"])])]}


def install(app: Any) -> None:
    fm.install_fastapi(app, "faustus", things=things, preview=preview, material=material, manifest=str(MANIFEST), past=past)


# -- the picture, and telling the Hub -------------------------------------------------------------------------------------------
def tell(app_id: str, what: str, title: str = "") -> bool:
    """Say on the family's bus that an app is new, has changed or is gone: the Desk asks again at once."""
    try:
        from src.night import family as night_family
        status, _ = night_family.hub("POST", "/api/events", {"type": f"faustus.miniapp.{what}", "source": "faustus", "data": {"uri": uri(app_id), "title": title}}, 5)
        return status is not None and status < 400
    except Exception:  # noqa: BLE001 - without a Hub there is nobody to tell
        return False


def shoot(app_id: str) -> bool:
    """The app as it is now, at its own size, for its card, with its live line. Taken again only because it is another day,
    it is the same thing: a little different, and no more recent."""
    a = store.get(app_id, code=False)
    folder, seq, old = store._folder(app_id), data.read(app_id)["seq"], _card(app_id)  # noqa: SLF001
    done: Dict[str, Any] = {}
    try:
        done = probe.picture(store.page(app_id), store.boot(app_id, mode="memory"), folder / "card.png", size=a["size"], build=store.meta(app_id)["app"].get("build"), reader=house.probe_reader)
    except Exception as exc:  # noqa: BLE001 - no browser: the last picture stays
        logger.info("miniapps: no picture of %s: %s", app_id, str(exc)[:200])
    now, same = datetime.now().astimezone(), bool(old.get("picture")) and (old.get("seq"), old.get("version")) == (seq, a["version"])
    if isinstance(done.get("summary"), str) and done["summary"].strip() != a["summary"]:
        store.set_app(app_id, summary=re.sub(r"\s+", " ", done["summary"]).strip()[:160])
    panels._write(folder / "card.json", json.dumps({"at": old["at"] if same else now.isoformat(timespec="seconds"), "seq": seq, "version": a["version"], "day": now.date().isoformat(),  # noqa: SLF001
                                                    "turn": int(old.get("turn") or 0) + 1 if same else 0, "picture": bool(done)}))
    return bool(done)


_DATED = re.compile(r"\b(?:now|today|same(?:Day|Week|Month|Year)|ago|when|daysBetween|weekStart|lastDays|monthDays|useTick|Date)\s*\(")


def new_day() -> int:
    """The ones that speak of today, or of this week, say another thing after midnight, also if nobody has opened them."""
    today, count = datetime.now().astimezone().date().isoformat(), 0
    for a in store.list_apps(drafts=False):
        card = _card(a["id"])
        if card.get("picture") and card.get("day") != today and _DATED.search(store.get(a["id"])["code"] or ""):
            touched(a["id"], "day")
            count += 1
    return count


def _name(app_id: str) -> str:
    try:
        return store.meta(app_id)["name"]
    except panels.PanelError:
        return ""


def _fresh(app_id: str) -> bool:
    """Its picture is of how it is now."""
    card = _card(app_id)
    return bool(card.get("picture")) and card.get("day") == datetime.now().astimezone().date().isoformat() and card.get("seq") == data.read(app_id)["seq"] and card.get("version") == store.meta(app_id)["version"]


def touched(app_id: str, what: str = "changed") -> None:
    """Something of a kept app is another now. Called on every change; it answers at once."""
    global _worker
    now = time.monotonic()
    with _lock:
        if what == "removed":
            _waiting.pop(app_id, None)
            threading.Thread(target=tell, args=(app_id, "removed"), daemon=True).start()
            return
        if what == "kept":                    # it is on the Desk at once; its picture is taken when it is asked for
            threading.Thread(target=lambda: tell(app_id, "changed", _name(app_id)), daemon=True).start()
        first = _waiting.get(app_id, [now])[0]
        _waiting[app_id] = [first, now if what == "changed" else now - QUIET_S]
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="miniapp-cards", daemon=True)
            _worker.start()
    _wake.set()


def _work() -> None:
    global _worker
    while True:
        now = time.monotonic()
        with _lock:
            ready = [a for a, (first, last) in _waiting.items() if now - last >= QUIET_S or now - first >= LONGEST_S]
            for a in ready:
                _waiting.pop(a)
            if not ready and not _waiting:
                _worker = None
                return
        for a in ready:
            try:
                if store.meta(a)["app"].get("state") == "draft":
                    continue
                if not _fresh(a):
                    shoot(a)
                    tell(a, "changed", store.meta(a)["name"])
            except panels.PanelError:
                continue
            except Exception:  # noqa: BLE001
                logger.exception("miniapps: the card of %s", a)
        if not ready:
            _wake.wait(1.0)
            _wake.clear()
