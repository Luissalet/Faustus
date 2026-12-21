"""Somebody who opens the app for the first time, with one errand and no manual.

The visitor only gets what a person gets: the picture of the screen and the texts and controls that show on it.
Accessible names that nobody sees are left out on purpose, so an icon without a label is just an icon. Each
step keeps what they pressed, what they expected, what happened, and how sure they were.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol

from src.test_users import errands
from src.test_users.signals import new_page, quiet_down

logger = logging.getLogger(__name__)

DEVICES = {"desktop": {"width": 1280, "height": 800}, "phone": {"width": 390, "height": 844}}
MAX_STEPS = 24
MAX_SECONDS = 420.0
ACTIONS = ("click", "type", "select", "key", "scroll", "back", "wait", "done", "give_up")

TEXTS = {
    "es": {
        "role": ("Eres una persona que abre esta aplicación por primera vez en su vida. No eres informática, nadie te ha explicado nada y "
                 "no hay manual. Quieres hacer una sola cosa y seguir con tu día. Solo sabes lo que se ve en la pantalla."),
        "hurry": " Tienes prisa: no lees los textos largos y pulsas lo primero que se parece a lo que buscas.",
        "rules": (
            "Responde solo con un objeto JSON:\n"
            '{"happened": "yes|no|partly|first", "saw": "qué ves ahora, en una frase tuya", "unclear": ["palabras o botones de la pantalla que no entiendes"], '
            '"sure": 0-3, "action": "click|type|select|key|scroll|back|wait|done|give_up", "target": número, "text": "…", "expects": "qué crees que va a pasar", "answer": "…"}\n'
            "- happened: si lo que esperabas del paso anterior ha pasado. En el primer paso, \"first\".\n"
            "- sure: 3 lo tienes claro, 2 crees que sí, 1 pruebas a ver, 0 estás perdido.\n"
            "- type escribe text en el campo target (sustituye lo que haya; una fecha va como 2027-03-03, una hora como 10:00). select elige la opción text de la lista target. "
            "key pulsa text (Enter, Escape). scroll baja, o sube con text \"up\".\n"
            "- done solo cuando lo que ves te dice que ya está hecho. Si te pedían averiguar algo, ponlo en answer.\n"
            "- give_up cuando en la vida real cerrarías la aplicación.\n"
            "Sé sincero con lo que no entiendes: no hagas como que sabes. No inventes botones: target es uno de los números de la lista."),
        "errand": "Lo que quieres hacer", "before": "Lo que has hecho hasta ahora", "screen": "Lo que ves", "controls": "Lo que se puede tocar",
        "nothing": "nada todavía", "icon": "icono sin texto", "drawing": "un dibujo", "tip": "al pasar el ratón pone", "on": "marcado", "off": "apagado, no se puede pulsar",
        "value": "contiene", "empty": "vacío", "options": "opciones", "more": "Hay más contenido más abajo.", "dialog": "Se ha abierto una ventana encima", "today": "Hoy es",
        "roles": {"button": "botón", "link": "enlace", "tab": "pestaña", "textbox": "campo de texto", "combobox": "lista", "checkbox": "casilla", "radio": "opción",
                  "date": "campo de fecha", "time": "campo de hora", "number": "campo de número", "file": "elegir fichero", "switch": "interruptor", "slider": "deslizador", "other": "zona"},
        "effect": {True: "la pantalla cambió", False: "no pasó nada"},
    },
    "en": {
        "role": ("You are a person opening this application for the first time in your life. You do not work with computers, nobody has explained anything and "
                 "there is no manual. You want to do one thing and get on with your day. You only know what shows on the screen."),
        "hurry": " You are in a hurry: you skip long texts and press the first thing that looks like what you want.",
        "rules": (
            "Answer with one JSON object only:\n"
            '{"happened": "yes|no|partly|first", "saw": "what you see now, in one sentence of yours", "unclear": ["words or buttons on the screen you do not understand"], '
            '"sure": 0-3, "action": "click|type|select|key|scroll|back|wait|done|give_up", "target": number, "text": "…", "expects": "what you think will happen", "answer": "…"}\n'
            "- happened: whether what you expected from the previous step took place. On the first step, \"first\".\n"
            "- sure: 3 it is clear, 2 you think so, 1 you are trying things, 0 you are lost.\n"
            "- type writes text into field target (replacing what is there; a date goes as 2027-03-03, a time as 10:00). select picks the option text from list target. "
            "key presses text (Enter, Escape). scroll goes down, or up with text \"up\".\n"
            "- done only when what you see tells you it is finished. If you had to find something out, put it in answer.\n"
            "- give_up when in real life you would close the application.\n"
            "Be honest about what you do not understand. Do not make buttons up: target is one of the numbers in the list."),
        "errand": "What you want to do", "before": "What you have done so far", "screen": "What you see", "controls": "What can be touched",
        "nothing": "nothing yet", "icon": "icon without text", "drawing": "a drawing", "tip": "hovering it says", "on": "selected", "off": "greyed out",
        "value": "contains", "empty": "empty", "options": "options", "more": "There is more further down.", "dialog": "A window has opened on top", "today": "Today is",
        "roles": {"button": "button", "link": "link", "tab": "tab", "textbox": "text field", "combobox": "list", "checkbox": "tick box", "radio": "option",
                  "date": "date field", "time": "time field", "number": "number field", "file": "choose file", "switch": "switch", "slider": "slider", "other": "area"},
        "effect": {True: "the screen changed", False: "nothing happened"},
    },
}


class Chooser(Protocol):
    name: str

    def choose(self, view: Dict[str, Any], diary: Dict[str, Any], picture: Optional[bytes]) -> Dict[str, Any]: ...


def control_line(row: Dict[str, Any], lang: str) -> str:
    words = TEXTS[lang]
    label = f"«{row['text']}»" if row.get("text") else ""
    if not label:
        icon = row.get("icon")
        label = f"({words['icon']}: {words['drawing'] if icon == 'dibujo' else icon})" if icon else (f"«{row['placeholder']}»" if row.get("placeholder") else "( )")
    parts = [f"{row['n']}. {words['roles'].get(row['role'], row['role'])} {label}"]
    if row.get("tip") and not row.get("text"):
        parts.append(f"{words['tip']} «{row['tip']}»")
    if row.get("placeholder") and row.get("text"):
        parts.append(f"«{row['placeholder']}»")
    if "value" in row:
        parts.append(f"{words['value']} «{row['value']}»" if row["value"] else words["empty"])
    if row.get("options"):
        parts.append(f"{words['options']}: " + " / ".join(filter(None, row["options"])))
    if row.get("checked") or row.get("on"):
        parts.append(words["on"])
    if row.get("off"):
        parts.append(words["off"])
    return ", ".join(parts)


def screen_text(view: Dict[str, Any], lang: str) -> str:
    words = TEXTS[lang]
    lines = []
    if view.get("dialog"):
        lines.append(words["dialog"] + (f": «{view['dialog']}»" if isinstance(view["dialog"], str) else "."))
    lines += [("# " if row.get("big") else "") + row["text"] for row in view["lines"]]
    if view.get("more"):
        lines.append(words["more"])
    return "\n".join(lines) + f"\n\n{words['controls']}:\n" + "\n".join(control_line(row, lang) for row in view["controls"])


def messages(view: Dict[str, Any], diary: Dict[str, Any]) -> List[Dict[str, str]]:
    lang = diary["lang"]
    words = TEXTS[lang]
    past = []
    for step in diary["steps"][-10:]:
        what = " ".join(filter(None, [f"{step['n']}. {step['action']}", step.get("label") or (step.get("icon") and f"({step['icon']})"),
                                      f"«{step['text']}»" if step.get("text") else ""]))
        past.append(f"{what} → {words['effect'][bool(step.get('effect'))]}. {step.get('expects') or ''}".strip())
    system = words["role"] + (words["hurry"] if diary.get("persona") == "hurry" else "") + "\n\n" + words["rules"]
    user = (f"{words['errand']}: {diary['errand']['text']}\n{words['today']} {time.strftime('%Y-%m-%d')}.\n\n{words['before']}:\n" + ("\n".join(past) or words["nothing"])
            + f"\n\n{words['screen']} ({view['title']}):\n{screen_text(view, lang)}")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def parse(raw: str, view: Dict[str, Any]) -> Dict[str, Any]:
    """The decision inside a model's answer. Raises ValueError with what is wrong, to ask again."""
    found = re.search(r"\{.*\}", re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S), re.S)
    if not found:
        raise ValueError("no JSON object")
    data = json.loads(found[0])
    action = str(data.get("action") or "")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    numbers = {row["n"] for row in view["controls"]}
    target = data.get("target")
    if action in ("click", "type", "select"):
        try:
            target = int(target)
        except (TypeError, ValueError):
            target = None
        if target not in numbers:
            raise ValueError("target must be a number from the list")
    else:
        target = None
    sure = data.get("sure")
    return {"action": action, "target": target, "text": str(data.get("text") or "")[:600], "saw": str(data.get("saw") or "")[:240],
            "expects": str(data.get("expects") or "")[:200], "answer": str(data.get("answer") or "")[:400],
            "happened": str(data.get("happened") or ""), "sure": sure if isinstance(sure, int) and 0 <= sure <= 3 else 2,
            "unclear": [str(item)[:80] for item in (data.get("unclear") or []) if str(item).strip()][:5] if isinstance(data.get("unclear"), list) else []}


