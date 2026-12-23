"""Test-user sessions: who runs now, what they left written, and the material for the morning.

    <data>/test_users/apps/<app>/          checkouts brought from the Hub (or the folders in ``test_users_apps_dir``)
    <data>/test_users/visits/<id>/         diary.json, one picture per step, film.mp4 and its poster
    <data>/test_users/signals/<app>.json   the last walk without a model
    <data>/test_users/errands.json         edits to the catalogue

One session at a time: a browser and an app on a machine that is also serving the person are enough.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.hoard_link.atomic import replace_with_retry
from src.process_hidden import run_hidden
from src.test_users import apps, errands

logger = logging.getLogger(__name__)

STATES = ("queued", "preparing", "running", "filming", "done", "failed", "stopped")
KEEP_VISITS = 120
_ID = re.compile(r"^(?:v|s)_[0-9a-f]{12}$")
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_lock = threading.RLock()
_one = threading.Lock()
_live: Dict[str, Dict[str, Any]] = {}
_stop: set = set()


class ServiceError(ValueError):
    """Something the person can put right; the message is for them."""


def root() -> Path:
    from src.constants import DATA_DIR
    return Path(DATA_DIR) / "test_users"


def _data_dir() -> Path:
    return root().parent


def _setting(key: str, default: Any) -> Any:
    try:
        from src.settings import get_setting
        value = get_setting(key, default)
        return default if value in (None, "") else value
    except Exception:  # noqa: BLE001 - used from the command line too
        return default


# -- the apps ------------------------------------------------------------------------------------------------------

def _folders() -> List[Path]:
    extra = str(_setting("test_users_apps_dir", "") or os.environ.get("TEST_USERS_APPS_DIR", ""))
    return [Path(part).expanduser() for part in extra.split(os.pathsep) if part.strip()] + [root() / "apps"]


def checkouts() -> Dict[str, apps.Checkout]:
    return apps.find_checkouts([folder for folder in _folders() if folder.is_dir()])


def fetch(app: str) -> apps.Checkout:
    """The installed version of an app, from the Hub. A checkout the person keeps in their own folder is used as it is."""
    current = checkouts().get(app)
    ours = root() / "apps" / app
    if current and current.folder != ours.resolve():
        return current
    try:
        body, commit = _from_hub(app)
    except ServiceError:
        if current:
            return current                                   # the Hub is off: the last version it gave is still good
        raise
    marker = ours / ".git" / "test-users-commit"
    if current and marker.is_file() and marker.read_text().strip() == commit:
        return current
    fresh = ours.with_name(app + ".new")
    apps.clear(fresh)
    fresh.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(body)) as tar:
        tar.extractall(fresh, filter="data")
    for args in (["init", "-q"], ["add", "-A", "-f"], ["-c", "user.name=test-users", "-c", "user.email=test-users@localhost", "commit", "-qm", commit]):
        run_hidden(["git", "-C", str(fresh), "-c", "core.autocrlf=false", *args], check=True, capture_output=True, timeout=180)
    (fresh / ".git" / "test-users-commit").write_text(commit)
    for kept in (".venv", "node_modules"):                   # installed once; prepare() renews it when the lists change
        if (ours / kept).is_dir() and not (fresh / kept).exists():
            shutil.move(str(ours / kept), str(fresh / kept))
    apps.clear(ours)
    fresh.rename(ours)
    found = apps.read_checkout(ours)
    if not found:
        raise ServiceError(f"{app} has no faustus-plugin.json")
    return found


def source_commit(checkout: apps.Checkout) -> str:
    """The commit of the app's own repository, also for a copy that came from the Hub."""
    marker = checkout.folder / ".git" / "test-users-commit"
    return marker.read_text().strip() if marker.is_file() else checkout.commit()


def _hub(method: str, path: str, body: Any = None, timeout: float = 60.0) -> tuple:
    from src import hub_link
    where = hub_link.location()
    try:
        token = Path(where["token_file"]).read_text(encoding="utf-8").strip() if where["token_file"] else ""
    except OSError:
        token = ""
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    req = urllib.request.Request(where["url"] + path, method=method, headers=headers, data=None if body is None else json.dumps(body).encode())
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), {}
    except (OSError, ValueError) as exc:
        raise ServiceError(f"The Hub is not answering: {exc}") from exc


def _from_hub(app: str) -> tuple:
    status, body, headers = _hub("GET", f"/api/app-source/{app}", timeout=180)
    commit = next((value for key, value in headers.items() if key.lower() == "x-app-commit"), "")
    if status != 200 or not commit:
        raise ServiceError(f"The Hub did not give the source of {app} (HTTP {status})")
    return body, commit


