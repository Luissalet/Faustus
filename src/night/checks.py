"""The piece's own checks, before the model rereads it: that it opens, that nothing is left open, that nothing else moved."""
from __future__ import annotations

import ast
import csv
import io
import json
import logging
import os
import re
import shutil
from collections import Counter
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

from src.process_hidden import run_hidden
from . import gaps
from .edits import END, NEW

logger = logging.getLogger(__name__)

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_CHATTY = re.compile(r"^\W*(aqu[ií] (?:tienes|est[aá])|claro[,!]|por supuesto|here(?:'s| is) (?:the|your)|sure[,!]|certainly|como modelo|as an ai|espero que)", re.I)


def row(name: str, ok: Optional[bool], es: str, en: str, detail: Any = None) -> Dict[str, Any]:
    """One check. `ok` None = it could not be made here; it is shown as such, never as a pass."""
    return {"name": name, "ok": ok, "es": es, "en": en, **({"detail": detail} if detail else {})}


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.open: List[str] = []
        self.bad: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in _VOID:
            self.open.append(tag)

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if tag not in self.open:
            self.bad.append(f"</{tag}>")
            return
        while self.open:
            last = self.open.pop()
            if last == tag:
                break
            if last not in ("p", "li", "td", "tr", "th", "option", "dt", "dd"):
                self.bad.append(f"<{last}>")


def opens(text: str, language: str) -> Dict[str, Any]:
    """Parse or compile the piece in its own format."""
    lang, problem = (language or "markdown").lower(), ""
    try:
        if lang == "python":
            ast.parse(text)
        elif lang == "json":
            json.loads(text)
        elif lang == "toml":
            import tomllib
            tomllib.loads(text)
        elif lang in ("yaml", "yml"):
            import yaml
            yaml.safe_load(text)
        elif lang in ("xml", "svg"):
            from defusedxml import ElementTree
            ElementTree.fromstring(text)
        elif lang == "csv":
            rows = [r for r in csv.reader(io.StringIO(text)) if r]
            widths = Counter(len(r) for r in rows)
            if not rows:
                problem = "no rows"
            elif len(widths) > 1:
                problem = f"rows of different widths: {dict(widths)}"
        elif lang == "html":
            tags = _Tags()
            tags.feed(text)
            tags.close()
            if tags.bad:
                problem = "unbalanced " + ", ".join(tags.bad[:5])
        elif lang in ("javascript", "js") and shutil.which("node"):
            run = run_hidden(["node", "--check", "-"], input=text.encode(), capture_output=True, timeout=30)
            if run.returncode:
                problem = run.stderr.decode("utf-8", "replace").strip()[-300:]
        elif lang in ("markdown", "text", "plain", ""):
            if len(re.findall(r"^(?:```|~~~)", text, re.M)) % 2:
                problem = "a code block is not closed"
            for block in re.findall(r"(?:^\|.*\|[ \t]*\n?){2,}", text, re.M):
                widths = {len(re.findall(r"(?<!\\)\|", line)) for line in block.strip().splitlines()}
                if len(widths) > 1:
                    problem = problem or "a table has rows of different widths"
        else:
            return row("opens", None, f"no se puede comprobar aquí un archivo {lang}", f"a {lang} file cannot be checked here")
    except Exception as exc:  # noqa: BLE001 - whatever the parser says is the finding
        problem = str(exc)[:300]
    if problem:
        return row("opens", False, "no se abre bien", "it does not open cleanly", problem)
    compiled = lang in ("python", "javascript", "js")
    return row("opens", True, "compila" if compiled else "se abre bien", "it compiles" if compiled else "it opens cleanly")


def words(text: str) -> int:
    return len(re.findall(r"\w+", text or ""))


def clean(text: str, language: str) -> List[Dict[str, Any]]:
    """Nothing left open, nothing said to the reader about the writing, no loops."""
    out = []
    left = [g for g in gaps.find(text, language) if g.kind != "open_box"]
    out.append(row("finished", not left, "no queda nada por escribir" if not left else "quedan huecos",
                   "nothing is left to write" if not left else "there are gaps left", [g.text for g in left[:5]]))
    paragraphs = [re.sub(r"\s+", " ", p).strip().lower() for p in re.split(r"\n\s*\n", text)]
    twice = [p[:120] for p, n in Counter(p for p in paragraphs if len(p) > 80).items() if n > 1]
    if twice:
        out.append(row("repeats", False, "repite párrafos", "it repeats paragraphs", twice[:3]))
    first = next((ln for ln in text.strip().splitlines() if ln.strip()), "")
    if _CHATTY.match(first):
        out.append(row("voice", False, "empieza hablándote en vez de con el texto", "it starts by talking to you instead of with the text", first[:160]))
    return out


