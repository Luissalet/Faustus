"""src/miniapps/store.py -- a mini app is a user panel written with the kit (src/panels.py keeps the folder and the versions).

What a mini app adds lives under the `app` key of its panel.json:

    {"kit": 1, "build": "8e58…", "lang": "es", "state": "draft" | "saved", "summary": "3 esta semana",
     "request": "Hazme un contador de lavadoras", "session": "…", "size": [480, 720], "uses": ["cookhoard"], "test": {…}, "health": {…}}

and next to each version, `versions/<n>.json`: what was asked for, who made it, with which kit and when. Going back
writes a new version from an old one; the data stays as it is unless it is asked to go back too.
A draft is an app made in a conversation that nobody has kept yet: it works, and it is in no list but its own.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src import panels

from . import data, kits, shell

logger = logging.getLogger(__name__)
TEST_KEYS = ("ok", "tested", "problems", "controls", "ms", "build", "at", "why")
RESERVED = {"kit", "jobs", "make", "examples", "icon", "asset", "bring", "panel", "app", "apps"}      # words of the addresses: an app cannot be called just that


def _err(detail: str, cls: str = "miniapp.bad_args") -> panels.PanelError:
    return panels.PanelError(detail, cls)


def _folder(app_id: str):
    return panels._existing(app_id)  # noqa: SLF001


def meta(app_id: str) -> Dict[str, Any]:
    m = panels._read_meta(_folder(app_id))  # noqa: SLF001
    if not isinstance(m.get("app"), dict):
        raise _err(f"{app_id} is a panel written by hand, not a mini app", "miniapp.not_an_app")
    return m


def touched(app_id: str, what: str = "changed") -> None:
    """A kept app is another now, or its data is: its picture is taken again and the Hub hears about it (things.py)."""
    try:
        from . import things
        things.touched(app_id, what)
    except Exception:  # noqa: BLE001 - the change is made; the picture can wait
        logger.debug("miniapps: touched", exc_info=True)


def used(app_id: str) -> None:
    """What it keeps has changed: it is what the person has just been with. Written down once a minute at most."""
    now, app = datetime.now().astimezone(), meta(app_id)["app"]
    try:
        old = datetime.fromisoformat(str(app.get("changed"))).astimezone()
    except ValueError:
        old = None
    if old and abs((now - old).total_seconds()) < 60:
        touched(app_id)
    else:
        set_app(app_id, changed=now.isoformat(timespec="seconds"))


def set_app(app_id: str, **changes: Any) -> Dict[str, Any]:
    """Change the `app` part of panel.json. A key set to None goes away."""
    with panels._lock:  # noqa: SLF001
        d = _folder(app_id)
        m = panels._read_meta(d)  # noqa: SLF001
        app = {**(m.get("app") or {}), **changes}
        m["app"] = {k: v for k, v in app.items() if v is not None}
        panels._write(d / "panel.json", json.dumps(m, ensure_ascii=False, indent=2))  # noqa: SLF001
    if "changed" in changes and m["app"].get("state") != "draft":
        touched(app_id)
    return m


def public(m: Dict[str, Any]) -> Dict[str, Any]:
    app = m.get("app") or {}
    about = str(m.get("description") or "")
    return {"id": m["id"], "name": m.get("name"), "icon": m.get("icon"), "description": "" if about.casefold() == str(m.get("name")).casefold() else about, "version": m.get("version"),
            "created": m.get("created"), "updated": m.get("updated"), "changed": app.get("changed") or m.get("updated"), "state": app.get("state") or "saved",
            "summary": app.get("summary") or "", "lang": app.get("lang") or "es", "request": app.get("request") or "", "size": app.get("size") or [480, 720],
            "uses": app.get("uses") or [], "example": app.get("example") or "", "test": {k: v for k, v in (app.get("test") or {}).items() if k in TEST_KEYS}, "health": app.get("health"),
            "url": f"/apps/{m['id']}", "session": app.get("session") or ""}


def list_apps(*, drafts: bool = True) -> List[Dict[str, Any]]:
    out = []
    for p in panels.list_panels():
        if isinstance(p.get("app"), dict) and (drafts or p["app"].get("state") != "draft"):
            out.append(public(p))
    return sorted(out, key=lambda a: str(a["changed"] or ""), reverse=True)


def _note(app_id: str, version: int, note: Dict[str, Any]) -> None:
    now = time.time()
    body = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "ts": now, **{k: v for k, v in note.items() if v not in (None, "")}}
    panels._write(_folder(app_id) / "versions" / f"{version}.json", json.dumps(body, ensure_ascii=False, indent=1))  # noqa: SLF001


def _size(value: Any) -> List[int]:
    try:
        w, h = int(value[0]), int(value[1])
        return [max(320, min(w, 1600)), max(400, min(h, 1100))]
    except (TypeError, ValueError, IndexError):
        return [480, 720]


def create(name: str, code: str, css: str = "", *, icon: str = "", description: str = "", lang: str = "es", request: str = "", by: str = "agent", model: str = "",
           session: str = "", state: str = "draft", size: Any = None, uses: Any = None, app_id: Optional[str] = None) -> Dict[str, Any]:
    """Keep a new app as version 1. It does not test it: `maker.py` does that before calling here."""
    if not str(code or "").strip():
        raise _err("`code` is required")
    build = kits.pin()
    taken = {a["name"].casefold() for a in list_apps(drafts=False)}
    if name.casefold() in taken:                       # two with one name could not be told apart on the Desk nor in a sentence
        name = next(n for n in (f"{name} {i}" for i in range(2, 1000)) if n.casefold() not in taken)
    if not app_id and panels._slug(name) in RESERVED:  # noqa: SLF001
        app_id = next(i for i in (f"{panels._slug(name)}-{n}" for n in range(1, 1000)) if not (panels.root() / i).exists())  # noqa: SLF001
    out = panels.create(name, shell.compose(name, code, css, lang), icon=icon or None, description=description, panel_id=app_id or None)
    set_app(out["id"], kit=kits.VERSION, build=build, lang=lang, state=state, request=request[:2000], session=session or None, size=_size(size), uses=uses or None,
            changed=datetime.now().astimezone().isoformat(timespec="seconds"))
    _note(out["id"], 1, {"note": request[:2000], "by": by, "model": model, "build": build})
    if state != "draft":
        touched(out["id"], "kept")
    return get(out["id"], code=False)


def get(app_id: str, *, code: bool = True, version: Optional[int] = None) -> Dict[str, Any]:
    m = meta(app_id)
    out = public(m)
    if code:
        out.update({k: v for k, v in shell.parts(page(app_id, version)).items() if k in ("code", "css")})
        out["lists"] = data.lists(app_id)
    return out


def page(app_id: str, version: Optional[int] = None) -> str:
    """The stored page of the app, of today or of a version."""
    return panels.version_html(app_id, version) if version else panels.get(app_id)["html"]


def change(app_id: str, *, code: Optional[str] = None, css: Optional[str] = None, name: Optional[str] = None, icon: Optional[str] = None,
           description: Optional[str] = None, note: str = "", by: str = "agent", model: str = "", build: Optional[str] = None, uses: Any = None) -> Dict[str, Any]:
    """A new version of the page, with what was asked for. Nothing here touches the data."""
    m = meta(app_id)
    old = shell.parts(page(app_id))
    name = name or m["name"]
    new = None
    if code is not None or css is not None or name != m["name"]:
        new = shell.compose(name, old["code"] if code is None else code, old["css"] if css is None else css, m["app"].get("lang") or "es")
    done = panels.update(app_id, html=new, name=name, icon=icon, description=description)
    if done.get("html_changed"):
        build = kits.pin(build)
        _note(app_id, done["version"], {"note": note[:2000], "by": by, "model": model, "build": build})
        set_app(app_id, build=build, changed=datetime.now().astimezone().isoformat(timespec="seconds"), health=None, **({"uses": uses} if uses is not None else {}))
    return get(app_id, code=False)


def versions(app_id: str) -> List[Dict[str, Any]]:
    """Newest first: `{version, current, note, by, model, at}`."""
    m, folder, out = panels._read_meta(_folder(app_id)), _folder(app_id) / "versions", []  # noqa: SLF001
    for row in panels.versions(app_id)["versions"]:
        try:
            note = json.loads((folder / f"{row['version']}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            note = {}
        out.append({"version": row["version"], "current": row["version"] == m.get("version"), "note": note.get("note") or "", "by": note.get("by") or "", "model": note.get("model") or "",
                    "at": note.get("at") or row["saved"], "ts": note.get("ts"), "build": note.get("build"), "from": note.get("from")})
    return out


def restore(app_id: str, version: Any, *, with_data: bool = False, by: str = "person") -> Dict[str, Any]:
    """Back to a version (as a new one). With `with_data`, the data goes back to how it was when that version was left."""
    rows = versions(app_id)
    row = next((r for r in rows if str(r["version"]) == str(version)), None)
    if row is None:
        raise _err(f"there is no version {version}", "miniapp.not_found")
    was = panels.version_html(app_id, row["version"])
    title = shell.parts(was)["title"]
    build = row["build"] if kits.exists(row.get("build")) else None
    done = panels.update(app_id, html=was, name=title or None)
    if done.get("html_changed"):
        _note(app_id, done["version"], {"note": row["note"], "by": by, "from": row["version"], "build": build or kits.pin()})
        set_app(app_id, build=build or kits.current(), changed=datetime.now().astimezone().isoformat(timespec="seconds"), health=None)
    if with_data:
        after = next((r for r in reversed(rows) if r["version"] > row["version"] and r.get("ts")), None)
        if after:
            data.put_back(app_id, data.at(app_id, after["ts"]), who="restore")
    return {**get(app_id, code=False), "restored_from": row["version"]}


def keep(app_id: str, on: bool = True) -> Dict[str, Any]:
    """Keep a draft among the person's things, or take an app out of them (it stays as a draft, with its data)."""
    set_app(app_id, state="saved" if on else "draft", kept=datetime.now(timezone.utc).isoformat(timespec="seconds") if on else None)
    touched(app_id, "kept" if on else "removed")
    return get(app_id, code=False)