class ModelChooser:
    """The house model decides. ``ask(messages, picture)`` returns its text."""

    def __init__(self, ask: Callable[[List[Dict[str, str]], Optional[bytes]], str], name: str = ""):
        self.ask, self.name = ask, name or "model"

    def choose(self, view: Dict[str, Any], diary: Dict[str, Any], picture: Optional[bytes]) -> Dict[str, Any]:
        talk = messages(view, diary)
        wrong = ""
        for _ in range(3):
            raw = self.ask(talk, picture)
            try:
                return parse(raw, view)
            except ValueError as exc:
                wrong = str(exc)
                talk = [*talk[:2], {"role": "assistant", "content": (raw or "")[:600]}, {"role": "user", "content": f"JSON: {wrong}"}]
        raise RuntimeError(f"The model did not give a usable step: {wrong}")


class WordChooser:
    """No model: presses what looks most like the words of the errand. It gets lost where the labels do not say what they do."""

    name = "words"
    _ADD = re.compile(r"\b(anad\w*|nuev[oa]\w*|crea\w*|apunt\w*|agreg\w*|alta|add|new|create|registr\w*|empez\w*|empiez\w*)\b|^\+")
    _SAVE = re.compile(r"\b(guard\w*|cre(a|ar)|anad(e|ir)|acept\w*|confirm\w*|list[oa]|hech[oa]|save|create|add|ok|continu\w*|siguiente|envi\w*|program\w*)\b")
    _DROP = re.compile(r"\b(cancel\w*|cerrar|close|english|espanol|borrar|elimin\w*|delete|descart\w*)\b")
    _COMMON = set("que del los las una uno para por con sin sus este esta ese como hoy has han haz app aplicacion the for and you have your with this that".split())

    def __init__(self) -> None:
        self.tried: Dict[str, Dict[str, int]] = {}
        self.filled: Dict[str, set] = {}

    def _words(self, text: str) -> set:
        return {word[:5] for word in re.findall(r"[a-z0-9]{3,}", errands.plain(text)) if word not in self._COMMON}

    def _value(self, row: Dict[str, Any], errand: str) -> str:
        label = errands.plain(" ".join(str(row.get(key) or "") for key in ("text", "placeholder", "tip")))
        dates = [_iso(match) for match in re.finditer(r"(\d{1,2}) de ([a-z]+)(?: de (\d{4}))?|(\d{1,2}) ([A-Z][a-z]+)(?: (\d{4}))?", errand)]
        dates = [item for item in dates if item]
        if row["role"] == "date" or re.search(r"fecha|vence|caduc|cumple|\bdia\b|date|due", label):
            return dates[1] if len(dates) > 1 and re.search(r"fin|vuelta|hasta|end|to\b", label) else (dates[0] if dates else "")
        if row["role"] == "time" or "hora" in label:
            hour = re.search(r"\b(\d{1,2}:\d{2})\b", errand)
            return hour[1] if hour else ""
        number = re.search(r"\b(\d+(?:[.,]\d+)?)\b(?! de [a-z])", errand)
        if row["role"] == "number" or re.search(r"importe|cantidad|precio|limite|tope|amount|price|€", label):
            return number[1].replace(",", ".") if number else ""
        if re.search(r"url|enlace|direccion|link|http", label):
            url = re.search(r"https?://\S+", errand)
            return url[0].rstrip(".") if url else ""
        quoted = re.search(r"«([^»]+)»", errand)
        if quoted:
            return quoted[1]
        url = re.search(r"https?://\S+", errand)
        if url:
            return url[0].rstrip(".")
        names = re.findall(r"(?<![.¿¡] )(?<!^)\b([A-ZÁÉÍÓÚÑ][\wáéíóúñ]+(?: [A-ZÁÉÍÓÚÑ][\wáéíóúñ]+)*)", errand)
        if names:
            return names[0]
        core = re.sub(r"^(Apunta que|Añade|Guarda|Crea|Tienes|Has visto|Quieres)\s+", "", errand).split(".")[0]
        return core[:60].strip()

    def choose(self, view: Dict[str, Any], diary: Dict[str, Any], picture: Optional[bytes]) -> Dict[str, Any]:
        errand = diary["errand"]["text"]
        place = f"{view['url']}|{view['dialog']}"
        tried, filled = self.tried.setdefault(place, {}), self.filled.setdefault(place, set())
        steps = diary["steps"]
        if len(steps) > 1 and steps[-1]["action"] == "click" and steps[-1].get("effect") and steps[-1].get("sent") and self._SAVE.search(errands.plain(steps[-1].get("label") or "")) \
                and any(step["action"] == "type" for step in steps[-4:-1]):
            return {"happened": "yes", "saw": view["title"], "unclear": [], "answer": "", "text": "", "target": None, "action": "done", "sure": 2, "expects": ""}
        base = {"happened": "first" if not steps else "yes" if steps[-1].get("effect") else "no", "saw": view["title"], "unclear": [], "answer": "", "text": "", "target": None}
        controls = [row for row in view["controls"] if not row.get("off")]
        fields = [row for row in controls if row["role"] in ("textbox", "date", "number", "time") and not re.search(r"busc|search|filtr", errands.plain((row.get("text") or "") + (row.get("placeholder") or "")))]
        if view["dialog"] or filled or any(self._ADD.search(errands.plain(step.get("label") or "")) for step in steps[-2:]):
            for row in fields:
                key = f"{row['role']}{row.get('text')}{row.get('placeholder')}"
                if key in filled or row.get("value"):
                    continue
                filled.add(key)
                value = self._value(row, errand)
                if value:
                    return {**base, "action": "type", "target": row["n"], "text": value, "sure": 2, "expects": "Queda escrito en el campo"}
        wanted = self._words(errand)
        ranked = []
        for row in controls:
            label = errands.plain(row.get("text") or row.get("tip") or "")
            key = f"{row['role']}|{label}|{row.get('icon')}"
            if row["role"] not in ("button", "link", "tab", "radio", "checkbox", "other") or row.get("on") or self._DROP.search(label):
                continue
            score = 2.0 * len(self._words(label) & wanted) / (1 + 0.15 * len(self._words(label)))
            score += 1.6 if self._ADD.search(label) else 0
            score += 2.5 if filled and self._SAVE.search(label) else 0
            score += 0.4 if row["role"] in ("tab", "link") and label else 0
            score -= 1.7 * tried.get(key, 0)
            score -= 1 if not label else 0
            ranked.append((score, -row["n"], row, key))
        ranked.sort(key=lambda item: item[:2], reverse=True)
        if ranked and ranked[0][0] > 0.3:
            score, _, row, key = ranked[0]
            tried[key] = tried.get(key, 0) + 1
            name = row.get("text") or row.get("tip") or row.get("icon")
            return {**base, "action": "click", "target": row["n"], "sure": 3 if score > 3 else 2 if score > 1.8 else 1, "expects": f"Llevarme a «{name}»"}
        if view["more"] and not any(step["action"] == "scroll" for step in steps[-2:]):
            return {**base, "action": "scroll", "sure": 1, "expects": "Ver si hay algo más abajo"}
        if len(steps) > 3 and steps[-1]["action"] != "back" and sum(step["action"] == "back" for step in steps) < 3:
            return {**base, "action": "back", "sure": 0, "expects": "Volver a empezar"}
        return {**base, "action": "give_up", "sure": 0, "expects": "", "saw": "No encuentro dónde se hace"}