def genre_of(title: str, form: str = "", kind: str = "") -> str:
    """The kind of writing, for the family's prose rules."""
    if kind in ("chapter", "scene", "story", "manuscript", "book"):
        return "novel"
    if re.search(r"\b(carta|correo|respuesta|letter|mail|e-mail|reply)\b", title or "", re.I) or form == "reply":
        return "mail"
    return "report" if re.search(r"\b(informe|memoria|acta|report|minutes)\b", title or "", re.I) else "general"


def prose(text: str, language: str, genre: str, attempt: int = 0) -> List[Dict[str, Any]]:
    """What makes a text read as if a machine had written it, by the family's shared rules (`fam_prose`). It asks for a correction
    twice at most, since a third pass makes a text worse, and after that it only says so: this never keeps a piece from the person."""
    if (language or "markdown") not in ("markdown", "text", "plain"):
        return []
    try:
        from src.hoard_link import fam_prose
        seen = fam_prose.check(text, genre=genre)
    except Exception:  # noqa: BLE001 - without the shared rules the piece goes on
        return []
    faults = [f for f in seen.get("findings") or [] if f.get("grade") == "fault"]
    if not faults and seen.get("verdict") != "machine":
        return [row("prose", True, "se lee natural", "it reads naturally")] if seen.get("verdict") != "short" else []
    shown = faults or [f for f in seen.get("findings") or [] if f.get("grade") == "check"] or seen.get("findings") or []
    said = list(dict.fromkeys(f"«{f.get('quote')}»: {f.get('hint') or f.get('why')}" for f in shown))[:8]
    return [row("prose", False if attempt < 2 else None, "hay frases de molde", "some phrases read as if a machine had written them", said)]


_FACT = re.compile(
    r"https?://[^\s)>\]\"']+|[\w.+-]+@[\w-]+\.[\w.]+|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b|"
    r"(?<![\w.,])\d+(?:[.,]\d+)*(?:\s?(?:%|€|\$|£|km|kg|cm|mm|ms|gb|mb|h\b))?", re.I)
_NAME = re.compile(r"(?<![.!?:\n]\s)(?<!^)\b([A-ZÁÉÍÓÚÑ][a-záéíóúñü]{2,}(?:\s+(?:de|del|la|y|of|the)?\s*[A-ZÁÉÍÓÚÑ][a-záéíóúñü]{2,})+)", re.M)


def unsourced(text: str, material: str) -> List[str]:
    """Figures, dates, addresses and full names of the piece that the material does not have. Small counts and years nobody would invent
    are left to the reader: a number under 13 without a unit is structure more often than a fact."""
    squeeze = lambda s: re.sub(r"[\s.,]", "", s).lower()  # noqa: E731
    known = squeeze(material)
    out: List[str] = []
    for m in _FACT.finditer(text):
        raw = m.group(0).strip().rstrip(".,")
        if re.fullmatch(r"\d{1,2}", raw) and int(raw) < 13:
            continue
        if squeeze(raw) not in known:
            out.append(raw)
    low = material.lower()
    for m in _NAME.finditer(text):
        if m.group(1).lower() not in low and not all(w.lower() in low for w in m.group(1).split()):
            out.append(m.group(1))
    return list(dict.fromkeys(out))[:20]


def _css() -> str:
    return ("body{font:16px/1.55 Georgia,'Times New Roman',serif;color:#1d1d1b;background:#fff;margin:0;padding:28px 32px;max-width:760px}"
            "h1{font-size:25px;line-height:1.25;margin:0 0 14px}h2{font-size:19px;margin:24px 0 8px}h3{font-size:16px;margin:18px 0 6px}"
            "p{margin:0 0 12px}table{border-collapse:collapse;width:100%;font-size:14px;margin:0 0 14px}td,th{border:1px solid #d8d6d0;padding:5px 8px;text-align:left}"
            "pre{background:#f5f4f0;padding:10px;overflow:auto;font-size:13px}code{font-family:Consolas,monospace}blockquote{margin:0 0 12px;padding-left:14px;"
            "border-left:2px solid #c9c6bd;color:#55534d}mark,.new{background:#e6f1e3;color:inherit}del{color:#8a4b45;background:#f7e4e1}"
            "section.slide{border:1px solid #d8d6d0;padding:16px 20px;margin:0 0 14px;aspect-ratio:16/9;overflow:hidden}")