def summary(app_id: str, text: Any) -> None:
    text = re.sub(r"\s+", " ", str(text or "")).strip()[:160]
    m = meta(app_id)
    if (m["app"].get("summary") or "") != text:
        set_app(app_id, summary=text, changed=datetime.now().astimezone().isoformat(timespec="seconds"))


def boot(app_id: str, *, mode: str = "server", theme: str = "dark", with_data: bool = True) -> Dict[str, Any]:
    """What the page of the app is served with (`window.__MINIAPP__`)."""
    m = meta(app_id)
    return {"id": app_id, "name": m["name"], "lang": m["app"].get("lang") or "es", "version": m.get("version"), "mode": mode, "api": f"/api/miniapps/{app_id}",
            "theme": theme, "summary": m["app"].get("summary") or "", "data": data.read(app_id) if with_data else {"lists": {}, "values": {}, "seq": 0}}


def served(app_id: str, *, theme: str = "dark", version: Optional[int] = None, mode: str = "server") -> str:
    m = meta(app_id)
    build = m["app"].get("build")
    if version:
        build = next((r["build"] for r in versions(app_id) if r["version"] == int(version)), None) or build
    return shell.serve(page(app_id, version), boot(app_id, mode=mode, theme=theme), build if kits.exists(build) else kits.current())