def hub_json(method: str, path: str, body: Any = None) -> Dict[str, Any]:
    status, raw, _ = _hub(method, path, body)
    try:
        data = json.loads(raw)
    except ValueError:
        data = {"error": f"HTTP {status}"}
    if status >= 400 or data.get("ok") is False:
        raise ServiceError(str(data.get("error") or f"HTTP {status}"))
    return data


# -- records -------------------------------------------------------------------------------------------------------

def _folder(ident: str) -> Path:
    if not _ID.match(ident or ""):
        raise ServiceError("Unknown session")
    return root() / "visits" / ident


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    replace_with_retry(temp, path)


def _read(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save(record: Dict[str, Any]) -> Dict[str, Any]:
    record["updated"] = time.time()
    _write(_folder(record["id"]) / "session.json", {key: value for key, value in record.items() if key != "diary"})
    return record


def get(owner: str, ident: str) -> Dict[str, Any]:
    record = _live.get(ident) or _read(_folder(ident) / "session.json")
    if not record or record.get("owner", "") != (owner or ""):
        raise ServiceError("Unknown session")
    if ident not in _live and record["state"] not in ("done", "failed", "stopped"):
        record = _save({**record, "state": "failed", "error": "Faustus was restarted in the middle"})
    diary = record.get("diary") or _read(_folder(ident) / "diary.json")
    return {**record, "diary": diary}


def sessions(owner: str, *, app: str = "", limit: int = 40) -> List[Dict[str, Any]]:
    rows = []
    for path in (root() / "visits").glob("*/session.json") if (root() / "visits").is_dir() else []:
        row = _live.get(path.parent.name) or _read(path)
        if row and row.get("owner", "") == (owner or "") and (not app or row["app"] == app):
            rows.append({key: value for key, value in row.items() if key != "diary"})
    return sorted(rows, key=lambda row: -row["created"])[:max(1, min(limit, 200))]


def file(owner: str, ident: str, name: str) -> Path:
    get(owner, ident)
    if not re.fullmatch(r"(?:\d{2}|end)\.jpg|film(?:-poster)?\.(?:mp4|webm|jpg)", name):
        raise ServiceError("Unknown file")
    path = _folder(ident) / name
    if not path.is_file():
        raise ServiceError("Unknown file")
    return path


def remove(owner: str, ident: str) -> None:
    record = get(owner, ident)
    if ident in _live:
        raise ServiceError("Stop it first")
    shutil.rmtree(_folder(record["id"]), ignore_errors=True)


def prune() -> None:
    rows = sorted((root() / "visits").glob("*/session.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in rows[KEEP_VISITS:]:
        shutil.rmtree(path.parent, ignore_errors=True)


# -- running -------------------------------------------------------------------------------------------------------

def _new(owner: str, kind: str, app: str, **extra: Any) -> Dict[str, Any]:
    record = {"id": ("v_" if kind == "visit" else "s_") + uuid.uuid4().hex[:12], "owner": owner or "", "kind": kind, "app": app,
              "state": "queued", "created": time.time(), **extra}
    _live[record["id"]] = record
    return _save(record)


def _ffmpeg() -> str:
    from src.media_bins import which
    return str(which("ffmpeg") or "")


class _Running:
    """An instance of the app for one session, thrown away afterwards."""

    def __init__(self, record: Dict[str, Any], checkout: Optional[apps.Checkout] = None):
        self.record = record
        self.given = checkout
        self.work = root() / "run" / record["id"]

    def __enter__(self) -> "_Running":
        self.checkout = self.given or fetch(self.record["app"])
        self.record.update(app_name=self.checkout.name, commit=source_commit(self.checkout))
        self.python = apps.prepare(self.checkout, root() / "logs" / f"{self.checkout.id}.prepare.log")
        self.instance = apps.start(self.checkout, self.work, python=self.python)
        return self

    def again(self) -> None:
        self.instance.stop()
        self.instance = apps.start(self.checkout, self.work, python=self.python)

    def __exit__(self, *exc: Any) -> None:
        if getattr(self, "instance", None):
            self.instance.stop()
        shutil.rmtree(self.work, ignore_errors=True)


def _why(exc: BaseException) -> str:
    """The reason in one line: the browser adds a frame and its log under its own."""
    return re.split(r"\s*[╔\n]", str(exc).strip(), maxsplit=1)[0][:600]


def _guarded(record: Dict[str, Any], work: Callable[[], None]) -> Dict[str, Any]:
    with _one:
        try:
            if record["id"] in _stop:
                record["state"] = "stopped"
            else:
                record["state"] = "preparing"
                _save(record)
                work()
        except (apps.AppError, errands.ErrandError, ServiceError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            logger.info("test_users: session %s of %s: %s", record["id"], record["app"], exc)
            record.update(state="failed", error=_why(exc))
        except Exception as exc:  # noqa: BLE001 - it must never stay «running» for ever
            logger.exception("test_users: session %s of %s broke", record["id"], record["app"])
            record.update(state="failed", error=f"{type(exc).__name__}: {_why(exc)}")
        finally:
            record["finished"] = time.time()
            _save(record)
            _live.pop(record["id"], None)
            _stop.discard(record["id"])
    return record


def visit(owner: str, app: str, errand_id: str, chooser: Any, *, persona: str = "calm", device: str = "desktop", lang: str = "es",
          max_steps: int = 0, record: Optional[Dict[str, Any]] = None, stop: Optional[Callable[[], bool]] = None,
          checkout: Optional[apps.Checkout] = None, note: str = "") -> Dict[str, Any]:
    """One visit from beginning to end, in the calling thread. ``checkout`` tries a copy of the app with a change in it."""
    from src.test_users import film, visitor
    errand = errands.find(app, errand_id, _data_dir())
    record = record or _new(owner, "visit", app, errand=errand_id, text=errands.text(errand, lang), persona=persona, device=device, lang=lang, by=chooser.name, note=note)

    def progress(diary: Dict[str, Any]) -> None:
        record["diary"] = diary
        record["step"] = len(diary["steps"])

    def work() -> None:
        from playwright.sync_api import sync_playwright
        folder = _folder(record["id"])
        with _Running(record, checkout) as running:
            record["sample_failed"] = errands.prepare(errand, running.instance)
            if errands.done(errand["check"], instance=running.instance):
                raise errands.ErrandError("The errand is already done before starting: its check does not tell anything")
            record["state"] = "running"
            _save(record)
            with sync_playwright() as playwright:
                from src.test_users.signals import launch
                browser = launch(playwright)
                try:
                    diary = visitor.Visit(browser, running.instance, errand, chooser, folder, lang=lang, persona=persona, device=device,
                                          max_steps=max_steps or visitor.MAX_STEPS, on_step=progress,
                                          stop=lambda: record["id"] in _stop or bool(stop and stop())).run()
                finally:
                    browser.close()
        diary["commit"] = record["commit"]
        _write(folder / "diary.json", diary)
        record.update(diary=diary, done=diary["done"], result=diary["state"], measures=diary["measures"], snag=diary["snag"])
        if diary["state"] == "broken":
            raise RuntimeError(diary["error"])
        if diary["steps"]:
            record["state"] = "filming"
            _save(record)
            record["film"] = film.make(diary, folder, folder / "film.mp4", _ffmpeg(), lang=lang)
        record["state"] = "stopped" if diary["state"] == "stopped" else "done"

    return _guarded(record, work)


def walk(owner: str, app: str, *, lang: str = "es", seconds: float = 420.0, record: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The signals of one app, with the catalogue's sample data in it when there is any."""
    from src.test_users import signals
    record = record or _new(owner, "signals", app, lang=lang)

    def work() -> None:
        with _Running(record) as running:
            sample = (errands.catalogue(_data_dir()).get(app) or {}).get("sample") or []
            record["sample_failed"] = errands.prepare({"sample": sample}, running.instance)
            record["state"] = "running"
            _save(record)

            def alive() -> bool:
                return running.instance.request("GET", running.checkout.health_path)[0] == 200
            report = signals.audit(running.instance.url, seconds=seconds, presses=110, lang=lang, alive=alive, revive=running.again,
                                   on_step=lambda section: record.update(section=section))
        report.update(app=app, name=record["app_name"], commit=record["commit"], at=time.time(), session=record["id"])
        before = signals_of(app)
        if before:
            known = {(row["kind"], row["what"]) for row in before["findings"]}
            for row in report["findings"]:
                row["new"] = (row["kind"], row["what"]) not in known
        _write(root() / "signals" / f"{app}.json", report)
        record.update(state="done", counts={str(level): sum(row["severity"] == level for row in report["findings"]) for level in (1, 2, 3)},
                      result=report["error"] or "done")

    return _guarded(record, work)


def signals_of(app: str) -> Optional[Dict[str, Any]]:
    return _read(root() / "signals" / f"{app}.json") if re.fullmatch(r"[\w-]+", app or "") else None


def stop(owner: str, ident: str) -> Dict[str, Any]:
    record = get(owner, ident)
    if ident in _live:
        _stop.add(ident)
    return {key: value for key, value in record.items() if key != "diary"}


# -- the model as a visitor ----------------------------------------------------------------------------------------

def model_chooser(owner: str, loop: asyncio.AbstractEventLoop, *, model: str = "", brain: Any = None) -> Any:
    """A chooser that asks the house model from the session's thread. With ``brain``, the night's manners apply."""
    from src import fresh_llm
    from src.test_users.visitor import ModelChooser
    if brain:                                                # the night's own choice: never a paid model unless it says so
        why = brain.usable()
        if why:
            from src.night.brain import Stopped
            raise Stopped("model", why)
    route = brain.route() if brain else fresh_llm._route(owner, model)
    url, name = route[0], route[1]
    if not url:
        raise ServiceError("There is no model configured")
    sees = _can_see(url, name)

    async def once(talk: List[Dict[str, Any]], picture: Optional[bytes]) -> str:
        sent = talk
        if sees and picture:
            import base64
            image = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(picture).decode()}}
            sent = [talk[0], {"role": "user", "content": [{"type": "text", "text": talk[1]["content"]}, image]}, *talk[2:]]
        text, info = await fresh_llm.ask(owner, sent, route=route, max_tokens=3000, timeout=240, run_id="test-users")
        chooser.name = str(info.get("model") or name)
        return text

    async def polite(talk: List[Dict[str, Any]], picture: Optional[bytes]) -> str:
        text = await brain.yielding(lambda: once(talk, picture))
        brain.calls += 1
        brain.tokens += (sum(len(str(row["content"])) for row in talk) + len(text)) // 4
        return text

    def ask(talk: List[Dict[str, Any]], picture: Optional[bytes]) -> str:
        return asyncio.run_coroutine_threadsafe((polite if brain else once)(talk, picture), loop).result()

    chooser = ModelChooser(ask, name)
    return chooser


def _can_see(url: str, model: str) -> bool:
    try:
        from src.chat_helpers import model_supports_vision
        return bool(model_supports_vision(model, url))
    except Exception:  # noqa: BLE001 - without an answer, the texts on the screen are enough
        return False


# -- what the page and the tools use -------------------------------------------------------------------------------

def start(owner: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Queue a visit (``errand``) or a walk (``kind: signals``) and answer at once."""
    app = str(body.get("app") or "").strip()
    kind = "signals" if body.get("kind") == "signals" else "visit"
    lang = "en" if body.get("lang") == "en" else "es"
    if not re.fullmatch(r"[\w-]+", app):
        raise ServiceError("Say which app")
    if kind == "signals":
        record = _new(owner, kind, app, lang=lang)
        _in_thread(lambda: walk(owner, app, lang=lang, record=record))
        return record
    errand = errands.find(app, str(body.get("errand") or ""), _data_dir())
    persona = body.get("persona") if body.get("persona") in ("calm", "hurry") else "calm"
    device = body.get("device") if body.get("device") in ("desktop", "phone") else "desktop"
    if body.get("by") == "words":
        from src.test_users.visitor import WordChooser
        chooser = WordChooser()
    else:
        chooser = model_chooser(owner, asyncio.get_running_loop(), model=str(body.get("model") or ""))
    record = _new(owner, kind, app, errand=errand["id"], text=errands.text(errand, lang), persona=persona, device=device, lang=lang, by=chooser.name)
    _in_thread(lambda: visit(owner, app, errand["id"], chooser, persona=persona, device=device, lang=lang, record=record))
    return record


def _in_thread(work: Callable[[], Any]) -> None:
    threading.Thread(target=work, daemon=True, name="test-users").start()


def overview(owner: str) -> Dict[str, Any]:
    """Apps with their errands, how their last visit went and what the last walk found."""
    here = checkouts()
    book = errands.catalogue(_data_dir(), include_off=True)
    rows = sessions(owner, limit=200)
    out = []
    for app in sorted(set(book) | set(here), key=lambda ident: (ident not in book, ident)):
        found = signals_of(app)
        errand_rows = []
        for errand in (book.get(app) or {}).get("errands", []):
            last = next((row for row in rows if row["app"] == app and row.get("errand") == errand["id"] and row["state"] in ("done", "failed") and not row.get("note")), None)
            errand_rows.append({"id": errand["id"], "es": errands.text(errand, "es"), "en": errands.text(errand, "en"), "raw_es": errand.get("es", ""), "raw_en": errand.get("en", ""),
                                "check": errand.get("check"), "clicks": errand.get("clicks") or 0, "off": bool(errand.get("off")), "origin": errand["origin"], "last": last})
        out.append({"app": app, "name": (book.get(app) or {}).get("name") or (here[app].name if app in here else app), "here": app in here, "errands": errand_rows,
                    "signals": found and {"at": found["at"], "commit": found["commit"], "counts": {str(level): sum(row["severity"] == level for row in found["findings"]) for level in (1, 2, 3)}}})
    return {"apps": out, "live": [{key: value for key, value in row.items() if key != "diary"} for row in list(_live.values()) if row["owner"] == (owner or "")],
            "recent": rows[:30]}
