"""What is broken or hard to use in an app, found by walking it. No model takes part.

The walk opens every section a visitor can reach from the first screen, measures it at 1280 and 390 px, and
presses its buttons one by one from a clean state. It only runs against throwaway instances: pressing
everything is the point.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

SCRIPT = (Path(__file__).with_name("page.js")).read_text(encoding="utf-8")
WIDE = {"width": 1280, "height": 800}
NARROW = {"width": 390, "height": 844}
GRAVE, MEDIUM, MINOR = 1, 2, 3

#: Things a click can do that leave no trace on the page.
_QUIET = """() => { if (window.__quiet) return; window.__quiet = 0; const hit = () => { window.__quiet += 1; };
  try { const c = navigator.clipboard; if (c) for (const k of ['writeText', 'write', 'readText']) { c[k] = async () => { hit(); return ''; }; } } catch {}
  window.print = hit; window.open = () => { hit(); return null; };
  Element.prototype.requestFullscreen = async function () { hit(); };
  document.execCommand = () => { hit(); return true; };
  for (const k of ['showDirectoryPicker', 'showOpenFilePicker', 'showSaveFilePicker']) window[k] = async () => { hit(); throw new DOMException('', 'AbortError'); };
  const play = HTMLMediaElement.prototype.play; HTMLMediaElement.prototype.play = function () { hit(); return play.call(this); };
}"""

TITLES = {
    "script_error": ("La página lanza un error", "The page throws an error"),
    "bad_answer": ("El servidor contesta con un error", "The server answers with an error"),
    "leak": ("Se ve un valor interno en pantalla", "An internal value shows on screen"),
    "dead": ("Pulsarlo no hace nada", "Pressing it does nothing"),
    "mute": ("Con el campo vacío no hace nada ni dice qué falta", "With the field empty it does nothing and does not say what is missing"),
    "covered": ("Otra cosa lo tapa y no se puede pulsar", "Something covers it and it cannot be pressed"),
    "overflow": ("Se sale de la pantalla a 390 px", "It runs off a 390 px screen"),
    "cut": ("El texto sale cortado", "The text is cut off"),
    "unnamed": ("No tiene nombre para quien no lo ve", "It has no accessible name"),
    "slow": ("Más de un segundo sin ninguna señal", "More than a second with no sign of life"),
    "focus_lost": ("Al cerrar se pierde el foco", "Closing it loses the focus"),
    "escape": ("Escape no cierra el diálogo", "Escape does not close the dialog"),
    "focus_out": ("El diálogo se abre sin llevar el foco dentro", "The dialog opens without moving the focus into it"),
    "contrast": ("Se lee mal: poco contraste", "Hard to read: not enough contrast"),
    "small": ("Cuesta acertar con el dedo", "Hard to hit with a finger"),
    "empty": ("La primera pantalla sale vacía", "The first screen is empty"),
    "down": ("Una pulsación tumbó la app", "One press brought the app down"),
}


#: The same sentence in Spanish and in English; one string when it is not ours to translate.
Text = Union[str, Tuple[str, str]]


def _both(text: Text) -> Tuple[str, str]:
    return text if isinstance(text, tuple) else (text, text)


@dataclass
class Finding:
    kind: str
    severity: int
    section: str
    width: int
    what: Text
    how: Text
    data: Dict[str, Any] = field(default_factory=dict)
    times: int = 1

    def to_dict(self) -> Dict[str, Any]:
        es, en = TITLES.get(self.kind, (self.kind, self.kind))
        (what, what_en), (how, how_en) = _both(self.what), _both(self.how)
        return {"kind": self.kind, "title": es, "title_en": en, "severity": self.severity, "section": self.section, "width": self.width,
                "what": what, "what_en": what_en, "how": how, "how_en": how_en, "times": self.times, "data": self.data}


def launch(playwright: Any, **options: Any) -> Any:
    return playwright.chromium.launch(headless=True, args=["--disable-dev-shm-usage", "--mute-audio"], **options)


_NEAR = re.compile(r"^(?:https?|wss?)://(?:localhost|127\.|10\.|192\.168\.|169\.254\.|172\.(?:1[6-9]|2\d|3[01])\.|\[)[^/]*", re.I)


def new_page(browser: Any, own: str, *, viewport: Dict[str, int] = WIDE, lang: str = "es", quiet: bool = True) -> Any:
    """A page that only reaches ``own`` (the instance's address) on this machine and the local network."""
    context = browser.new_context(viewport=viewport, locale="es-ES" if lang == "es" else "en-US",
                                  timezone_id="Europe/Madrid", service_workers="block", reduced_motion="reduce")
    port = urlsplit(own).port

    def outside(url: str) -> bool:
        return bool(_NEAR.match(url)) and urlsplit(url).port != port

    context.route(outside, lambda route: route.abort("connectionrefused"))
    context.route_web_socket(outside, lambda socket: socket.close())
    if quiet:
        context.add_init_script(f"({_QUIET})()")
    context.add_init_script(SCRIPT)
    page = context.new_page()
    page.set_default_timeout(8000)
    return page


def quiet_down(page: Any, limit_ms: int = 4000, still_ms: int = 250) -> int:
    """Wait until the page stops changing (or ``limit_ms``). Returns how long it took."""
    return page.evaluate(
        """([limit, still]) => new Promise((done) => { const t0 = performance.now(); let last = t0;
          const eye = new MutationObserver(() => { last = performance.now(); });
          eye.observe(document, { subtree: true, childList: true, characterData: true });
          const tick = () => { const now = performance.now();
            if (now - last >= still || now - t0 >= limit) { eye.disconnect(); done(Math.round(last - t0)); } else setTimeout(tick, 50); };
          tick(); })""", [limit_ms, still_ms])


_FIND = r"""(ref) => { const t = window.__tu; const hits = t.all(t.INTERACTIVE).filter((e) => t.visible(e) && t.nameOf(e).slice(0, 90) === ref.name && t.roleOf(e) === ref.role);
  return hits.find((e) => t.pathOf(e) === ref.path) || hits[0] || null; }"""

_SECTIONS = r"""() => { const t = window.__tu; const out = []; const seen = new Set();
  for (const el of t.all('a[href],button,[role=tab],[role=link],[role=button],[role=menuitem]')) {
    if (!t.visible(el) || el.disabled) continue;
    const zone = el.closest('nav,[role=navigation],[role=tablist],[role=menubar],aside'); const tab = el.matches('[role=tab]');
    if (!zone && !tab) continue;
    if (el.matches('a[href]')) { const u = new URL(el.href, location.href); if (u.origin !== location.origin || el.hasAttribute('download') || el.target === '_blank') continue; }
    if (el.getAttribute('aria-haspopup') || el.getAttribute('aria-expanded')) continue;
    const row = { name: t.nameOf(el).slice(0, 90), role: t.roleOf(el), path: t.pathOf(el), tab, on: ['true', 'page'].includes(el.getAttribute('aria-current') || el.getAttribute('aria-selected') || '') };
    if (el.closest('.hoard-copilot-layer') || !/\p{L}{3}/u.test(row.name)) continue;
    const key = row.role + row.name; if (!row.name || seen.has(key)) continue; seen.add(key); out.push(row); }
  return out; }"""

_BUTTONS = r"""() => { const t = window.__tu; const out = []; const seen = new Set();
  for (const el of t.all('button,[role=button],summary,[role=switch],a[href="#"],a[role=button]')) {
    if (!t.visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    if (el.closest('nav,[role=navigation],[role=tablist],[role=menubar],.hoard-copilot-layer') || el.matches('[role=tab]') || el.getRootNode() instanceof ShadowRoot && el.getRootNode().host.closest('.hoard-copilot-layer')) continue;
    const mark = (k) => ['true', 'page'].includes(el.getAttribute(k) || '');
    if (mark('aria-pressed') && el.parentElement.querySelectorAll('[aria-pressed]').length > 1 || mark('aria-current') || mark('aria-selected') || el.matches('.active,.is-active,.selected,.on')) continue;
    let near = el; for (let i = 0; i < 4 && near.parentElement; i += 1) { near = near.parentElement; if (near.matches('form,section,main,[role=dialog]')) break; }
    const empty = [...near.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]),textarea,select')].some((f) => t.visible(f) && !f.value);
    const row = { name: t.nameOf(el).slice(0, 90), role: t.roleOf(el), path: t.pathOf(el), icon: t.iconOf(el), empty };
    const key = row.path + (row.name.length > 28 ? '' : row.name); if (seen.has(key)) continue; seen.add(key); out.push(row); }
  return out; }"""

#: Names that stop the process on purpose, leave the app or change the language the walk reads.
_LEAVE = re.compile(r"\b(apagar|cerrar (la )?app|salir de la app|shut ?down|quit|detener (la )?app|reiniciar)\b"
                    r"|^(english|español|castellano|en|es|en ?/ ?es|es ?/ ?en|idioma.*|language.*|api|swagger|openapi)$", re.I)


class Walk:
    def __init__(self, page: Any, url: str, *, seconds: float = 240.0, presses: int = 90,
                 alive: Optional[Callable[[], bool]] = None, revive: Optional[Callable[[], None]] = None,
                 on_step: Optional[Callable[[str], None]] = None):
        self.page, self.url = page, url.rstrip("/")
        self.deadline = time.monotonic() + seconds
        self.presses_left = presses
        self.alive, self.revive = alive or (lambda: True), revive
        self.on_step = on_step or (lambda text: None)
        self.found: Dict[str, Finding] = {}
        self.section = "Inicio"
        self.width = WIDE["width"]
        self.trail: Tuple[str, str] = ("abre la app", "open the app")
        self.sections: List[str] = []
        self.pressed = 0
        self.requests = self.downloads = 0
        self.open_requests: Dict[Any, float] = {}
        page.on("pageerror", lambda err: self._add("script_error", GRAVE, str(err)[:300], {"error": str(err)[:600]}))
        page.on("console", self._console)
        page.on("response", self._response)
        page.on("request", self._request)
        page.on("requestfinished", lambda req: self.open_requests.pop(req, None))
        page.on("requestfailed", lambda req: self.open_requests.pop(req, None))
        page.on("dialog", lambda dialog: (self._bump(), dialog.dismiss()))
        page.on("filechooser", lambda _chooser: self._bump())
        page.on("download", lambda _download: self._bump())
        page.on("popup", lambda popup: (self._bump(), popup.close()))

    # -- listening ---------------------------------------------------------------------------------------------
    def _bump(self) -> None:
        self.downloads += 1

    def _request(self, req: Any) -> None:
        if req.resource_type in ("xhr", "fetch", "document", "eventsource"):
            self.requests += 1
            if req.resource_type != "eventsource":
                self.open_requests[req] = time.monotonic()

    def _console(self, message: Any) -> None:
        if message.type != "error":
            return
        text = message.text
        if "Failed to load resource" in text or "ERR_" in text and "http" not in text:
            return
        self._add("script_error", MEDIUM, text[:300], {"console": text[:600]})

    def _response(self, response: Any) -> None:
        if response.status < 400 or not response.url.startswith(self.url):
            return
        path = re.sub(r"/[0-9A-Za-z_-]{16,}|/\d+", "/…", urlsplit(response.url).path)
        try:
            body = response.text()[:200] if response.request.resource_type in ("xhr", "fetch") else ""
        except Exception:  # noqa: BLE001 - the page may already have moved on
            body = ""
        grave = response.status >= 500 and not re.search(
            r"hub|model|modelo|faustus|unavailable|sin conexi|not configured|sin configurar|API.?KEY|outside the fence|motor|engine", body, re.I)
        if path.startswith("/api/copilot/") or re.search(r"No module named|over SSH|outside the fence", body):
            return                                            # what a test instance lacks, not what the app does wrong
        self._add("bad_answer", GRAVE if grave else MINOR if response.status in (401, 502, 503) else MEDIUM,
                  f"{response.request.method} {path} → {response.status}", {"body": body}, key=f"{path}{response.status}")

    def _add(self, kind: str, severity: int, what: Text, data: Optional[Dict[str, Any]] = None, key: str = "") -> None:
        ident = f"{kind}|{key or _both(what)[0]}"
        if ident in self.found:
            row = self.found[ident]
            row.times += 1
            row.severity = min(row.severity, severity)
            return
        self.found[ident] = Finding(kind, severity, self.section, self.width, what, self.trail, data or {})

    # -- moving --------------------------------------------------------------------------------------------------
    def _spent(self) -> bool:
        return time.monotonic() > self.deadline

    def open(self, url: str = "") -> int:
        self.page.goto(url or self.url + "/", wait_until="load", timeout=20000)
        return quiet_down(self.page)

    def _press(self, ref: Dict[str, Any], timeout: int = 2500) -> bool:
        element = self.page.evaluate_handle(_FIND, ref).as_element()
        if element is None:
            return False
        element.click(timeout=timeout)
        return True

    def _enter(self, route: List[Dict[str, Any]]) -> bool:
        """Go back to a section from scratch: the address when it has one, the same presses when it does not."""
        try:
            self.page.evaluate("() => { localStorage.clear(); sessionStorage.clear(); }")
        except Exception:  # noqa: BLE001 - nothing opened yet
            pass
        self.open()
        for step in route:
            if step.get("url"):
                self.open(step["url"])
                continue
            if not self._press(step):
                return False
            quiet_down(self.page, 2500, 200)
        return True

    # -- measuring -----------------------------------------------------------------------------------------------
    def _measure(self) -> None:
        for size in (WIDE, NARROW):
            self.width = size["width"]
            self.page.set_viewport_size(size)
            self.page.wait_for_timeout(250)
            for row in self.page.evaluate("(narrow) => window.__tu.audit(narrow)", size is NARROW):
                self._measured(row)
        self.width = WIDE["width"]
        self.page.set_viewport_size(WIDE)

    def _measured(self, row: Dict[str, Any]) -> None:
        kind, path = row["kind"], row["path"]
        label = row.get("name") or row.get("text") or path
        if kind == "unnamed":
            field_hint = row.get("placeholder")
            self._add(kind, MINOR if field_hint else MEDIUM,
                      tuple(re.sub(" +", " ", f"{row['role']} {('«' + field_hint + '»') if field_hint else (word + row['icon']) if row.get('icon') else ''} ({path})")
                            for word in ("con el icono ", "with the icon ")),
                      row, key=path)
        elif kind == "contrast":
            grave = row["ratio"] < 3
            self._add(kind, MEDIUM if grave else MINOR,
                      (f"«{row['text']}» {row['ink']} sobre {row['ground']}: {row['ratio']}:1 (hace falta {row['need']}:1)"
                       + (f", y {row['count'] - 1} textos más con esos colores" if row["count"] > 1 else ""),
                       f"«{row['text']}» {row['ink']} on {row['ground']}: {row['ratio']}:1 (it takes {row['need']}:1)"
                       + (f", and {row['count'] - 1} more texts in those colours" if row["count"] > 1 else "")),
                      row, key=row["ink"] + row["ground"])
        elif kind == "cut":
            self._add(kind, MINOR if row["dots"] else MEDIUM,
                      (f"«{row['text']}» se ve al {row['shown']} %" + (" y no hay forma de leerlo entero" if row["dots"] else ", sin puntos suspensivos"),
                       f"«{row['text']}» shows {row['shown']}% of itself" + (" and there is no way to read the rest" if row["dots"] else ", without an ellipsis")),
                      row, key=path)
        elif kind == "overflow":
            if self.width != NARROW["width"]:
                self._add(kind, MEDIUM, (f"A 1280 px, {path} se sale {row['by']} px", f"At 1280 px, {path} runs {row['by']} px over"), row, key="wide" + path)
                return
            thing = (row.get("text") or row.get("name") or "")[:60]
            thing = f"«{thing}» ({path})" if thing else f"({path})"
            self._add(kind, GRAVE if row.get("page") else MEDIUM,
                      (f"{thing} se sale {row['by']} px" + (" y la página entera se mueve de lado" if row.get("page") else ""),
                       f"{thing} runs {row['by']} px over" + (" and the whole page slides sideways" if row.get("page") else "")), row, key=path)
        elif kind == "leak":
            self._add(kind, MEDIUM if row.get("key") else GRAVE, f"«{row['text']}» ({path})", row, key=path)
        elif kind == "covered":
            self._add(kind, GRAVE, (f"«{label}» queda debajo de {row['by']}", f"«{label}» is under {row['by']}"), row, key=path)
        elif kind == "small":
            self._add(kind, MINOR, (f"«{label}» mide {row['box'][2]}×{row['box'][3]} px", f"«{label}» is {row['box'][2]}×{row['box'][3]} px"), row, key=path)

    # -- pressing ------------------------------------------------------------------------------------------------
    def _try(self, ref: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        page = self.page
        page.evaluate("() => window.__tu.listen(true)")
        page.wait_for_timeout(350)
        page.evaluate("() => window.__tu.listen(false)")
        requests, other, quiet = self.requests, self.downloads, page.evaluate("() => window.__quiet || 0")
        before = page.url
        drawn = page.screenshot(type="jpeg", quality=40) if page.evaluate("() => window.__tu.drawn()") else b""
        begun = time.monotonic()
        if not self._press(ref):
            return None
        page.wait_for_timeout(500)
        heard = self._heard()
        if not self._happened(heard, requests, other, quiet, before):
            page.wait_for_timeout(1100)
            heard = self._heard()
        heard["happened"] = self._happened(heard, requests, other, quiet, before)
        if not heard["happened"] and drawn:                   # a drawing redraws without touching the page
            page.mouse.move(2, 2)
            page.wait_for_timeout(200)
            heard["happened"] = page.screenshot(type="jpeg", quality=40) != drawn
        heard["requests"] = self.requests - requests
        # A second without a single change while an answer is on its way.
        if heard["happened"] and self.requests > requests and page.url == before:
            while heard.get("first") is None and self.open_requests and time.monotonic() - begun < 6:
                page.wait_for_timeout(200)
                heard = {**heard, **self._heard()}
            heard["blind_ms"] = heard["first"] if heard.get("first") is not None else int((time.monotonic() - begun) * 1000)
        return heard

    def _was_chosen(self, ref: Dict[str, Any]) -> bool:
        """One of a group, already chosen: press a neighbour first and it does something."""
        neighbour = self.page.evaluate_handle(
            "([find, ref]) => { const t = window.__tu; const el = eval(find)(ref); if (!el) return null;"
            " return [...el.parentElement.children].find((o) => o !== el && o.tagName === el.tagName && t.visible(o) && !o.disabled) || null; }",
            [_FIND, ref]).as_element()
        if neighbour is None:
            return False
        try:
            neighbour.click(timeout=2000)
            self.page.wait_for_timeout(400)
            if self.page.evaluate("() => !!document.querySelector('dialog[open],[aria-modal=true]')"):
                return False                                  # the neighbour does something else: they are not a group
            third = self._try(ref)
        except Exception:  # noqa: BLE001 - it could not be pressed again: nothing says it was chosen
            return False
        return bool(third and third["happened"])

    def _heard(self) -> Dict[str, Any]:
        try:
            return self.page.evaluate("() => ({ ...window.__tu.heard(), quiet: window.__quiet || 0 })")
        except Exception:  # noqa: BLE001 - the page navigated: that is an effect
            self.page.wait_for_load_state("load", timeout=8000)
            return {"changes": 1, "first": 0, "url": True, "quiet": 0}

    def _happened(self, heard: Dict[str, Any], requests: int, other: int, quiet: int, before: str) -> bool:
        return bool(heard.get("changes") or heard.get("url") or heard.get("scroll") or heard.get("values") or heard.get("invalid")
                    or self.requests > requests or self.downloads > other or heard.get("quiet", 0) > quiet or self.page.url != before)

    def _dialog(self, ref: Dict[str, Any]) -> None:
        page = self.page
        state = """() => { const t = window.__tu; const d = [...document.querySelectorAll('dialog[open],[aria-modal=true],[role=dialog]')].filter(t.visible).pop();
          return d ? { name: t.seenText(d).slice(0, 60), inside: d.contains(document.activeElement) } : null; }"""
        first = page.evaluate(state)
        if not first:
            return
        label = ref["name"] or ref["path"]
        if not first["inside"]:
            self._add("focus_out", MEDIUM, (f"El diálogo que abre «{label}»", f"The dialog «{label}» opens"), key=label)
        page.keyboard.press("Escape")
        page.wait_for_timeout(350)
        if page.evaluate(state):
            self._add("escape", MEDIUM, (f"El diálogo que abre «{label}» sigue abierto", f"The dialog «{label}» opens is still there"), key=label)
            return
        if page.evaluate("() => !document.activeElement || document.activeElement === document.body"):
            self._add("focus_lost", MEDIUM, (f"Tras cerrar con Escape el diálogo de «{label}», el foco cae al principio de la página",
                                                   f"After Escape closes the dialog of «{label}», the focus falls to the top of the page"), key=label)

    def _buttons(self, route: List[Dict[str, Any]]) -> None:
        dirty = False
        for ref in self.page.evaluate(_BUTTONS):
            if self._spent() or self.presses_left <= 0:
                return
            label = ref["name"] or ref["path"]
            if _LEAVE.search(label) or f"{self.section}|{label}" in self.sections:
                continue
            self.presses_left -= 1
            self.pressed += 1
            base = self.trail
            self.trail = (f"{base[0]} y pulsa «{label}»", f"{base[1]} and press «{label}»")
            try:
                if dirty and not self._enter(route):
                    return
                heard = self._try(ref)
                if heard is None:
                    dirty = True
                    continue
                if not heard["happened"]:
                    self._enter(route)
                    again = self._try(ref)
                    if again is not None and not again["happened"] and not self._was_chosen(ref):
                        if ref["empty"]:
                            self._add("mute", MEDIUM, f"«{label}» ({ref['path']})", ref, key=ref["path"] + label)
                        else:
                            self._add("dead", GRAVE, f"«{label}» ({ref['path']})", ref, key=ref["path"] + label)
                elif heard.get("blind_ms", 0) > 1000:
                    self._add("slow", MEDIUM, (f"«{label}»: {heard['blind_ms'] / 1000:.1f} s sin que cambie nada",
                                                      f"«{label}»: {heard['blind_ms'] / 1000:.1f} s with nothing changing"), ref, key=ref["path"])
                self._dialog(ref)
                dirty = True
            except Exception as exc:  # noqa: BLE001 - one button must not end the walk
                dirty = True
                text = str(exc)
                if "intercepts pointer events" in text and not re.search(r"dialog|modal", text.split("intercepts")[0][-300:]):
                    by = self.page.evaluate("([find, ref]) => { const el = eval(find)(ref); return el && window.__tu.under(el); }", [_FIND, ref])
                    if by and not by["sheet"]:                # a sheet over everything is a window, not an accident
                        self._add("covered", GRAVE, (f"«{label}» queda debajo de {by['path']}", f"«{label}» is under {by['path']}"), ref, key=ref["path"])
                if not self.alive():
                    self._add("down", GRAVE, f"«{label}» ({ref['path']})", ref)
                    if not self.revive:
                        return
                    self.revive()
            finally:
                self.trail = base

    # -- the whole walk ------------------------------------------------------------------------------------------
    def _section(self, route: List[Dict[str, Any]], name: str, press: bool) -> None:
        self.section = name
        self.sections.append(name)
        self.on_step(name)
        self._measure()
        if press:
            self._buttons(route)

    def run(self, *, press: bool = True) -> List[Dict[str, Any]]:
        took = self.open()
        if len(self.page.evaluate("() => window.__tu.text()")) < 10:
            self._add("empty", GRAVE, ("No hay ni una palabra en la primera pantalla", "There is not a word on the first screen"))
        if took > 3000:
            self._add("slow", MEDIUM, (f"La primera pantalla tarda {took / 1000:.1f} s en asentarse", f"The first screen takes {took / 1000:.1f} s to settle"))
        home = self.page.evaluate(_SECTIONS)
        self._section([], "Inicio", press)
        queue = [([], ref, 0) for ref in home if not ref["on"]]
        seen = {ref["role"] + ref["name"] for ref in home}
        while queue and not self._spent() and len(self.sections) < 30:
            route, ref, depth = queue.pop(0)
            label = " › ".join([step["name"] for step in route] + [ref["name"]])
            self.section, self.trail = label, ("abre " + label, "open " + label)
            if _LEAVE.search(ref["name"]):
                continue
            try:
                if not self._enter(route) or not self._press(ref):
                    continue
                quiet_down(self.page, 3000, 250)
                here = self.page.url
                step = {**ref, "url": here} if here.rstrip("/") not in (self.url, self.url + "/#") and here.startswith(self.url) and not route else ref
                self._section([*route, step], label, press)
                if depth < 1:
                    self._enter([*route, step])
                    for child in self.page.evaluate(_SECTIONS):
                        key = child["role"] + child["name"]
                        if key not in seen and not child["on"]:
                            seen.add(key)
                            queue.append(([*route, step], child, depth + 1))
            except Exception as exc:  # noqa: BLE001
                logger.info("test_users: section %s: %s", label, exc)
                if not self.alive() and self.revive:
                    self._add("down", GRAVE, (f"Entrar en «{label}»", f"Entering «{label}»"))
                    self.revive()
        return self.report()

    def report(self) -> List[Dict[str, Any]]:
        order = list(TITLES)
        return [row.to_dict() for row in sorted(self.found.values(), key=lambda f: (f.severity, order.index(f.kind), -f.times))]


def audit(url: str, *, seconds: float = 240.0, presses: int = 90, press: bool = True, lang: str = "es",
          alive: Optional[Callable[[], bool]] = None, revive: Optional[Callable[[], None]] = None,
          on_step: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    from playwright.sync_api import sync_playwright

    begun = time.monotonic()
    with sync_playwright() as playwright:
        browser = launch(playwright)
        try:
            walk = Walk(new_page(browser, url, lang=lang), url, seconds=seconds, presses=presses, alive=alive, revive=revive,
                        on_step=on_step)
            error = ""
            try:
                walk.run(press=press)
            except Exception as exc:  # noqa: BLE001 - keep what was found before it broke
                error = f"{type(exc).__name__}: {str(exc)[:400]}"
            return {"findings": walk.report(), "sections": walk.sections, "presses": walk.pressed, "error": error,
                    "seconds": round(time.monotonic() - begun, 1)}
        finally:
            browser.close()


def to_markdown(name: str, report: Dict[str, Any], *, repeat: str = "", limit: int = 60) -> str:
    """The list for one app, worst first, each with the way to see it again."""
    marks = {GRAVE: "Graves", MEDIUM: "Medios", MINOR: "Leves"}
    lines = [f"## {name}", "", f"{len(report['sections'])} secciones, {report['presses']} pulsaciones, {report['seconds']:.0f} s."
             + (f" {repeat}" if repeat else "") + (f" Se cortó: {report['error']}" if report.get("error") else ""), ""]
    for level, title in marks.items():
        rows = [row for row in report["findings"] if row["severity"] == level]
        if not rows:
            continue
        lines += [f"**{title} ({len(rows)})**", ""]
        for row in rows[:limit]:
            where = f"{row['section']}, {row['width']} px" + (f", {row['times']} veces" if row["times"] > 1 else "")
            body = (row["data"].get("body") or "").replace("\n", " ") if isinstance(row["data"], dict) else ""
            lines.append(f"- {row['title']}: {row['what']}. {where}. Para verlo: {row['how']}." + (f" Contesta `{body[:140]}`" if body else ""))
        if len(rows) > limit:
            lines.append(f"- … y {len(rows) - limit} más.")
        lines.append("")
    if len(lines) == 4:
        lines += ["Sin fallos en lo recorrido.", ""]
    return "\n".join(lines)