FILES = re.compile(r'"([0-9a-f]{16,64}\.(?:jpg|png|webp|gif))"')


def files_dir(app_id: str):
    return _folder(app_id) / "files"


def add_file(app_id: str, data_url: str) -> str:
    """Keep a picture of the app by its content; the name goes in the data."""
    import base64
    import hashlib
    m = re.match(r"^data:image/(jpeg|png|webp|gif);base64,(.+)$", str(data_url or ""), re.S)
    if not m:
        raise _err("`data` must be an image as a data: address")
    body = base64.b64decode(m.group(2))
    if len(body) > 12_000_000:
        raise _err("the picture is larger than 12 MB", "miniapp.too_large")
    name = hashlib.sha256(body).hexdigest()[:24] + "." + {"jpeg": "jpg"}.get(m.group(1), m.group(1))
    target = files_dir(app_id) / name
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    return name


def single_file(app_id: str, *, with_data: bool = True) -> str:
    """The app as one HTML file that opens anywhere without Faustus, with its data and pictures inside."""
    import base64
    m = meta(app_id)
    b = boot(app_id, with_data=with_data)
    b["saved"] = int(time.time() * 1000)
    b["files"] = {}
    for name in set(FILES.findall(json.dumps(b["data"]))):
        f = files_dir(app_id) / name
        if f.is_file():
            kind = {"jpg": "jpeg"}.get(f.suffix[1:], f.suffix[1:])
            b["files"][name] = f"data:image/{kind};base64," + base64.b64encode(f.read_bytes()).decode("ascii")
    b["app"] = {k: m.get(k) for k in ("name", "icon", "description")} | {"size": m["app"].get("size"), "uses": m["app"].get("uses")}
    return shell.single_file(page(app_id), b, m["app"].get("build"))