def html_page(body: str, title: str = "") -> str:
    from src.chat_export import escape_html
    return (f"<!doctype html><html><head><meta charset=\"utf-8\"><title>{escape_html(title)}</title>"
            f"<meta name=\"viewport\" content=\"width=device-width\"><style>{_css()}</style></head><body>{body}</body></html>")


def rendered(text: str, language: str, title: str = "") -> str:
    """The piece as a page to look at. HTML pieces are shown as they are (inside a sandboxed frame by whoever shows them)."""
    from src.chat_export import blocks_to_html, escape_html, markdown_to_blocks
    lang = (language or "markdown").lower()
    if lang == "html" and re.search(r"<(?:!doctype|html|body)\b", text, re.I):
        return text
    if lang == "deck":
        slides = re.split(r"^(?=##? )", text, flags=re.M)
        return html_page("".join(f"<section class=\"slide\">{blocks_to_html(markdown_to_blocks(s))}</section>" for s in slides if s.strip()), title)
    if lang in ("markdown", ""):
        body = blocks_to_html(markdown_to_blocks(text))
        if NEW in body:             # what was written, on its own background
            body = re.sub(rf"<(p|li|h[1-6])>{NEW}", r'<\1 class="new">', body)
            body = re.sub(rf"{NEW}([^<{NEW}{END}]*){END}", r"<mark>\1</mark>", body).replace(NEW, "").replace(END, "")
        return html_page(body, title)
    if lang == "csv":
        rows = [r for r in csv.reader(io.StringIO(text)) if r][:200]
        cells = "".join("<tr>" + "".join(f"<{'th' if i == 0 else 'td'}>{escape_html(c)}</{'th' if i == 0 else 'td'}>" for c in r) + "</tr>"
                        for i, r in enumerate(rows))
        return html_page(f"<table>{cells}</table>", title)
    return html_page(f"<pre><code>{escape_html(text)}</code></pre>", title)


async def look(page: str, image: str) -> Dict[str, Any]:
    """Open the page in a browser, make sure something is drawn and nothing runs off the side, and keep a picture of it."""
    try:
        from src.ui_smoke import playwright_available
        if not playwright_available():
            raise ImportError
        from playwright.async_api import async_playwright
    except Exception:  # noqa: BLE001
        return row("looks", None, "no se pudo mirar: falta el navegador", "it could not be looked at: there is no browser")
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                context = await browser.new_context(viewport={"width": 824, "height": 900}, offline=True, java_script_enabled=True)
                view = await context.new_page()
                errors: List[str] = []
                view.on("pageerror", lambda e: errors.append(str(e)[:200]))
                await view.set_content(page, wait_until="load", timeout=20_000)
                seen = await view.evaluate(
                    "() => ({w: document.documentElement.scrollWidth - document.documentElement.clientWidth,"
                    " h: document.body ? document.body.scrollHeight : 0, t: (document.body ? document.body.innerText : '').trim().length,"
                    " m: document.querySelectorAll('svg,img,canvas').length})")
                await view.screenshot(path=image, clip={"x": 0, "y": 0, "width": 824, "height": min(1100, max(200, seen["h"]))}, full_page=True)
            finally:
                await browser.close()
    except Exception as exc:  # noqa: BLE001 - a broken browser is not a broken piece
        logger.warning("night: could not render a piece: %s", exc)
        return row("looks", None, "no se pudo mirar en el navegador", "it could not be looked at in the browser", str(exc)[:200])
    if not seen["t"] and not seen["m"]:
        return row("looks", False, "la página sale en blanco", "the page is blank")
    if errors:
        return row("looks", False, "la página da errores", "the page raises errors", errors[:3])
    if seen["w"] > 4:
        return row("looks", False, "algo se sale por el lado", "something runs off the side", f"{seen['w']} px")
    return row("looks", os.path.exists(image), "mirado en el navegador", "looked at in the browser")
