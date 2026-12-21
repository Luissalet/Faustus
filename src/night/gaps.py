"""Where a text is visibly unfinished: placeholders, headings with nothing under them, open boxes, a cut ending.

Each gap is a stretch of the text (`start`, `end`), so the piece can fill exactly that stretch and leave every other
character as it was, and the check afterwards is the same search over the result.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List

_VERBS = (r"pendiente|por escribir|por completar|por hacer|por definir|completar|rellenar|falta|insertar|añadir|escribir|"
          r"to do|todo|tbd|insert|fill in|complete|to be written|write|placeholder")
_PLACEHOLDER = re.compile(
    r"(?<![\w/])(?:TODO|TBD|FIXME|XXX|PENDIENTE|POR (?:ESCRIBIR|HACER|COMPLETAR|DEFINIR)|"
    r"TO BE (?:WRITTEN|COMPLETED|DONE|DEFINED))(?!\w)[^\n]{0,200}"
    r"|(?i:[\[<{] *(?:" + _VERBS + r")\b[^\])>}\n]{0,160}[\])>}](?!\())"
    r"|(?i:\( *(?:pendiente|por escribir|por completar|por definir|todo:|tbd)\b[^)\n]{0,160}\))"
    r"|^[ \t]*[\[(]?(?:\.{3}|…)[\])]?[ \t]*$"
    r"|(?i:lorem ipsum[^\n]*)", re.M)
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", re.M)
_BOX = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+\[ \][ \t]+(.+)$", re.M)
_FENCE = re.compile(r"^(```|~~~).*?^\1[ \t]*$", re.M | re.S)
_END_OK = re.compile(r"[.!?…:;)\]»”\"'`*_|>\-–—0-9]$")


@dataclass
class Gap:
    kind: str           # placeholder | empty_section | open_box | cut_ending
    start: int
    end: int
    text: str
    where: str = ""     # the heading it is under

    def to_dict(self) -> dict:
        return {"kind": self.kind, "text": self.text, "where": self.where}


def _heading_at(headings, pos: int) -> str:
    found = ""
    for start, _end, _level, title in headings:
        if start > pos:
            break
        found = title
    return found


def headings(text: str) -> list:
    fences = [(m.start(), m.end()) for m in _FENCE.finditer(text)]
    return [(m.start(), m.end(), len(m.group(1)), m.group(2).strip()) for m in _HEADING.finditer(text)
            if not any(a <= m.start() < b for a, b in fences)]


def find(text: str, language: str = "markdown") -> List[Gap]:
    """The gaps of a text in reading order. Only placeholders are looked for in code and data."""
    text = text or ""
    if not text.strip():
        return []
    prose = (language or "markdown").lower() in ("markdown", "text", "plain", "html", "")
    heads = headings(text) if prose else []
    out: List[Gap] = []
    for m in _PLACEHOLDER.finditer(text):
        out.append(Gap("placeholder", m.start(), m.end(), m.group(0).strip()[:200], _heading_at(heads, m.start())))
    if prose:
        for i, (start, end, level, title) in enumerate(heads):
            nxt = heads[i + 1] if i + 1 < len(heads) else None
            body_end = nxt[0] if nxt else len(text)
            if text[end:body_end].strip():
                continue
            if nxt and nxt[2] > level:          # a section made of subsections is not empty
                continue
            out.append(Gap("empty_section", end, body_end, title, title))
        boxes = [m for m in _BOX.finditer(text)]
        for m in boxes:
            out.append(Gap("open_box", m.start(), m.end(), m.group(1).strip()[:200], _heading_at(heads, m.start())))
        tail = text.rstrip()
        last = tail.rsplit("\n", 1)[-1].strip()
        if len(tail) > 400 and len(last.split()) > 6 and not last.startswith(("#", "|", "-", "*", ">")) and not _END_OK.search(last):
            out.append(Gap("cut_ending", len(tail) - len(last), len(tail), last[-200:], _heading_at(heads, len(tail))))
    out.sort(key=lambda g: g.start)
    kept: List[Gap] = []
    for gap in out:
        if kept and gap.start < kept[-1].end:       # a placeholder inside an open box is one gap
            continue
        kept.append(gap)
    return kept


def describe(gaps: List[Gap], lang: str = "es") -> str:
    """One line a person reads: «secciones «Presupuesto» y «Riesgos» sin escribir; 2 huecos marcados»."""
    es = lang != "en"
    empty = [g.text for g in gaps if g.kind == "empty_section"]
    marks = [g for g in gaps if g.kind == "placeholder"]
    boxes = [g for g in gaps if g.kind == "open_box"]
    parts = []
    if empty:
        names = ", ".join(f"«{t}»" for t in empty[:4])
        parts.append((f"sin escribir: {names}" if es else f"not written yet: {names}"))
    if marks:
        parts.append((f"{len(marks)} {'hueco marcado' if len(marks) == 1 else 'huecos marcados'}" if es
                      else f"{len(marks)} marked {'gap' if len(marks) == 1 else 'gaps'}"))
    if boxes:
        parts.append((f"{len(boxes)} {'tarea abierta' if len(boxes) == 1 else 'tareas abiertas'}" if es
                      else f"{len(boxes)} open {'item' if len(boxes) == 1 else 'items'}"))
    if any(g.kind == "cut_ending" for g in gaps):
        parts.append("la última frase está cortada" if es else "the last sentence is cut short")
    return "; ".join(parts)