def bring(page_html: str, *, by: str = "person") -> Dict[str, Any]:
    """An app from a file saved with `single_file`: code, data and pictures. It comes in as a new app, already kept."""
    if not shell.is_app(page_html):
        raise _err("this file is not a mini app saved from here", "miniapp.not_an_app")
    p = shell.parts(page_html)
    m = re.search(r'<script id="miniapp-data">window\.__MINIAPP__=(.*?);</script>', page_html, re.S)
    b = json.loads(m.group(1)) if m else {}
    about = b.get("app") or {}
    made = create(p["title"] or b.get("name") or "App", p["code"], p["css"], icon=about.get("icon") or "", description=about.get("description") or "", lang=p["lang"], by=by,
                  state="saved", size=about.get("size"), uses=about.get("uses"))
    names = {}
    for name, url in (b.get("files") or {}).items():
        names[name] = add_file(made["id"], url)
    kept = json.loads(FILES.sub(lambda x: json.dumps(names.get(x.group(1), x.group(1))), json.dumps(b.get("data") or {})))
    data.put_back(made["id"], kept, who="import")
    return get(made["id"], code=False)


def duplicate(app_id: str, *, name: Optional[str] = None, with_data: bool = False) -> Dict[str, Any]:
    m, p = meta(app_id), shell.parts(page(app_id))
    made = create(name or m["name"], p["code"], p["css"], icon=m.get("icon") or "", description=m.get("description") or "", lang=m["app"].get("lang") or "es", by="person",
                  state="saved", size=m["app"].get("size"), uses=m["app"].get("uses"), request=m["app"].get("request") or "")
    if with_data:
        import shutil
        if files_dir(app_id).is_dir():
            shutil.copytree(files_dir(app_id), files_dir(made["id"]), dirs_exist_ok=True)
        data.put_back(made["id"], data.read(app_id), who="copy")
    return made


def remove(app_id: str) -> None:
    """Out of sight, not destroyed: the folder waits in _trash until `bring_back` or until it is a month old."""
    import shutil
    folder, bin_ = _folder(app_id), panels.root() / "_trash"
    bin_.mkdir(parents=True, exist_ok=True)
    try:
        from src import panel_actions
        panel_actions.sync_schedule(app_id, remove_all=True)
    except Exception:  # noqa: BLE001 - without a scheduler there is nothing to stop
        pass
    with panels._lock:  # noqa: SLF001
        shutil.rmtree(bin_ / app_id, ignore_errors=True)
        shutil.move(str(folder), str(bin_ / app_id))
    (bin_ / app_id / "removed").write_text(str(time.time()), encoding="utf-8")
    touched(app_id, "removed")
    for old in bin_.iterdir():
        try:
            if time.time() - float((old / "removed").read_text(encoding="utf-8")) > 30 * 86400:
                shutil.rmtree(old, ignore_errors=True)
        except (OSError, ValueError):
            continue


