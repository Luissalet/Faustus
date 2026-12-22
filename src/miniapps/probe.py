"""src/miniapps/probe.py -- try a mini app before anyone sees it, and again every time something under it changes.

The app is opened headless on a copy of its data, in a page that talks to nobody: every request is answered here
(`_answer`), so a test cannot write in another app, notify or spend a model. It is opened

* wide and dark, with today's data, and everything that can be pressed is pressed once (kit/probe.js);
* narrow and light, as on a phone, to see that nothing falls off the side;
* empty, as on the first day;
* four hundred days from now, with the data of today and with what the test just made.

`report()` gives the problems in words that a person and a model both understand. Without a browser in this machine it
says so (`tested: False`) and the app is still delivered: its own page tells when something fails.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qsl, unquote, urlsplit

from . import kits, shell

logger = logging.getLogger(__name__)
HOST = "http://miniapp.test"
JS = Path(__file__).resolve().parent / "kit" / "probe.js"
LATER_DAYS = 400
_one = threading.Semaphore(2)


class _Hung(Exception):
    pass


Reader = Callable[[str, Dict[str, Any]], Any]


def tr(lang: str, es: str, en: str) -> str:
    return es if (lang or "es").startswith("es") else en


def _answer(route: Any, reader: Optional[Reader], calls: List[Dict[str, Any]]) -> None:
    """Every request of a page under test. Reading another app goes to `reader`; writing is only noted down."""
    req, u = route.request, urlsplit(route.request.url)
    if u.scheme in ("data", "blob"):
        return route.continue_()
    if not req.url.startswith(HOST):
        calls.append({"what": "outside", "url": req.url[:300]})
        return route.abort()
    p = unquote(u.path)
    m = re.match(r"^/api/miniapps/kit/(\w+)/(.+)$", p)
    if m:
        found = kits.body(m.group(1), m.group(2))
        return route.fulfill(status=200, body=found[0], content_type=found[1]) if found else route.fulfill(status=404, body="")
    m = re.match(r"^/api/miniapps/[^/]+/(\w+)", p)
    what = m.group(1) if m else ""
    args = dict(parse_qsl(u.query))
    if req.method == "POST":
        try:
            args = json.loads(req.post_data or "{}")
        except ValueError:
            args = {}
    if not what:
        calls.append({"what": "unknown", "url": p[:300]})
        return route.fulfill(status=404, body="{}", content_type="application/json")
    calls.append({"what": what, "args": args})
    body: Any = {"ok": True}
    if what in ("things", "thing", "preview", "call"):
        try:
            body = reader(what, args) if reader else {"ok": True, "things": []} if what == "things" else {"ok": False, "error": "not available in a test"}
        except Exception as exc:  # noqa: BLE001 - the app sees the failure as it would see a stopped app
            body = {"ok": False, "error": str(exc)[:300]}
    elif what == "ask":
        shape = args.get("json")
        body = {"ok": True, "json": shape if isinstance(shape, (dict, list)) else None, "text": "Texto de prueba."}
    elif what == "send":
        body = {"ok": True, "state": "done", "title": "Prueba", "simulated": True}
    route.fulfill(status=200, body=json.dumps(body, ensure_ascii=False, default=str), content_type="application/json; charset=utf-8")


def _open(browser: Any, page_html: str, boot: Dict[str, Any], build: str, *, width: int, height: int, theme: str, later: int = 0,
          reader: Optional[Reader] = None, calls: List[Dict[str, Any]], scale: float = 1) -> Any:
    ctx = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=scale, has_touch=width < 600, locale=boot.get("lang") or "es",
                              service_workers="block", accept_downloads=False)
    if later:
        ctx.clock.set_system_time(datetime.now() + timedelta(days=later))
    page = ctx.new_page()
    page.set_default_timeout(20_000)
    page.on("dialog", lambda d: (calls.append({"what": "dialog", "args": {"text": d.message[:200]}}), d.dismiss()))
    address = f"{HOST}/api/panels/{boot.get('id', 'app')}/page"
    ctx.route("**/*", lambda route: route.fulfill(status=200, body=shell.serve(page_html, {"api": f"/api/miniapps/{boot.get('id', 'app')}", **boot, "mode": "memory", "theme": theme}, build),
                                                  content_type="text/html; charset=utf-8")
              if route.request.url.split("?")[0] == address else _answer(route, reader, calls))
    page.goto(f"{address}?theme={theme}", wait_until="load")
    return ctx, page


def _use(page: Any, press: bool, seconds: float = 24.0) -> Dict[str, Any]:
    """Run probe.js; a page that never answers is hung, and that is a result too."""
    try:
        page.set_default_timeout(seconds * 1000)
        handle = page.wait_for_function("(a) => { if (!window.__probe) { window.__probe = 1; (" + JS.read_text(encoding="utf-8") +
                                        ")(a).then((r) => { window.__probe = {r}; }, (e) => { window.__probe = {r: {ready: false, problems: [{kind: 'error', message: String(e && e.message || e)}], pressed: [], dead: [], layout: [], words: [], controls: [], text: ''}}; }); } return window.__probe && window.__probe.r ? window.__probe : null; }",
                                        arg={"press": press}, timeout=seconds * 1000, polling=100)
        return handle.json_value()["r"]
    except Exception as exc:  # noqa: BLE001
        text = str(exc).splitlines()[0][:200]
        return {"ready": False, "problems": [{"kind": "hung" if "Timeout" in text else "error", "message": text}], "pressed": [], "dead": [], "layout": [], "words": [], "controls": [], "text": ""}


def run(page_html: str, boot: Dict[str, Any], *, build: Optional[str] = None, reader: Optional[Reader] = None, shots: Optional[Path] = None,
        quick: bool = False) -> Dict[str, Any]:
    """Open the page four ways and gather what each one said. Raises RuntimeError when there is no browser to do it with."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"no browser: {exc}") from exc
    build, calls, t0 = build or kits.current(), [], time.monotonic()
    data, empty = boot.get("data") or {}, {"lists": {}, "values": {}, "seq": 0}
    out: Dict[str, Any] = {"build": build, "views": {}}
    with _one, sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001 - the package without its browser
            raise RuntimeError(f"no browser: {str(exc).splitlines()[0][:200]}") from exc
        try:
            def look(name: str, *, press: bool = False, shot: bool = False, **kw: Any) -> Dict[str, Any]:
                with_data = kw.pop("data", data)
                ctx, page = _open(browser, page_html, {**boot, "data": with_data}, build, reader=reader, calls=calls, **kw)
                if shot and shots:
                    page.wait_for_timeout(450)
                    page.screenshot(path=str(shots / f"{'check' if name == 'wide' else 'check-' + name}.png"))
                got = out["views"][name] = _use(page, press)
                if any(p.get("kind") == "hung" for p in got["problems"]):
                    raise _Hung            # its page cannot even be closed: the whole browser goes
                if shot and shots and press:
                    page.evaluate("() => { document.querySelectorAll('[role=dialog]').forEach((d) => d.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))); scrollTo(0, 0); }")
                    page.wait_for_timeout(150)
                    page.screenshot(path=str(shots / "check-used.png"))
                ctx.close()
                return got
            wide = look("wide", press=True, shot=True, width=900, height=720, theme="dark")
            look("phone", shot=True, width=390, height=780, theme="light", scale=2)
            if not quick and wide.get("ready"):
                look("empty", width=900, height=720, theme="dark", data=empty)
                look("later", width=390, height=780, theme="dark", later=LATER_DAYS, data=wide.get("after") or data)
        except _Hung:
            pass
        finally:
            browser.close()
    out["calls"], out["ms"] = calls[:200], int((time.monotonic() - t0) * 1000)
    return out


