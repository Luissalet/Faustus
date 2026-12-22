"""src/miniapps/maker.py -- a sentence in, a tested app out; and the same to change one or mend it.

The writer gets the kit's guide (guide.md), the two finished apps most like the request (patterns/ and examples/), what
the other apps of the house can give for it with a real sample inside, and the person's own words. What it writes is
used at once by `probe.py` on a copy of the data; whatever fails goes back to it, up to `ROUNDS` times, with the code as
it stands. A change is asked for as replacements over the present code, keeps every control it was not asked to remove
and every list that holds something, and becomes a new version only when it works at least as well as the one before.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from src import panels

from . import data, house, kits, probe, shell, store

logger = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
ROUNDS = 3
MAX_CODE = 60_000
Progress = Optional[Callable[[Dict[str, Any]], Awaitable[None]]]
Ask = Callable[[List[Dict[str, str]]], Awaitable[Tuple[str, str]]]

ICONS = "plus list-checks timer trophy ferris-wheel dices washing-machine shirt luggage plane spool printer cuboid book-open pen-line feather lightbulb shopping-cart utensils chef-hat wallet hand-coins gamepad-2 swords target heart star calendar-check alarm-clock leaf droplet dumbbell footprints car bike house wrench ruler scale calculator music film camera map-pin users gift paw-print moon sun flag tag archive repeat history chart-column table kanban"

SYSTEM = """You write small apps for one person, who will use each of them for years. You write them with a kit that already looks and behaves like the rest of their apps, so an app is short: usually 40 to 140 lines.

{guide}

# How you answer
First these lines, then the code in one block, and nothing else:
NAME: two or three words, in the language of the request
ICON: one of: {icons}
ABOUT: what it is for, in at most twelve words, in the language of the request
SIZE: width x height of its window, such as 480x720 (up to 1100 wide for tables and boards)
```js
…
```"""

EDIT = """
When you are given code that exists, answer only with the lines that change, as blocks like this one (one or several), copying the old lines exactly as they are, enough of them to be found once:
<<<<<<< SEARCH
old lines
=======
new lines
>>>>>>> REPLACE
If more than half of it changes, give all the code in one ```js block instead."""


class MakerError(Exception):
    """Told to the person as it is."""


class ModelAway(MakerError):
    """The model is not loaded now, and whoever keeps it says so: what was asked for waits for it."""


EFFORT = ""                # how much the model thinks before writing: "" leaves it as the person has it
AWAY_EVERY_S = 30.0
AWAY_S = 14 * 24 * 3600.0  # asked for before a journey, it is there on coming back


class ModelSlow(ModelAway):
    """No answer in all the time it was given: it may be waiting in the queue, and it may be stuck."""


def _still_asked() -> None:
    """The person's turn lasts a quarter of an hour in the queue of the model, and they still want what they asked for."""
    try:
        from src.hoard_link import modelq
        modelq._context.set({k: v for k, v in modelq._context.get().items() if k not in ("turn", "need")})  # noqa: SLF001
        modelq.open_turn("miniapps", "faustus")
    except Exception:  # noqa: BLE001 - without the queue it is asked all the same
        logger.debug("miniapps: no queue to tell", exc_info=True)


def language(text: str) -> str:
    words = set(re.findall(r"[a-záéíóúñü]+", str(text or "").lower()))
    en = len(words & {"the", "a", "an", "with", "make", "me", "my", "of", "for", "and", "to", "app", "want", "that", "please", "add", "button", "is", "when"})
    es = len(words & {"el", "la", "los", "las", "un", "una", "con", "de", "del", "mis", "mi", "que", "hazme", "ponle", "quiero", "para", "y", "por", "en", "app", "botón", "cuando", "añade", "haz"})
    return "en" if en > es else "es"


# -- reading the answer ---------------------------------------------------------------------------------------------------
def parse(text: str) -> Dict[str, Any]:
    """`{name, icon, about, size, code, css, edits, needs}` out of an answer, whatever came around it."""
    out: Dict[str, Any] = {"edits": [], "code": None, "css": None}
    for key, name in (("NAME", "name"), ("ICON", "icon"), ("ABOUT", "about"), ("NEEDS", "needs")):
        m = re.search(rf"^[ \t*]*{key}[ \t*]*:[ \t*]*(.+?)[ \t*]*$", text, re.M | re.I)
        if m:
            out[name] = m.group(1).strip().strip("`«»\"“”.").strip()
    m = re.search(r"^[ \t*]*SIZE[ \t*]*:\D*(\d{3,4})\s*[x×,]\s*(\d{3,4})", text, re.M | re.I)
    if m:
        out["size"] = [int(m.group(1)), int(m.group(2))]
    out["edits"] = [(a, b) for a, b in re.findall(r"<{5,9} ?SEARCH[^\n]*\n(.*?)\n?={5,9}[^\n]*\n(.*?)\n?>{5,9} ?REPLACE", text, re.S)]
    if not out["edits"]:
        blocks = [(lang.lower(), body) for lang, body in re.findall(r"```([\w+-]*)[ \t]*\n(.*?)(?:\n```|\Z)", text, re.S)]
        code = [b for lang, b in blocks if lang in ("js", "javascript", "jsx", "mjs", "") and re.search(r"html`|\brun\s*\(", b)]
        css = [b for lang, b in blocks if lang == "css"]
        if not code and re.search(r"html`", text) and "```" not in text:
            code = [text[re.search(r"^(?:const|let|function|//|/\*)", text, re.M).start():]] if re.search(r"^(?:const|let|function|//|/\*)", text, re.M) else []
        if code:
            out["code"] = tidy(max(code, key=len))
        if css:
            out["css"] = css[0]
    return out