def removed() -> List[Dict[str, Any]]:
    """The ones that can still be brought back, the last removed first."""
    out = []
    for d in (panels.root() / "_trash").glob("*/panel.json"):
        try:
            m = json.loads(d.read_text(encoding="utf-8"))
            if isinstance(m.get("app"), dict) and m["app"].get("state") != "draft":
                out.append({"id": m["id"], "name": m.get("name"), "icon": m.get("icon"), "at": float((d.parent / "removed").read_text(encoding="utf-8"))})
        except (OSError, ValueError, KeyError):
            continue
    return sorted(out, key=lambda r: -r["at"])


def bring_back(app_id: str) -> Dict[str, Any]:
    import shutil
    if not panels.ID_RE.match(app_id) or not (panels.root() / "_trash" / app_id / "panel.json").is_file():
        raise _err("no está en la papelera", "miniapp.not_found")
    if (panels.root() / app_id).exists():
        raise _err("ya hay otra app con ese nombre", "miniapp.exists")
    with panels._lock:  # noqa: SLF001
        shutil.move(str(panels.root() / "_trash" / app_id), str(panels.root() / app_id))
    (panels.root() / app_id / "removed").unlink(missing_ok=True)
    touched(app_id, "kept")
    return get(app_id, code=False)


# -- the ones that come made ---------------------------------------------------------------------------------------------
MADE = Path(__file__).resolve().parent / "examples"


def examples(lang: str = "es") -> List[Dict[str, Any]]:
    """The gallery, in the language of the interface: ready to use without a model. Each went through this same maker, from the
    sentence it carries (examples/index.json). `<id>.en.js` is the same app in English, over the same names of its data."""
    try:
        rows = json.loads((MADE / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for r in rows:
        other = r.pop("en", None)
        if str(lang).startswith("en") and other and (MADE / f"{r['id']}.en.js").is_file():
            r = {**r, **other, "lang": "en"}
        if (MADE / f"{r['id']}.js").is_file():
            out.append(r)
    return out


def _made(example_id: str, lang: str) -> Tuple[Dict[str, Any], str, str]:
    """`(row, code, css)` of a ready-made app in a language."""
    row = next((r for r in examples(lang) if r["id"] == example_id), None)
    if row is None:
        raise _err(f"no hay un ejemplo {example_id!r}", "miniapp.not_found")
    css = MADE / f"{row['id']}.css"
    return row, (MADE / f"{row['id']}{'.en' if row['lang'] == 'en' else ''}.js").read_text(encoding="utf-8"), css.read_text(encoding="utf-8") if css.is_file() else ""


def from_example(example_id: str, *, state: str = "saved", lang: str = "es") -> Dict[str, Any]:
    row, code, css = _made(example_id, lang)
    out = create(row["name"], code, css, icon=row.get("icon") or "", description=row.get("about") or "", lang=row["lang"], request=row.get("request") or "", by="example", state=state,
                 size=row.get("size"), uses=row.get("uses"))
    set_app(out["id"], example=row["id"])
    return get(out["id"], code=False)


def follow(app_id: str, lang: str) -> bool:
    """Say a ready-made app in the language the interface has now. One the person has changed stays as it is."""
    m = meta(app_id)
    app, lang = m["app"], "en" if str(lang).startswith("en") else "es"
    if not app.get("example") or (app.get("lang") or "es") == lang:
        return False
    try:
        was, code, _css = _made(app["example"], app.get("lang") or "es")
        now, fresh, css = _made(app["example"], lang)
    except panels.PanelError:
        return False
    if now["lang"] != lang or shell.parts(page(app_id))["code"].strip() != code.strip():
        return False
    name = str(m["name"])
    if re.fullmatch(re.escape(was["name"]) + r"(?: \d+)?", name):
        name = now["name"] + name[len(was["name"]):]
    done = panels.update(app_id, html=shell.compose(name, fresh, css, lang), name=name, description=now["about"] if m.get("description") == was["about"] else None)
    if done.get("html_changed"):
        _note(app_id, done["version"], {"note": now["request"], "by": "example", "build": kits.pin()})
    set_app(app_id, lang=lang, request=now["request"], build=kits.pin(), health=None)
    return True