def picture(page_html: str, boot: Dict[str, Any], path: Path, *, size: Any = (480, 720), build: Optional[str] = None, reader: Optional[Reader] = None) -> Dict[str, Any]:
    """The app as it is now, without touching anything; `{summary}`, its live line."""
    from playwright.sync_api import sync_playwright
    with _one, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            _ctx, page = _open(browser, page_html, boot, build if kits.exists(build) else kits.current(), reader=reader, calls=[], width=int(size[0]), height=int(size[1]), theme="dark", scale=1.5)
            page.wait_for_function("() => document.querySelector('#app > *')", timeout=10_000)
            page.wait_for_timeout(700)
            page.screenshot(path=str(path))
            return {"summary": page.evaluate("() => (window.__MINIAPP__ || {}).summary")}
        finally:
            browser.close()


def report(raw: Dict[str, Any], *, lang: str = "es", first_line: int = 0) -> Dict[str, Any]:
    """`{ok, tested, problems: [str], controls: [str], text, ms}`: what a person or a model has to know."""
    es, views, found = (lang or "es").startswith("es"), raw.get("views") or {}, []
    where = {"wide": "", "phone": tr(lang, "En el móvil: ", "On the phone: "), "empty": tr(lang, "Sin datos, como el primer día: ", "With no data, as on the first day: "),
             "later": tr(lang, "Dentro de un año, con los datos de hoy: ", "A year from now, with today's data: ")}

    said: List[str] = []

    def add(head: str, text: str) -> None:
        if text not in said:                # the same fault in four views is one fault
            said.append(text)
            found.append(head + text if head else text[:1].upper() + text[1:])

    for name, v in views.items():
        head = where.get(name, "")
        for p in v.get("problems") or []:
            if p.get("kind") == "hung":
                last = f": {v['pressed'][-1]['label']}" if v.get("pressed") else ""
                add(head, tr(lang, "se queda colgada", "it hangs") + last)
                continue
            text = str(p.get("message") or "")
            m = re.search(r"/page[^\s)]*?:(\d+):\d+", str(p.get("stack") or ""))
            line = int(m.group(1) if m else p.get("line") or 0) - first_line
            known = line <= 0 or re.search(r"(?:línea|line) \d+", text)
            after = (f"al pulsar «{p['after']}»: " if es else f"after pressing “{p['after']}”: ") if p.get("after") else ""
            add(head, after + text + ("" if known else tr(lang, f" (línea {line})", f" (line {line})")))
        if not v.get("ready") and not v.get("problems"):
            add(head, tr(lang, "no llega a pintarse", "it never paints"))
        for w in v.get("words") or []:
            add(head, tr(lang, f"en pantalla se lee «{w}»", f"the page reads “{w}”"))
        for x in v.get("layout") or []:
            add(head, {"overflow": tr(lang, f"se sale {x.get('px')} px por la derecha: {x.get('what')}", f"it sticks out {x.get('px')} px on the right: {x.get('what')}"),
                       "cut": tr(lang, f"el botón «{x.get('what')}» sale cortado", f"the button “{x.get('what')}” is cut"),
                       "blank": tr(lang, "la pantalla sale vacía", "the page is blank")}[x["kind"]])
        for d in v.get("dead") or []:
            add(head, tr(lang, f"el botón «{d}» no hace nada", f"the button “{d}” does nothing"))
    for c in raw.get("calls") or []:
        if c["what"] == "outside":
            add("", tr(lang, f"pide algo a internet ({c['url'][:120]}): una app guardada no puede depender de otra web", f"it asks the internet for something ({c['url'][:120]}): a saved app cannot depend on another site"))
        elif c["what"] == "unknown":
            add("", tr(lang, f"pide una dirección que no existe: {c['url']}", f"it asks for an address that does not exist: {c['url']}"))
        elif c["what"] == "dialog":
            add("", tr(lang, "usa confirm, alert o prompt: usa sure(), toast() o askFor()", "it uses confirm, alert or prompt: use sure(), toast() or askFor()"))
    wide = views.get("wide") or {}
    return {"ok": not found, "tested": True, "problems": found[:12], "controls": wide.get("controls") or [], "pressed": wide.get("pressed") or [], "text": wide.get("text") or "",
            "uses": sorted({(c.get("args") or {}).get("app") or "" for c in raw.get("calls") or [] if c["what"] in ("call", "things")} - {""}), "ms": raw.get("ms"), "build": raw.get("build")}