def _iso(match: re.Match) -> str:
    day, month, year = (match[1], match[2], match[3]) if match[1] else (match[4], match[5], match[6])
    names = [name.lower() for months in errands._MONTHS.values() for name in months]
    if month.lower() not in names:
        return ""
    number = names.index(month.lower()) % 12 + 1
    from datetime import date
    today = date.today()
    when = date(int(year) if year else today.year, number, int(day))
    return (when if year or when >= today else date(today.year + 1, number, int(day))).isoformat()


class Visit:
    """One person, one errand, one app."""

    def __init__(self, browser: Any, instance: Any, errand: Dict[str, Any], chooser: Chooser, folder: Path, *, lang: str = "es",
                 persona: str = "calm", device: str = "desktop", max_steps: int = MAX_STEPS, max_seconds: float = MAX_SECONDS,
                 on_step: Optional[Callable[[Dict[str, Any]], None]] = None, stop: Optional[Callable[[], bool]] = None):
        self.instance, self.errand, self.chooser, self.folder = instance, errand, chooser, folder
        self.max_steps, self.max_seconds = max_steps, max_seconds
        self.on_step, self.stop = on_step or (lambda diary: None), stop or (lambda: False)
        self.page = new_page(browser, instance.url, viewport=DEVICES[device], lang=lang)
        self.waiting: Dict[Any, float] = {}
        self.sent = self.extra = 0
        self.errors: List[str] = []
        page = self.page
        page.on("request", self._sent)
        page.on("requestfinished", lambda req: self.waiting.pop(req, None))
        page.on("requestfailed", lambda req: self.waiting.pop(req, None))
        page.on("pageerror", lambda err: self.errors.append(str(err)[:200]))
        page.on("dialog", self._native_dialog)
        page.on("filechooser", lambda _c: self._extra())
        page.on("download", lambda _d: self._extra())
        self.diary: Dict[str, Any] = {
            "app": errand["app"], "app_name": instance.checkout.name, "commit": instance.checkout.commit(), "lang": lang, "persona": persona, "device": device,
            "size": DEVICES[device], "errand": {"id": errand["id"], "text": errands.text(errand, lang), "clicks": errand.get("clicks") or 0},
            "by": chooser.name, "started": time.time(), "state": "running", "steps": [], "shots": []}

    def _extra(self) -> None:
        self.extra += 1

    def _native_dialog(self, dialog: Any) -> None:
        self.extra += 1
        dialog.accept()                                       # «Are you sure?»: they meant it

    def _sent(self, req: Any) -> None:
        if req.resource_type in ("xhr", "fetch"):
            self.sent += 1
            self.waiting[req] = time.monotonic()

    def _shot(self, name: str) -> bytes:
        picture = self.page.screenshot(type="jpeg", quality=82)
        (self.folder / name).write_bytes(picture)
        self.diary["shots"].append(name)
        return picture

    def _achieved(self) -> bool:
        check = self.errand["check"]
        if check.get("answer"):
            return False
        return errands.done(check, instance=self.instance, screen=self.page.evaluate("() => window.__tu.text()"))

    def _act(self, step: Dict[str, Any], view: Dict[str, Any]) -> None:
        page, action = self.page, step["action"]
        page.evaluate("() => window.__tu.listen(true)")
        page.wait_for_timeout(300)
        page.evaluate("() => window.__tu.listen(false)")
        drawn = page.screenshot(type="jpeg", quality=40) if page.evaluate("() => window.__tu.drawn()") else b""
        sent, extra, url, begun = self.sent, self.extra, page.url, time.monotonic()
        row = next((item for item in view["controls"] if item["n"] == step.get("target")), None)
        try:
            if row is not None:
                step.update(label=row.get("text") or row.get("placeholder") or row.get("tip") or "", role=row["role"], x=row["x"], y=row["y"], w=row["w"], h=row["h"],
                            icon=row.get("icon", ""))
                element = page.evaluate_handle("(n) => window.__tu.at(n)", row["n"]).as_element()
            if action == "click":
                if row["role"] in ("combobox",) and row.get("options"):
                    step["note"] = "native list"
                page.mouse.click(row["x"], row["y"]) if row["h"] > 2 else element.click(timeout=2500)
            elif action == "type":
                try:
                    element.fill(step["text"], timeout=2500)
                except Exception:  # noqa: BLE001 - a field that only takes keys
                    element.click(timeout=2500)
                    page.keyboard.type(step["text"], delay=15)
            elif action == "select":
                options = row.get("options") or []
                wanted = errands.plain(step["text"])
                best = next((item for item in options if errands.plain(item) == wanted), None) or next((item for item in options if wanted and wanted in errands.plain(item)), None)
                if best is None:
                    raise ValueError("That option is not in the list")
                element.select_option(label=best, timeout=2500)
            elif action == "key":
                page.keyboard.press({"intro": "Enter", "esc": "Escape"}.get(step["text"].lower(), step["text"] or "Enter"))
            elif action == "scroll":
                size = self.diary["size"]
                page.mouse.move(size["width"] * 0.6, size["height"] * 0.6)
                page.mouse.wheel(0, -500 if step["text"].lower() in ("up", "arriba") else 500)
            elif action == "back":
                page.go_back(timeout=5000)
        except Exception as exc:  # noqa: BLE001 - a person would simply see that nothing happened
            step["trouble"] = str(exc).split("\n")[0][:200]
        page.wait_for_timeout(450)
        heard = self._heard()
        while not heard["changes"] and not heard["url"] and time.monotonic() - begun < (6.0 if self.waiting else 1.5):
            page.wait_for_timeout(150)
            heard = self._heard()
        step["effect"] = bool(heard["changes"] or heard["url"] or heard["scroll"] or heard["values"] or heard.get("invalid") or self.extra > extra or page.url != url)
        if drawn and not step["effect"]:
            step["effect"] = page.screenshot(type="jpeg", quality=40) != drawn
        step["sent"] = self.sent - sent
        step["blind_ms"] = int(heard["first"] if heard.get("first") is not None else (time.monotonic() - begun) * 1000) if step["sent"] or not step["effect"] else 0
        try:
            quiet_down(page, 5000, 350)
        except Exception:  # noqa: BLE001 - still navigating
            page.wait_for_load_state("load", timeout=8000)
        step["ms"] = int((time.monotonic() - begun) * 1000)

    def _heard(self) -> Dict[str, Any]:
        try:
            return self.page.evaluate("() => window.__tu.heard()")
        except Exception:  # noqa: BLE001 - it navigated
            return {"changes": 1, "first": 0, "url": True, "scroll": False, "values": False}

    def run(self) -> Dict[str, Any]:
        diary, page = self.diary, self.page
        begun = time.monotonic()
        places: List[str] = []
        try:
            page.goto(self.instance.url + "/", wait_until="load", timeout=20000)
            quiet_down(page, 6000, 400)
            for number in range(1, self.max_steps + 1):
                if self.stop():
                    diary["state"] = "stopped"
                    break
                if time.monotonic() - begun > self.max_seconds:
                    diary["state"] = "out_of_time"
                    break
                view = page.evaluate("() => window.__tu.see()")
                place = page.evaluate("() => window.__tu.fingerprint()")
                picture = self._shot(f"{number:02d}.jpg")
                asked = time.monotonic()
                step = {"n": number, "at": round(asked - begun, 1), "url": view["url"], "title": view["title"], "shot": f"{number:02d}.jpg",
                        **self.chooser.choose(view, diary, picture)}
                step["think_ms"] = int((time.monotonic() - asked) * 1000)
                if place in places and places[-1] != place:
                    step["again"] = len(places) - 1 - places[::-1].index(place) + 1   # the step where they had already been here
                places.append(place)
                if diary["steps"]:
                    diary["steps"][-1]["happened"] = step["happened"]
                diary["steps"].append(step)
                if step["action"] in ("done", "give_up"):
                    diary["state"] = "says_done" if step["action"] == "done" else "gave_up"
                    diary["answer"] = step["answer"]
                    break
                self._act(step, view)
                if "achieved_at" not in diary and self._achieved():
                    diary["achieved_at"] = number
                self.on_step(diary)
            else:
                diary["state"] = "out_of_steps"
            quiet_down(page, 3000, 300)
            self._shot("end.jpg")
            check = self.errand["check"]
            diary["done"] = errands.done(check, instance=self.instance, screen=page.evaluate("() => window.__tu.text()"), answer=diary.get("answer", ""))
        except Exception as exc:  # noqa: BLE001 - the diary up to here is still worth reading
            logger.info("test_users: visit to %s ended: %s", diary["app"], exc)
            diary["state"] = "broken"
            diary["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            diary["done"] = "achieved_at" in diary
        diary["errors"] = self.errors[:10]
        diary["seconds"] = round(time.monotonic() - begun, 1)
        diary["measures"] = measures(diary)
        diary["snag"] = worst(diary)
        page.context.close()
        self.on_step(diary)
        return diary


# -- reading the diary ---------------------------------------------------------------------------------------------

def pains(diary: Dict[str, Any]) -> List[List[str]]:
    """What went wrong at each step, by name."""
    rows, before = [], {}
    for step in diary["steps"]:
        found = []
        if step["action"] not in ("done", "give_up", "wait") and not step.get("effect"):
            found.append("dead")
        if step.get("happened") == "no" and step.get("effect"):
            found.append("other")
        if step.get("again") or step["action"] == "back":
            found.append("back")
        if step.get("sure", 3) <= 1:
            found.append("doubt")
        if step.get("unclear"):
            found.append("unclear")
        if step.get("blind_ms", 0) > 1000 and step.get("effect"):
            found.append("slow")
        key = (step["url"], step["action"], step.get("label"), step.get("text"))
        if step["action"] in ("click", "type") and key in before:
            found.append("repeat")
        before[key] = step["n"]
        rows.append(found)
    return rows


_WEIGHT = {"dead": 3, "other": 2, "back": 2, "doubt": 2, "unclear": 1, "slow": 1, "repeat": 2}


def measures(diary: Dict[str, Any]) -> Dict[str, Any]:
    steps = [step for step in diary["steps"] if step["action"] not in ("done", "give_up")]
    hurt = pains(diary)
    needed = diary["errand"].get("clicks") or 0
    return {"steps": len(steps), "extra": max(0, len(steps) - needed) if needed else 0,
            "back": sum("back" in row for row in hurt), "dead": sum("dead" in row for row in hurt), "doubts": sum("doubt" in row for row in hurt),
            "slow": sum("slow" in row for row in hurt), "unclear": sorted({text for step in diary["steps"] for text in step.get("unclear") or []})[:12],
            "done": bool(diary.get("done")), "believed": diary["state"] == "says_done", "wrong_belief": diary["state"] == "says_done" and not diary.get("done")}


def worst(diary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The stretch of the visit that hurt most: where it starts and ends, how much, and why."""
    hurt = pains(diary)
    if not hurt:
        return None
    scores = [sum(_WEIGHT[name] for name in row) - 1 for row in hurt]
    best, start, total = (scores[0], 0, 0), 0, 0
    for index, score in enumerate(scores):
        if total <= 0:
            start, total = index, 0
        total += score
        if total > best[0]:
            best = (total, start, index)
    points, first, last = best
    names = [name for row in hurt[first:last + 1] for name in row]
    measured = diary.get("measures") or measures(diary)
    if measured["wrong_belief"]:
        points += 6
        names.append("wrong_belief")
        last = len(hurt) - 1
    elif not measured["done"]:
        points += 5
        names.append("not_done")
    points += min(4, measured["extra"] // 3)
    if points <= 0:
        return None
    steps = diary["steps"]
    focus = max(range(first, last + 1), key=lambda i: scores[i])
    return {"points": points, "first": steps[first]["n"], "last": steps[last]["n"], "focus": steps[focus]["n"],
            "why": sorted(set(names), key=lambda name: -_WEIGHT.get(name, 9)), "where": steps[focus]["url"], "label": steps[focus].get("label") or "",
            "text": {lang: describe(diary, first, last, focus, set(names), lang) for lang in ("es", "en")}}


def describe(diary: Dict[str, Any], first: int, last: int, focus: int, why: set, lang: str) -> str:
    steps = diary["steps"]
    step = steps[focus]
    label = step.get("label") or (step.get("icon") and (f"un icono ({step['icon']})" if lang == "es" else f"an icon ({step['icon']})")) or ""
    said = f"«{label}»" if step.get("label") else label
    unclear = sorted({text for item in steps[first:last + 1] for text in item.get("unclear") or []})[:3]
    if lang == "es":
        parts = []
        if "wrong_belief" in why:
            parts.append("Da el encargo por hecho y no lo está")
        if step["action"] == "click" and not step.get("effect"):
            parts.append(f"Pulsa {said} y no pasa nada")
        elif "other" in why and said:
            parts.append(f"Tras {'pulsar' if step['action'] == 'click' else 'rellenar'} {said} no pasa lo que esperaba" + (f" ({step['expects'].rstrip('.')})" if step.get("expects") else ""))
        elif step.get("again"):
            parts.append(f"Vuelve a una pantalla en la que ya había estado (paso {step['again']})")
        elif step.get("sure", 3) <= 1 and said:
            parts.append(f"Prueba con {said} sin saber si es ahí")
        if last > first:
            parts.append(f"Está así {last - first + 1} pasos, del {steps[first]['n']} al {steps[last]['n']}")
        if unclear:
            parts.append("No entiende " + ", ".join(f"«{text}»" for text in unclear))
        if "not_done" in why:
            parts.append({"gave_up": "Lo deja sin hacer", "out_of_steps": "No llega a hacerlo"}.get(diary["state"], "El encargo queda sin hacer"))
    else:
        parts = []
        if "wrong_belief" in why:
            parts.append("Takes the errand for done and it is not")
        if step["action"] == "click" and not step.get("effect"):
            parts.append(f"Presses {said} and nothing happens")
        elif "other" in why and said:
            parts.append(f"After {'pressing' if step['action'] == 'click' else 'filling in'} {said} something else happens" + (f" ({step['expects'].rstrip('.')})" if step.get("expects") else ""))
        elif step.get("again"):
            parts.append(f"Ends up on a screen they had already seen (step {step['again']})")
        elif step.get("sure", 3) <= 1 and said:
            parts.append(f"Tries {said} without knowing whether that is it")
        if last > first:
            parts.append(f"It lasts {last - first + 1} steps, from {steps[first]['n']} to {steps[last]['n']}")
        if unclear:
            parts.append("Does not understand " + ", ".join(f"«{text}»" for text in unclear))
        if "not_done" in why:
            parts.append({"gave_up": "Leaves it undone", "out_of_steps": "Never gets there"}.get(diary["state"], "The errand is left undone"))
    return ". ".join(parts) + "." if parts else ""