def tidy(code: str) -> str:
    """What a writer adds out of habit and the page already gives."""
    code = re.sub(r"^\s*<script[^>]*>\s*\n?|\n?\s*</script>\s*$", "", code.strip("\n"))
    code = re.sub(r"^\s*(?:import\s.+?from\s+['\"].+?['\"];?|import\s+['\"].+?['\"];?|export\s+default\s+\w+;?)\s*$\n?", "", code, flags=re.M)
    code = re.sub(r"^\s*(?:const|let|var)\s*\{[^}]*\}\s*=\s*(?:window\.)?(?:kit|preact|preactHooks|React|htm|window)\s*;?\s*$\n?", "", code, flags=re.M)
    return _templates(re.sub(r"^export\s+(?:default\s+)?(?=function|const|class)", "", code, flags=re.M).strip("\n"))


def _templates(code: str) -> str:
    """The habits of JSX inside html`…`, said as templates say them: `={x}` and `{x}` are `${x}`, `{/* … */}` goes away and
    `<>…</>` is a Fragment. What is outside the templates is left as it is."""
    if not re.search(r"[^$]\{/\*|=\{|</?>|>\s*\{|\}\s*<", code):
        return code
    out: List[str] = []
    stack: List[str] = ["js"]              # js, html (inside html`…`), text (any other template)
    depth, i, n = [0], 0, len(code)
    while i < n:
        c, two = code[i], code[i:i + 2]
        if stack[-1] == "js":
            if two in ("//", "/*"):
                end = code.find("\n", i) if two == "//" else code.find("*/", i + 2) + 2
                end = n if end < i + 2 else end
                out.append(code[i:end])
                i = end
                continue
            if c in "'\"" or c == "/" and re.search(r"(?:^|[(,=:\[!&|?{};\n]|return|=>)\s*$", "".join(out[-40:])):
                m = re.compile(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[a-z]*").match(code, i)
                if m:
                    out.append(m.group(0))
                    i = m.end()
                    continue
            if c == "`":
                stack.append("html" if re.search(r"\bhtml\s*$", "".join(out[-12:])) else "text")
            elif c == "{":
                depth[-1] += 1
            elif c == "}":
                if depth[-1] == 0 and len(stack) > 1:
                    stack.pop()
                    depth.pop()
                else:
                    depth[-1] -= 1
        elif c == "\\":
            out.append(two)
            i += 2
            continue
        elif c == "`":
            stack.pop()
        elif two == "${":
            stack.append("js")
            depth.append(0)
            out.append(two)
            i += 2
            continue
        elif stack[-1] == "html":
            note = re.compile(r"\{\s*/\*.*?\*/\s*\}", re.S).match(code, i)
            if note:
                i = note.end()
                continue
            if two == "<>" or code.startswith("</>", i):
                out.append("<${Fragment}>" if two == "<>" else "</${Fragment}>")
                i += 2 if two == "<>" else 3
                continue
            if c == "{":
                stack.append("js")
                depth.append(0)
                out.append("${")
                i += 1
                continue
        out.append(c)
        i += 1
    return "".join(out) if len(stack) == 1 else code


def apply_edits(code: str, edits: List[Tuple[str, str]]) -> Tuple[str, List[str]]:
    """The code with each replacement made, and the ones that could not be placed. Spaces at the ends of lines and the
    indentation may differ; the words may not, and the place must be only one."""
    lost = []
    for old, new in edits:
        if old and code.count(old) == 1:
            code = code.replace(old, new)
            continue
        if not old.strip():
            code = code.rstrip() + "\n\n" + new + "\n"
            continue
        want = [re.sub(r"\s+", " ", x).strip() for x in old.strip("\n").split("\n")]
        have = code.split("\n")
        flat = [re.sub(r"\s+", " ", x).strip() for x in have]
        at = [i for i in range(len(have) - len(want) + 1) if flat[i:i + len(want)] == want]
        if len(at) != 1:
            lost.append(old)
            continue
        gap = len(have[at[0]]) - len(have[at[0]].lstrip()) - (len(old.strip("\n")) - len(old.strip("\n").lstrip(" ")))
        shifted = [(" " * gap + x if gap > 0 else x[min(-gap, len(x) - len(x.lstrip())):]) if x.strip() else x for x in new.split("\n")] if gap else new.split("\n")
        code = "\n".join(have[:at[0]] + shifted + have[at[0] + len(want):])
    return _templates(code), lost


def lint(code: str, lang: str = "es") -> List[str]:
    """What is seen without running it."""
    es, bare = lang.startswith("es"), re.sub(r"(?<![:\"'`])//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
    out = []
    if re.search(r"(?<![\w.])(?:alert|confirm|prompt)\s*\(", bare):
        out.append("Usa sure(), askFor() o toast() en lugar de alert, confirm o prompt." if es else "Use sure(), askFor() or toast() instead of alert, confirm or prompt.")
    if re.search(r"\b(?:localStorage|sessionStorage|indexedDB)\b", bare):
        out.append("Lo que se guarda va en useList o useValue, no en localStorage." if es else "What is kept goes in useList or useValue, not in localStorage.")
    if re.search(r"(?:src|href)=[\"']https?://|url\(\s*[\"']?https?://|fetch\(\s*[\"'`]https?://|new WebSocket", bare):
        out.append("No puede pedir nada a internet: tiene que abrir igual dentro de unos años." if es else "It cannot ask the internet for anything: it has to open just the same years from now.")
    if re.search(r"#[0-9a-fA-F]{6}\b|rgba?\(|linear-gradient", bare) and not re.search(r"type:?=?\s*['\"]color", bare):
        out.append("Quita los colores fijos y los degradados: usa los del kit (var(--hoard-…))." if es else "Take out fixed colours and gradients: use the kit's (var(--hoard-…)).")
    return out


# -- what the writer sees --------------------------------------------------------------------------------------------------
def _samples() -> List[Dict[str, str]]:
    out = []
    for folder in ("examples", "patterns"):
        for f in sorted((HERE / folder).glob("*.js")):
            code = f.read_text(encoding="utf-8").strip()
            first = re.match(r"//\s*(.+)", code)
            out.append({"id": f.stem, "about": first.group(1) if first else f.stem, "code": code})
    return out


def _like(request: str, n: int = 2) -> List[Dict[str, str]]:
    """The finished apps nearest to a request, by their words; without any in common, the two that show the most."""
    want = house._stems(request)  # noqa: SLF001
    rows = _samples()
    ranked = sorted(rows, key=lambda s: -(3 * len(want & house._stems(s["about"])) + len(want & house._stems(s["code"][:2500]))))  # noqa: SLF001
    first = [r for r in ranked if want & house._stems(r["about"] + r["code"][:2500])]  # noqa: SLF001
    fallback = [r for i in ("tiempo", "marcador", "lista") for r in rows if r["id"] == i]
    return (first + [f for f in fallback if f not in first])[:n]


def system_prompt(editing: bool = False) -> str:
    guide = (HERE / "guide.md").read_text(encoding="utf-8").strip()
    return SYSTEM.replace("{guide}", guide).replace("{icons}", ICONS) + (EDIT if editing else "")


def _numbers(code: str, lines: List[int]) -> str:
    rows, near = code.split("\n"), sorted({i for n in lines for i in range(n - 2, n + 3)})
    return "\n".join(f"{i:4} {rows[i - 1]}" for i in near if 1 <= i <= len(rows))


# -- the model -----------------------------------------------------------------------------------------------------------------
def _asker(owner: str, model: str = "", endpoint: str = "", *, timeout: float = 600.0, lang: str = "es") -> Ask:
    """One bare call to the model of the turn; to the one the person chats with when there is none or it does not take it."""
    failed = []

    def usual() -> Any:
        from src.endpoint_resolver import resolve_endpoint
        for role in ("default", "task"):
            url, name, headers = resolve_endpoint(role, owner=owner or None)
            if url and name:
                return url, name, headers, role
        return None

    async def ask(messages: List[Dict[str, str]], effort: str = EFFORT) -> Tuple[str, str]:
        from src import fresh_llm
        from src.hoard_link import modelq
        own = bool(model) and not failed and not endpoint.startswith("faustus-cli")
        for mine in ([True, False] if own else [False]):
            route = None if mine else await asyncio.to_thread(usual)
            try:
                with modelq.task("miniapps", fresh=True):                # asked for twice, it is another app and not the first one again
                    text, info = await fresh_llm.ask(owner or "", messages, model=model if mine else "", route=route, max_tokens=24_000, timeout=timeout, run_id="miniapps", effort=effort)
                return text, str(info.get("model") or model)
            except Exception as exc:  # noqa: BLE001
                if mine:
                    failed.append(str(exc))
                    logger.info("miniapps: the model of the turn did not take it (%s); asking the usual one", str(exc)[:200])
                    continue
                if isinstance(exc, asyncio.TimeoutError) or getattr(exc, "status_code", 0) == 504:
                    raise ModelSlow("El modelo no contesta" if lang != "en" else "The model does not answer") from exc
                why = str(getattr(exc, "detail", None) or exc)
                said = re.search(r"\(HTTP 503\)\.?\s*(\S.*)$", why, re.S)
                if said or getattr(exc, "error_class", "") == "model_away" and getattr(exc, "status_code", 503) == 503:
                    raise ModelAway((said.group(1) if said else why).strip().rstrip(".")[:200]) from exc
                if getattr(exc, "status_code", 0) in (502, 503):          # nobody at that address: it is restarting, or that machine is off
                    logger.info("miniapps: %s", why[:300])
                    raise ModelAway("El modelo no contesta" if lang != "en" else "The model does not answer") from exc
                raise MakerError(f"El modelo no contesta: {why[:300]}") from exc
        raise MakerError("El modelo no contesta")
    ask.calmer = lambda messages: ask(messages, "low")  # type: ignore[attr-defined]
    return ask


class _Work:
    """One app being written: what it has said, what it has spent and what the test found."""

    def __init__(self, lang: str, progress: Progress, ask: Ask, *, patient: bool = False):
        self.lang, self.progress, self.ask, self.model, self.calls, self.t0 = lang, progress, ask, "", 0, time.monotonic()
        self.patient = patient           # a page follows it: with the model away it waits. In a conversation the model is there or nobody asks

    def tr(self, es: str, en: str) -> str:
        return es if self.lang.startswith("es") else en

    async def say(self, step: str, text: str, **more: Any) -> None:
        if self.progress:
            await self.progress({"step": step, "text": text, "seconds": round(time.monotonic() - self.t0), **more})

    async def call(self, messages: List[Dict[str, str]], step: str, text: str) -> Dict[str, Any]:
        """Ask, telling how long it is taking; an answer without code is asked for once more."""
        await self.say(step, text)

        async def beat() -> None:
            while True:
                await asyncio.sleep(5)
                await self.say(step, text)
        for attempt in (1, 2):
            clock = asyncio.ensure_future(beat())
            try:
                answer, self.model = await (self.ask if attempt == 1 else getattr(self.ask, "calmer", self.ask))(messages)      # what it thought left no room for the code
            except ModelAway as exc:
                clock.cancel()
                answer = await self.wait(messages, exc, step, text)
            finally:
                clock.cancel()
            self.calls += 1
            got = parse(answer)
            if got["code"] or got["edits"] or got.get("needs"):
                return got
            messages = [*messages, {"role": "assistant", "content": answer[:4000] or "…"},
                        {"role": "user", "content": "There is no code in that answer. Answer in the form you were told: the lines first and then the code in one block."}]
        raise MakerError(self.tr("El modelo no ha escrito ninguna app. Prueba a decirlo de otra manera.", "The model wrote no app. Try saying it another way."))

    async def wait(self, messages: List[Dict[str, str]], away: ModelAway, step: str, text: str) -> str:
        """The model is away: say until when, and ask again until it is back."""
        since, slow = time.monotonic(), 0
        while self.patient and time.monotonic() < since + AWAY_S and slow < 3:
            await self.say("wait", f"{away}. " + self.tr("La hago en cuanto vuelva", "I will make it as soon as it is back"))
            await asyncio.sleep(min(300.0, AWAY_EVERY_S * (1 + (time.monotonic() - since) / 1800)))          # after some hours, every five minutes
            _still_asked()
            try:
                answer, self.model = await self.ask(messages)
                await self.say(step, text)
                return answer
            except ModelAway as again:
                away, slow = again, slow + 1 if isinstance(again, ModelSlow) else 0
        raise away

    async def test(self, name: str, code: str, css: str, kept: Dict[str, Any], app_id: str, *, shots: Optional[Path] = None) -> Dict[str, Any]:
        page = shell.compose(name, code, css, self.lang)
        boot = {"id": app_id, "name": name, "lang": self.lang, "data": kept}
        try:
            raw = await asyncio.to_thread(probe.run, page, boot, reader=house.probe_reader, shots=shots)
        except RuntimeError as exc:
            logger.info("miniapps: not tested: %s", exc)
            return {"ok": True, "tested": False, "problems": [], "controls": [], "why": str(exc)[:200]}
        except Exception as exc:  # noqa: BLE001 - a browser that dies is not the app's fault
            logger.warning("miniapps: the test itself failed: %s", exc)
            return {"ok": True, "tested": False, "problems": [], "controls": [], "why": str(exc)[:200]}
        return probe.report(raw, lang=self.lang, first_line=shell.line_offset(page))


def _severity(report: Dict[str, Any]) -> int:
    """How bad: a page that does not paint weighs more than a button that says nothing."""
    text = " ".join(report.get("problems") or [])
    return 100 * bool(re.search(r"no llega a pintarse|never paints|sale vacía|is blank|SyntaxError|se queda colgada|it hangs|no arranca|does not start", text)) + \
        10 * len(re.findall(r"línea|line \d|Error|no existe|There is no", text)) + len(report.get("problems") or [])


def _harmless(report: Dict[str, Any]) -> bool:
    """Only buttons that did nothing: worth one try, since the test has little to press them with."""
    return bool(report.get("problems")) and all(re.search(r"no hace nada$|does nothing$", p) for p in report["problems"])


def _calm(report: Dict[str, Any]) -> Dict[str, Any]:
    if _harmless(report):
        report.update(ok=True, notes=report["problems"], problems=[])
    return report


async def _mend(w: _Work, head: List[Dict[str, str]], name: str, code: str, css: str, kept: Dict[str, Any], app_id: str, *, extra: Optional[Callable[[str, Dict[str, Any]], List[str]]] = None,
                shots: Optional[Path] = None) -> Tuple[str, str, Dict[str, Any]]:
    """Test, send back what fails, and test again. Returns the best version seen."""
    best: Optional[Tuple[int, str, str, Dict[str, Any]]] = None
    before, system = None, [{"role": "system", "content": system_prompt(editing=True)}]
    for n in range(ROUNDS + 1):
        await w.say("test", w.tr("Probándola", "Trying it"), round=n)
        found = await w.test(name, code, css, kept, app_id, shots=shots)
        more = lint(code, w.lang) + (extra(code, found) if extra else [])
        found["problems"] = (found["problems"] + [m for m in more if m not in found["problems"]])[:14]
        found["ok"] = not found["problems"]
        if n:                                          # looked at once already: noted down, and the app is fine
            _calm(found)
        weight = _severity(found)
        if best is None or weight < best[0]:
            best = (weight, code, css, found)
        if found["ok"] or n == ROUNDS or code == before:
            break
        before = code
        lines = [int(x) for p in found["problems"] for x in re.findall(r"(?:línea|line) (\d+)", p)]
        asked = "I used the app and this went wrong:\n- " + "\n- ".join(found["problems"]) + (f"\n\nThe lines named, with their numbers:\n{_numbers(code, lines)}" if lines else "") + \
                "\n\nMend all of it without taking anything out of the app." + (" If a button is right to do nothing there, because there was nothing to choose from, disable it." if _harmless(found) else "")
        got = await w.call([*system, *head, {"role": "assistant", "content": f"```js\n{code}\n```" + (f"\n```css\n{css}\n```" if css else "")}, {"role": "user", "content": asked}],
                           "fix", w.tr(f"Arreglando: {found['problems'][0]}"[:160], f"Mending: {found['problems'][0]}"[:160]))
        if got["edits"]:
            new, lost = apply_edits(code, got["edits"])
            if lost and new == code:
                got = await w.call([*system, *head, {"role": "assistant", "content": f"```js\n{code}\n```"}, {"role": "user", "content": asked + "\n\nGive all the code in one ```js block."}],
                                   "fix", w.tr("Arreglando otra vez", "Mending again"))
                new = got["code"] or code
            code = new
        elif got["code"]:
            code = got["code"]
        css = got["css"] if got["css"] is not None else css
    return best[1], best[2], best[3]


def _keep_shots(app_id: str, shots: Path) -> None:
    import shutil
    for f in shots.glob("check*.png"):
        shutil.copyfile(f, store._folder(app_id) / f.name)  # noqa: SLF001


def _test_note(found: Dict[str, Any]) -> Dict[str, Any]:
    return {k: found.get(k) for k in ("ok", "tested", "problems", "controls", "ms", "build", "why") if found.get(k) is not None} | {"at": time.strftime("%Y-%m-%dT%H:%M:%S")}


async def make(request: str, *, owner: str = "", session: str = "", context: str = "", apps: Optional[List[str]] = None, model: str = "", endpoint: str = "", state: str = "draft",
               by: str = "agent", lang: str = "", uris: Optional[List[str]] = None, progress: Progress = None, ask: Optional[Ask] = None) -> Dict[str, Any]:
    """Write the app a person asks for and keep it. `uris`: the things of other apps it is about (any `hoard://` address in
    the texts counts too). Raises MakerError when there is nothing worth keeping."""
    import tempfile
    request = str(request or "").strip()
    if len(request) < 3:
        raise MakerError("Di qué app quieres.")
    lang = lang or language(request)
    w = _Work(lang, progress, ask or _asker(owner, model, endpoint, lang=lang), patient=by == "person")
    uris = list(dict.fromkeys([*(uris or []), *re.findall(r"hoard://[^\s<>()\"'`]+", f"{request} {context}")]))[:6]
    if uris:
        apps = [*(apps or []), *(u.split("/")[2] for u in uris)]
        context = f"{context}\n\n{await asyncio.to_thread(house.told, uris)}".strip()
    about, chosen = await asyncio.to_thread(house.context_for, f"{request}\n{context[:2000]}", apps=apps)
    likes = "\n\n".join(f"### {s['about']}\n```js\n{s['code']}\n```" for s in _like(request))

    def user(house_text: str) -> str:
        return ("# Two finished apps, to see how they are written\n" + likes + "\n\n" + (house_text + "\n\n" if house_text else "") +
                (f"# What was being talked about\n{context.strip()[:9000]}\n\n" if context.strip() else "") +
                f"# The request, in the person's words\n{request}\n\nToday is {time.strftime('%A %d %B %Y')}. Texts of the app in {'Spanish of Spain' if w.lang.startswith('es') else 'the language of the request'}.")
    head = [{"role": "user", "content": user(about)}]
    text = w.tr("Escribiéndola", "Writing it")
    got = await w.call([{"role": "system", "content": system_prompt()}, *head], "write", text)
    if not got["code"] and got.get("needs"):
        wanted = [a.strip(" `.") for a in re.split(r"[,;\s]+", got["needs"]) if a.strip(" `.")]
        about, chosen = await asyncio.to_thread(house.context_for, request, apps=(apps or []) + chosen + wanted)
        head = [{"role": "user", "content": user(about) + "\n\nThose are all the details there are: write the app now."}]
        got = await w.call([{"role": "system", "content": system_prompt()}, *head], "write", text)
    if not got["code"] or len(got["code"]) > MAX_CODE:
        raise MakerError(w.tr("El modelo no ha escrito ninguna app. Prueba a decirlo de otra manera.", "The model wrote no app. Try saying it another way."))
    name = (got.get("name") or " ".join(request.split()[:4])).strip()[:48]
    with tempfile.TemporaryDirectory(prefix="miniapp-") as tmp:
        code, css, found = await _mend(w, head, name, got["code"], got["css"] or "", {}, "app", shots=Path(tmp))
        if _severity(found) >= 100:
            raise MakerError(w.tr("No ha salido una app que funcione: ", "No working app came out: ") + "; ".join(found["problems"][:3]))
        out = await asyncio.to_thread(store.create, name, code, css, icon=got.get("icon") or "", description=got.get("about") or "", lang=w.lang, request=request, by=by, model=w.model,
                                      session=session, state=state, size=got.get("size"), uses=sorted(set(found.get("uses") or [])))
        store.set_app(out["id"], test=_test_note(found))
        _keep_shots(out["id"], Path(tmp))
    await w.say("done", w.tr("Lista", "Ready"), id=out["id"])
    return {**store.get(out["id"], code=False), "calls": w.calls, "model": w.model, "seconds": round(time.monotonic() - w.t0)}


def _wanted_gone(request: str) -> bool:
    return bool(re.search(r"\b(quita|elimina|borra|sin |fuera|oculta|remove|delete|hide|without|drop|simplif|rehaz|de nuevo|redo|from scratch|cambia .* por )", house._fold(request)))  # noqa: SLF001


async def change(app_id: str, request: str, *, owner: str = "", context: str = "", model: str = "", endpoint: str = "", by: str = "agent", progress: Progress = None,
                 ask: Optional[Ask] = None, fixing: bool = False) -> Dict[str, Any]:
    """A new version of an app with what was asked. The data stays, and so does everything that was not mentioned."""
    import tempfile
    request = str(request or "").strip()
    if len(request) < 2:
        raise MakerError("Di qué quieres cambiar.")
    now = await asyncio.to_thread(store.get, app_id)
    kept = await asyncio.to_thread(data.read, app_id)
    w = _Work(now["lang"], progress, ask or _asker(owner, model, endpoint, lang=now["lang"]), patient=by == "person")
    about, _ = await asyncio.to_thread(house.context_for, request, apps=now["uses"] or None)
    lists = [f"- `{n}`: {len(rows)} items, for example {house._short(rows[-1], 500)}" for n, rows in kept["lists"].items() if rows]  # noqa: SLF001
    values = {k: v for k, v in kept["values"].items() if not k.startswith(("things:", "seed:", "fold:"))}
    recent = [v["note"] for v in store.versions(app_id)[:4] if v["note"]]
    head = [{"role": "user", "content": f"# An app that exists: «{now['name']}», version {now['version']}\nIt was made for: {now['request'] or now['description'] or now['name']}\n" +
             (f"Asked lately: {' / '.join(recent)}\n" if len(recent) > 1 else "") + "\n" +
             "# What it keeps now (names of lists, keys and fields cannot change: this is the person's data)\n" + ("\n".join(lists) or "- nothing yet") + (f"\n- single values: {house._short(values, 500)}" if values else "") + "\n\n" +  # noqa: SLF001
             (about + "\n\n" if about and "None seems needed" not in about else "") + (f"# What was being talked about\n{context.strip()[:3000]}\n\n" if context.strip() else "") + "# Its code"},
            {"role": "assistant", "content": f"```js\n{now['code']}\n```" + (f"\n```css\n{now['css']}\n```" if now["css"] else "")}]
    ask_text = (f"It fails: {request}\nFind why and mend it. Change nothing else." if fixing else
                f"# The change, in the person's words\n{request}\n\nDo that and nothing else: everything the app does now stays. A field that is new does not exist in what is already kept, so count on it being missing.")
    system = {"role": "system", "content": system_prompt(editing=True)}
    got = await w.call([system, *head, {"role": "user", "content": ask_text}], "write", w.tr("Arreglándola", "Mending it") if fixing else w.tr("Cambiándola", "Changing it"))
    code, css = now["code"], got["css"] if got["css"] is not None else now["css"]
    if got["edits"]:
        code, lost = apply_edits(code, got["edits"])
        if lost:
            got = await w.call([system, *head, {"role": "user", "content": ask_text + "\n\nGive all the code of the app in one ```js block."}], "write", w.tr("Cambiándola entera", "Changing it whole"))
            code = got["code"] or code
    elif got["code"]:
        code = got["code"]
    if code == now["code"] and css == now["css"]:
        raise MakerError(w.tr("El modelo no ha cambiado nada. Dilo de otra manera.", "The model changed nothing. Say it another way."))

    before = [c for c in (now["test"].get("controls") or [])]
    plain = lambda s: re.sub(r"[\d.,]+", "#", house._fold(s)).strip()  # noqa: E731,SLF001

    def extra(new: str, found: Dict[str, Any]) -> List[str]:
        out = []
        gone = [n for n, rows in kept["lists"].items() if rows and not re.search(rf"['\"`]{re.escape(n)}['\"`]", new) and re.search(rf"['\"`]{re.escape(n)}['\"`]", now["code"])]
        if gone:
            out.append(w.tr(f"ya no usa la lista «{gone[0]}», donde hay cosas guardadas: tiene que seguir usando ese nombre", f"it no longer uses the list “{gone[0]}”, which holds things: it must keep that name"))
        have = {plain(c) for c in found.get("controls") or []}
        missing = [c for c in before if plain(c) not in have]
        if missing and found.get("tested") and not _wanted_gone(request) and not fixing:
            out.append(w.tr("han desaparecido: " + ", ".join(f"«{m}»" for m in missing[:5]) + "; devuélvelos si no te lo han pedido", "these are gone: " + ", ".join(missing[:5]) + "; bring them back unless it was asked"))
        return out
    with tempfile.TemporaryDirectory(prefix="miniapp-") as tmp:
        code, css, found = await _mend(w, [*head, {"role": "user", "content": ask_text}], now["name"], code, css, kept, app_id, extra=extra, shots=Path(tmp))
        if _severity(found) >= 100:
            raise MakerError(w.tr("El cambio no ha funcionado y la app se queda como estaba: ", "The change did not work and the app stays as it was: ") + "; ".join(found["problems"][:3]))
        name = got.get("name") if got.get("name") and re.search(r"\b(ll[aá]mal|renombra|nombre|rename|call it|name)\b", request, re.I) else None
        out = await asyncio.to_thread(store.change, app_id, code=code, css=css, name=name, note=request, by=by, model=w.model, uses=sorted(set(now["uses"]) | set(found.get("uses") or [])))
        store.set_app(app_id, test=_test_note(found))
        _keep_shots(app_id, Path(tmp))
    await w.say("done", w.tr("Cambiada", "Changed"), id=app_id)
    return {**store.get(app_id, code=False), "calls": w.calls, "model": w.model, "seconds": round(time.monotonic() - w.t0), "before": now["version"]}


async def check(app_id: str, *, build: Optional[str] = None) -> Dict[str, Any]:
    """Test an app as it is, on a copy of its data, and note the result."""
    now = await asyncio.to_thread(store.get, app_id)
    w = _Work(now["lang"], None, None)  # type: ignore[arg-type]
    page, boot = store.page(app_id), {"id": app_id, "name": now["name"], "lang": now["lang"], "data": data.read(app_id)}
    try:
        raw = await asyncio.to_thread(probe.run, page, boot, build=build or store.meta(app_id)["app"].get("build"), reader=house.probe_reader, shots=store._folder(app_id))  # noqa: SLF001
    except RuntimeError as exc:
        return {"ok": True, "tested": False, "problems": [], "why": str(exc)[:200]}
    found = _calm(probe.report(raw, lang=w.lang, first_line=shell.line_offset(page)))
    if not build or build == store.meta(app_id)["app"].get("build"):
        store.set_app(app_id, test=_test_note(found))
    return found


async def answer(prompt: str, *, shape: Any = None, owner: str = "", app: str = "", ask: Optional[Ask] = None) -> Dict[str, Any]:
    """`askModel()` of an app: one short question to the person's own model, answered as text or in the shape asked for."""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise MakerError("Falta la pregunta.")
    system = f"You answer from inside «{app}», a small app of one person. Answer in the language of the question, directly, with no greeting and no comment about yourself."
    if shape is not None:
        system += " Answer with one JSON value and nothing else, with exactly this shape (the values are only an example of what goes in each place): " + json.dumps(shape, ensure_ascii=False)[:2000]
    asker = ask or _asker(owner, timeout=180.0)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt[:20_000]}]
    text, model = await asker(messages)
    if shape is None:
        return {"text": text.strip(), "json": None, "model": model}
    from src import fresh_llm
    value = fresh_llm.parse_json(text)
    if not isinstance(value, type(shape)):
        text, model = await asker([*messages, {"role": "assistant", "content": text[:2000]}, {"role": "user", "content": "Only the JSON, with the shape I gave you."}])
        value = fresh_llm.parse_json(text)
    if not isinstance(value, type(shape)):
        raise MakerError("El modelo no ha contestado con lo que pide la app. Prueba otra vez.")
    return {"text": text.strip(), "json": value, "model": model}
