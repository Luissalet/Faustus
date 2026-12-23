"""Does this text read as if a machine had written it? Every tell with its place, why, and a fix when it is mechanical.

Spanish and English, no model, a few milliseconds. The rules are data (``_data/prose.json``, written by
``scripts/build_prose_data.py``) and the Node twin ``js/hoard-commons/prose.js`` reads the same ones; both are checked against
``tests/vectors/prose.json``::

    from hoard_link import fam_prose
    seen = fam_prose.check(text, genre="mail")        # {"verdict", "score", "words", "counts", "findings": [...]}
    fam_prose.fix(text, seen)["text"]                 # only the mechanical, safe ones
    fam_prose.advice(seen)                            # what to tell whoever writes it again
    fam_prose.polish(text, again, genre="mail")       # check, ask again at most twice, keep the best

Genres: ``novel mail report essay diary ui docs general``, and ``line`` and ``gesture`` for one line of dialogue or one
gesture of a scene. What is wrong in a report may be right in a novel, so each rule has a grade per genre:

* ``fault``: nobody defends it there; ``check``: look at it; ``note``: only matters when it piles up (then it is a ``check``).

A finding is ``{id, group, grade, weight, start, end, line, quote, why, hint, fix?}``; ``fix`` is ``{start, end, text}`` and is
only there when applying it needs no judgement. The verdict (``clean``, ``mixed`` or ``machine``) weighs everything against what
real writers do in that genre and stays ``short`` under sixty words. What somebody else says, between quotation marks, is not
judged outside fiction.

On the command line::

    python -m hoard_link.fam_prose chapter.md --genre novel [--lang es] [--json] [--fix] [--min check] [--advice]
"""

from __future__ import annotations

import bisect
import json
import math
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

__all__ = ["check", "fix", "advice", "as_text", "polish", "rules", "genre_of", "language", "GENRES", "GRADES"]

GENRES = ("novel", "mail", "report", "essay", "diary", "ui", "docs", "general")
GRADES = ("note", "check", "fault")
_ALIASES = {
    "novela": "novel", "fiction": "novel", "ficcion": "novel", "ficción": "novel", "relato": "novel", "cuento": "novel", "story": "novel", "scene": "novel", "escena": "novel",
    "correo": "mail", "email": "mail", "carta": "mail", "letter": "mail", "message": "mail", "mensaje": "mail", "informe": "report", "trabajo": "report", "work": "report",
    "articulo": "essay", "artículo": "essay", "ensayo": "essay", "blog": "essay", "post": "essay", "article": "essay", "opinion": "essay", "diario": "diary", "viaje": "diary", "journal": "diary",
    "interfaz": "ui", "interface": "ui", "readme": "docs", "doc": "docs", "documentacion": "docs", "documentación": "docs", "documentation": "docs", "texto": "general", "text": "general",
}
_LETTER = {"F": 2, "C": 1, "N": 0}
_FACTOR = (0.25, 1.0, 2.0)
#: What good writers do too: it lowers or raises the score, but no text is called a machine's for these alone.
#: What only an assistant or its tool leaves in a text: one is enough.
_PROOF = frozenset(("chat-answer", "chat-trace"))
_COMMON = frozenset(("triad", "triad-beat", "adverb", "adverbs", "connector", "anaphora", "even", "punchline", "dash", "wordy", "usage", "contrast-only", "contrast-tail", "announce-soft", "gerund-soft",
                     "synonyms", "said", "open-mark", "calque-caps", "calque-comma", "title-colon", "dot-join", "bold", "bold-lead", "heads", "emoji", "ui-hype"))
_lock = threading.Lock()
_data: Optional[dict[str, Any]] = None
_compiled: dict[tuple[str, bool], re.Pattern[str]] = {}

WORD = re.compile(r"[^\W_]+(?:['’\-][^\W_]+)*")
_END = re.compile(r"[.!?…]+[\"'”’»)\]]*(?=\s|$)")
_SHORT = frozenset(("sr sra srta sres dr dra d dña prof profa ing lic ej pág págs p pp núm nº n.º art cap fig vol ed ee uu aa vv av avda tel ud uds vd vds st mr mrs ms vs e.g i.e inc ltd co jr "
                    "gen col sgt capt rev hon approx dept est no nos").split())
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u26FF\u2705\u2728\u274C\u274E\u2753-\u2757\u2764\u2B50\u2B55\u231A\u231B\u23E9-\u23F3]\uFE0F?")
_MARKUP = re.compile(
    r"(?P<fence>^[ \t]*(?:```|~~~)[^\n]*\n[\s\S]*?(?:^[ \t]*(?:```|~~~)[ \t]*$|\Z))|(?P<comment><!--[\s\S]*?-->)|(?P<image>!\[[^\]\n]*\]\([^)\n]*\))|"
    r"(?P<link>\[(?P<label>[^\]\n]+)\]\([^)\n]*\))|(?P<code>`[^`\n]+`)|(?P<url>https?://[^\s)>\]]+)|(?P<tag></?[a-zA-Z][^<>\n]{0,300}>)|"
    r"(?P<mark>\*\*\*|\*\*|__|~~|(?<![\w*])\*(?=[^\s*])|(?<=[^\s*])\*(?![\w*])|(?<!\w)_(?=[^\s_])|(?<=[^\s_])_(?!\w))", re.M)
_HEAD = re.compile(r"\s{0,3}#{1,6}\s+")
_RULE = re.compile(r"\s*(?:[-*_=]\s*){3,}$")
_ITEM = re.compile(r"\s*(?:[-*+•‣▪]|\d{1,3}[.)])\s+")
_SPEAK = re.compile(r"\s*(?:[—―–]|--)\s?(?=[^\s-])")
_HYPHEN = re.compile(r"\s*-\s?(?=[¿¡«\"“A-ZÁÉÍÓÚÜÑ])")
_ES = frozenset("el la los las de del que y en un una por con para no se su lo como más pero es al le ya o este sí porque esta entre cuando muy sin sobre también me hasta hay donde quien desde todo nos".split())
_EN = frozenset("the of and to in a is that for it as was with be by on not he his but at are this have from or had an they which you were her she there been their has will would what i my".split())
_CAPS = re.compile(r"[A-ZÁÉÍÓÚÜÑ]")


def _load() -> dict[str, Any]:
    global _data
    if _data is None:
        with _lock:
            if _data is None:
                loaded = json.loads((Path(__file__).with_name("_data") / "prose.json").read_text(encoding="utf-8"))
                loaded["by_id"] = {r["id"]: r for r in loaded["rules"]}
                loaded["words"] = {lang: {k: frozenset(v) for k, v in s.items() if k != "synonyms"} for lang, s in loaded["sets"].items()}
                _data = loaded
    return _data


def rules() -> list[dict[str, Any]]:
    """Every rule: ``{id, group, grades: {genre: grade}, why, hint}``."""
    data = _load()
    return [{"id": r["id"], "group": r["group"], "why": r["why"], "hint": r["hint"],
             "grades": {g: GRADES[_LETTER[c]] for g, c in zip(data["genres"], r["grades"]) if c != "-"}} for r in data["rules"]]


def genre_of(name: Any) -> str:
    """The genre a name means («novela», «email», «README»…); ``general`` when it is none of them."""
    key = str(name or "").strip().lower()
    key = _ALIASES.get(key, key)
    return key if key in GENRES or key in ("line", "gesture") else "general"


def language(text: str) -> str:
    """``es`` or ``en``, by its smallest words."""
    words = [w.lower() for w in WORD.findall(text[:6000])]
    es, en = sum(w in _ES for w in words), sum(w in _EN for w in words)
    if es == en:
        return "es" if re.search(r"[ñ¿¡áéíóú]", text[:6000]) or not en else "en"
    return "es" if es > en else "en"


# ---------------------------------------------------------------------------------------------------------- reading the text
def _lower(text: str) -> str:
    low = text.lower()
    return low if len(low) == len(text) else "".join(c.lower() if len(c.lower()) == 1 else c for c in text)


class _View:
    """The text without its markup (``clean``, with the way back in ``at``), cut into blocks and sentences."""

    def __init__(self, text: str, lang: str, genre: str) -> None:
        self.text, self.lang, self.genre = text, lang, genre
        chars: list[str] = []
        at: list[int] = []
        last = 0

        def keep(a: int, b: int) -> None:
            chars.append(text[a:b])
            at.extend(range(a, b))
        self.bold: list[tuple[int, int]] = []
        opened: Optional[int] = None
        front = re.match(r"---[ \t]*\n[\s\S]{0,4000}?\n---[ \t]*(?:\n|$)", text)
        if front and re.search(r"^\w[\w -]*:", front.group(0), re.M):
            last = front.end()
        for m in _MARKUP.finditer(text, last):
            keep(last, m.start())
            last = m.end()
            kind = m.lastgroup if m.lastgroup != "label" else "link"
            if kind == "link":
                keep(m.start("label"), m.end("label"))
            elif kind in ("code", "url"):
                chars.append("x")
                at.append(m.start())
            elif kind == "fence":
                chars.append("\n")
                at.append(m.start())
            elif kind == "mark" and m.group() in ("**", "__", "***"):
                if opened is None:
                    opened = m.start()
                else:
                    if "\n" not in text[opened:m.start()]:
                        self.bold.append((opened, m.end()))
                        opened = None
                    else:
                        opened = m.start()
        keep(last, len(text))
        at.append(len(text))
        self.at = at
        clean = "".join(chars)
        lines: list[tuple[int, int]] = []
        start = 0
        for piece in clean.split("\n"):
            lines.append((start, start + len(piece)))
            start += len(piece) + 1
        filled = [b - a for a, b in lines if clean[a:b].strip()]
        inner = [n for n in filled if n >= 50]
        wrapped = (len(filled) >= 6 and len(filled) < len(lines) - 1 and len(inner) >= 0.55 * len(filled) and max(filled) <= 100
                   and sum(1 for a, b in lines if b - a >= 50 and clean[a:b].rstrip()[-1:] not in ".!?…:»”\"") >= 0.5 * len(inner))
        blocks: list[dict[str, Any]] = []
        joins: list[int] = []
        current: Optional[dict[str, Any]] = None
        fiction = genre in ("novel", "diary")
        for a, b in lines:
            line = clean[a:b]
            if not line.strip():
                current = None
                continue
            if _RULE.match(line) or line.lstrip().startswith("|"):
                current = None
                continue
            m = _HEAD.match(line)
            if m:
                blocks.append({"kind": "head", "start": a + m.end(), "end": b, "level": line.count("#", 0, m.end())})
                current = None
                continue
            kind, skip = "body", len(line) - len(line.lstrip())
            speak = _SPEAK.match(line) or (_HYPHEN.match(line) if fiction else None)
            m = _ITEM.match(line)
            if speak and (fiction or line.lstrip()[0] in "—―" or line.lstrip().startswith("--")):
                kind, skip = "speech", speak.end()
            elif m:
                kind, skip = "item", m.end()
            elif line.lstrip().startswith(">"):
                kind, skip = "quote", re.match(r"\s*>+\s?", line).end()       # type: ignore[union-attr]
            if current is not None and wrapped and kind == "body":
                joins.append(a - 1)
                current["end"] = b
                continue
            current = {"kind": kind, "start": a + min(skip, len(line)), "end": b, "line": a}
            blocks.append(current)
        if joins:
            pieces = list(clean)
            for i in joins:
                pieces[i] = " "
            clean = "".join(pieces)
        self.clean, self.blocks, self.wrapped = clean, blocks, wrapped
        self.low = _lower(clean)
        self.words = 0
        self.sentences: list[dict[str, Any]] = []
        for n, block in enumerate(blocks):
            block["words"] = sum(1 for _ in WORD.finditer(clean, block["start"], block["end"]))
            self.words += block["words"]
            block["first"] = len(self.sentences)
            if block["kind"] != "head":
                self._split(block, n)
            block["last"] = len(self.sentences)
        self.speech = self._speech() if fiction else []
        self._talks = [a for a, _ in self.speech]
        self.quoted = [] if fiction else [(m.start(), m.end()) for m in re.finditer(r"«[^«»\n]{2,600}»|“[^“”\n]{2,600}”|(?<!\w)\"[^\"\n]{2,600}\"(?!\w)", clean)]

    def _split(self, block: dict[str, Any], n: int) -> None:
        clean, start, end = self.clean, block["start"], block["end"]
        for m in _END.finditer(clean, start, end):
            stop = m.end()
            after = clean[stop:end].lstrip()
            if after and (after[0].islower() or after[0] in ",;:"):
                continue
            if m.group()[0] == "." and len(m.group()) == 1 and after:
                head = re.search(r"([^\s(«“\"¿¡—]+)$", clean[start:m.start()])
                word = head.group(1) if head else ""
                if word.lower() in _SHORT or (len(word) == 1 and word.isupper()) or re.fullmatch(r"(?:\w\.)+\w", word):
                    continue
            self._sentence(start, stop, n)
            start = stop
        self._sentence(start, end, n)

    def _sentence(self, a: int, b: int, n: int) -> None:
        clean = self.clean
        while a < b and clean[a].isspace():
            a += 1
        while b > a and clean[b - 1].isspace():
            b -= 1
        words = [m.group() for m in WORD.finditer(clean, a, b)]
        if words:
            self.sentences.append({"start": a, "end": b, "words": len(words), "block": n, "first": words[0].lower(), "kind": self.blocks[n]["kind"]})

    def _speech(self) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        for block in self.blocks:
            a, b = block["start"], block["end"]
            if block["kind"] == "speech":
                opening = self.clean[block["line"]:block["start"]]
                mark = r"[—―–]" if re.search(r"[—―–]", opening) else r"--" if "--" in opening else r"(?<=\s)-(?=[^\s-])|(?<=[^\s-])-(?=[\s.,;:!?])"
                talking, last = True, a
                for m in re.finditer(mark, self.clean[a:b]):
                    if talking:
                        spans.append((last, a + m.start()))
                    talking, last = not talking, a + m.end()
                if talking:
                    spans.append((last, b))
                continue
            for m in re.finditer(r"[“\"«]([^“”\"«»\n]{1,1600})[”\"»]|(?<!\w)‘([^‘\n]{2,1600}?)’(?!\w)", self.clean[a:b]):
                said = (m.group(1) or m.group(2) or "").strip()
                if said and (said[-1] in ".,!?…—-" or (_CAPS.match(said) and " " in said)):
                    spans.append((a + m.start(), a + m.end()))
        return spans

    def spoken(self, a: int, b: int) -> bool:
        middle = (a + b) // 2
        i = bisect.bisect_right(self._talks, middle) - 1
        return i >= 0 and middle < self.speech[i][1]

    def beside(self, a: int, b: int) -> bool:
        """Words of the narrator's that go with a line of dialogue, before it or after it, in the same sentence."""
        i = bisect.bisect_right(self._talks, a) - 1
        gaps = ([self.clean[self.speech[i][1]:a]] if i >= 0 else []) + ([self.clean[b:self.speech[i + 1][0]]] if i + 1 < len(self.speech) else [])
        return not self.spoken(a, b) and any(len(gap) <= 60 and not re.search(r"[.!?;\n]", gap) for gap in gaps)

    def told(self, sentence: dict[str, Any]) -> bool:
        """A sentence of the narrator's: in no line of dialogue."""
        return sentence["kind"] in ("body", "quote") and not self.spoken(sentence["start"], sentence["end"])

    def back(self, a: int, b: int) -> tuple[int, int]:
        """The place in the original text of ``clean[a:b]``."""
        return self.at[a], self.at[b - 1] + 1 if b > a else self.at[a]


# --------------------------------------------------------------------------------------------------------------- the detectors
def _pattern(source: str, cs: bool) -> re.Pattern[str]:
    found = _compiled.get((source, cs))
    if found is None:
        found = _compiled[(source, cs)] = re.compile(source)
    return found


class _Reader:
    def __init__(self, view: _View, genre: str) -> None:
        data = _load()
        self.view, self.data, self.genre, self.lang = view, data, genre, view.lang
        self.column = data["genres"].index(genre)
        self.words = data["words"][view.lang]
        self.found: list[dict[str, Any]] = []
        self.firsts = [b["start"] for b in view.blocks]
        self.last_block = next((b for b in reversed(view.blocks) if b["kind"] != "head"), None)

    def grade(self, rule: dict[str, Any]) -> int:
        return _LETTER.get(rule["grades"][self.column], -1)

    def add(self, id: str, a: int, b: int, *, why: Any = None, fix: Any = None, grade: Optional[int] = None, raw: bool = False, hint: Any = None) -> None:
        """``fix`` is a text for ``[a, b)`` or ``(start, end, text)``, all of it in ``clean``; ``raw`` places are already in the original."""
        rule = self.data["by_id"][id]
        level = self.grade(rule)
        if level < 0:
            return
        if not raw:
            if any(s < a and b < e for s, e in self.view.quoted) and rule["group"] not in ("chat", "typography"):
                return
            where = rule.get("where")
            if where and self.view.speech and self.view.spoken(a, b) == (where == "narration"):
                return
        start, end = (a, b) if raw else self.view.back(a, b)
        item: dict[str, Any] = {"id": id, "group": rule["group"], "grade": level if grade is None else grade, "weight": rule["weight"], "start": start, "end": end, "why": why or rule["why"]}
        if hint:
            item["hint"] = hint
        if fix is not None:
            fa, fb, text = fix if isinstance(fix, tuple) else (a, b, fix)
            if not raw:
                fa, fb = self.view.back(fa, fb)
            item["fix"] = {"start": fa, "end": fb, "text": text}
        self.found.append(item)

    # -- patterns ------------------------------------------------------------------------------------------------------------
    def patterns(self) -> None:
        view = self.view
        raw_low: Optional[str] = None
        for rule in self.data["rules"]:
            if self.grade(rule) < 0:
                continue
            for item in rule[self.lang]:
                if item.get("raw"):
                    raw_low = raw_low if raw_low is not None else _lower(view.text)
                    base = raw_low
                else:
                    base = view.clean if item.get("cs") else view.low
                known = item.get("a")
                if known and not any(k in base for k in known):
                    continue
                at = item.get("at") or rule.get("at")
                for m in _pattern(item["p"], bool(item.get("cs"))).finditer(base):
                    a, b = m.span("x") if "x" in m.re.groupindex and m.group("x") else m.span()
                    while b > a and base[b - 1].isspace() and item.get("fix") is None:
                        b -= 1
                    if b <= a:
                        continue
                    if not item.get("raw") and item.get("fix") is None and not self.in_one_block(a, b):
                        continue                                           # words of two paragraphs are not one turn
                    if item.get("raw"):
                        self.add(rule["id"], a, b, raw=True, fix="")
                        continue
                    if at and not self.placed(at, a, b):
                        continue
                    text = item.get("fix")
                    if text is not None:
                        text = self.replacement(text, m, a, b)
                    self.add(rule["id"], a, b, fix=text, hint=item.get("hint"))

    def in_one_block(self, a: int, b: int) -> bool:
        blocks = self.view.blocks
        i = bisect.bisect_right(blocks, a, key=lambda x: x["start"]) - 1
        return i < 0 or a >= blocks[i]["end"] or b <= blocks[i]["end"]

    def placed(self, at: str, a: int, b: int) -> bool:
        view = self.view
        if at in ("doc", "block", "whole"):
            block = next((x for x in view.blocks if x["start"] <= a < x["end"]), None)
            if block is None or view.clean[block["start"]:a].strip(" «“\"¡¿—"):
                return False
            if at == "whole":
                return not view.clean[b:block["end"]].strip(" .!…")
            return at == "block" or block is view.blocks[0] or (len(view.blocks) > 1 and block is view.blocks[1] and view.blocks[0]["kind"] == "head")
        if at == "sent":
            return any(s["start"] <= a and not view.clean[s["start"]:a].strip(" «“\"¡¿—―–-") for s in view.sentences if s["start"] <= a < s["end"])
        if at == "tail":
            return any(s["end"] - 1 <= b <= s["end"] + 1 for s in view.sentences)
        last = self.last_block
        if last is None or len(view.blocks) < 2 and at == "lastblock":
            return False
        if at == "lastblock":
            return last["start"] <= a and not view.clean[last["start"]:a].strip(" «“\"¡¿—")
        ends = [x for x in view.blocks if x["kind"] != "head"][-2:]
        return a >= ends[0]["start"] and (b >= last["start"] or last["words"] < 25) and (len(view.blocks) > 1 or a > last["start"])

    def replacement(self, template: str, m: re.Match[str], a: int, b: int) -> Any:
        clean = self.view.clean
        if template == "":                             # the sentence goes: with the space after it, and the next one takes its capital
            return (a, b, "")

        def group(g: re.Match[str]) -> str:
            name = g.group(1)
            s, e = m.span(name if name in m.re.groupindex else int(name)) if name in m.re.groupindex or name.isdigit() else (-1, -1)
            return clean[s:e] if s >= 0 else ""
        text = re.sub(r"\$(\w)", group, template)
        return text[:1].upper() + text[1:] if clean[a:a + 1].isupper() and text[:1].islower() else text

    # -- the page ------------------------------------------------------------------------------------------------------------
    def typography(self) -> None:
        view, clean = self.view, self.view.clean
        es = self.lang == "es"
        for block in view.blocks:
            if block["kind"] == "speech":
                continue
            a, b = block["start"], block["end"]
            text = clean[a:b]
            if "—" not in text and " – " not in text and " -- " not in text:
                continue
            loose = [m.span() for m in re.finditer(r"\s(?:—|–|--)\s", text)]
            tight = [m.span() for m in re.finditer(r"(?<=\w)—(?=\w)", text)]
            used: list[tuple[int, int]] = []
            if es:
                for i, (s, e) in enumerate(loose):
                    if any(s < u and s >= v for v, u in used):
                        continue
                    pair = loose[i + 1] if i + 1 < len(loose) and not re.search(r"[.!?…:]\s", text[e:loose[i + 1][0]]) and loose[i + 1][0] - e <= 160 else None
                    if pair:
                        inner = text[e:pair[0]].strip()
                        self.add("dash", a + s + 1, a + pair[1] - 1, fix=(a + s, a + pair[1], f", {inner}, " if "," not in inner else f" ({inner}) "))
                        used.append((s, pair[1]))
                    else:
                        self.add("dash", a + s + 1, a + e - 1)
                for s, e in tight:
                    self.add("dash", a + s, a + e)
            for m in re.finditer(r"(?<=\s)—(?=\S)[^—\n]{2,200}(?<=\S)—(?=[\s.,;:)]|$)", text) if es else []:
                self.add("dash", a + m.start(), a + m.end(), grade=0)
            if not es:
                for s, e in sorted(loose + tight + [m.span() for m in re.finditer(r"(?<=\w)—(?=[\"“”\s])|(?<=\s)—(?=\w)", text)]):
                    self.add("dash", a + s + (1 if text[s].isspace() else 0), a + e - (1 if text[e - 1].isspace() else 0), grade=0)
        for m in _EMOJI.finditer(view.text):
            stop = m.end() + (1 if view.text[m.end():m.end() + 1] == " " else 0)
            self.add("emoji", m.start(), stop, raw=True, fix="")
        lead = [(x, y) for x, y in view.bold if re.match(r"\s*(?:[-*+•]|\d{1,3}[.)])?\s*$", view.text[view.text.rfind("\n", 0, x) + 1:x])
                and (view.text[y - 3:y - 2] == ":" or view.text[y:y + 1] in ":." or view.text[y:y + 3] in (" — ", " – ", " - "))]
        if len(lead) >= 3:
            for x, y in lead:
                self.add("bold-lead", x, y, raw=True)
        loud = [s for s in view.bold if s not in lead] if len(lead) >= 3 else view.bold
        if loud and (self.genre in ("novel", "diary") or (len(loud) >= 3 and view.words / len(loud) < 120)):
            for x, y in loud:
                self.add("bold", x, y, raw=True, fix=view.text[x:y].strip("*_"))
        heads = [b for b in view.blocks if b["kind"] == "head"]
        if len(heads) >= 3 and view.words / len(heads) < 90:
            self.add("heads", heads[0]["start"], heads[0]["end"], why={"es": f"{len(heads)} títulos para {view.words} palabras.", "en": f"{len(heads)} headings for {view.words} words."})
        titles = heads + [b for b in view.blocks[:1] if b["kind"] == "body" and b["words"] <= 14 and clean[b["start"]:b["end"]].rstrip()[-1:] not in ".!?…:,;"]
        for b in titles:
            text = clean[b["start"]:b["end"]].strip()
            if re.fullmatch(r"[^:\n]{3,48}: [^:\n]{8,}", text) and not re.match(r"\w+ \d", text):
                self.add("title-colon", b["start"], b["end"], grade=min(1, max(0, self.grade(self.data["by_id"]["title-colon"]))))
            if es:
                self.title_case(b)
        if es:
            for s in view.sentences:
                text = clean[s["start"]:s["end"]]
                tail = text.rstrip("\"'”’»)] ")
                for closing, opening in (("?", "¿"), ("!", "¡")):
                    if tail.endswith(closing) and opening not in text and s["words"] <= 40:
                        self.add("open-mark", s["start"], s["end"], fix=(s["start"], s["start"], opening) if s["words"] <= 14 and "," not in text and "—" not in text and text[0].isalpha() else None)

    def title_case(self, block: dict[str, Any]) -> None:
        clean, a, b = self.view.clean, block["start"], block["end"]
        if "|" in clean[a:b] or " - " in clean[a:b]:            # the title of a web page: its site is in it
            return
        words = [m for m in WORD.finditer(clean, a, b)][1:]
        long = [m for m in words if len(m.group()) > 3 and not m.group().isupper() and m.group()[0].isalpha()]
        caps = [m for m in long if m.group()[0].isupper()]
        if len(caps) < 2 or len(caps) < 0.7 * len(long):
            return
        rest = self.view.clean[:a] + " " + self.view.clean[b:]
        common = [m for m in caps if re.search(r"(?<!\w)" + re.escape(m.group().lower()) + r"(?!\w)", rest)]
        if len(caps) >= 3 or common:
            text = clean[a:b]
            for m in words:
                if m.group()[0].isupper() and not m.group().isupper():
                    text = text[:m.start() - a] + m.group()[0].lower() + text[m.start() - a + 1:]
            self.add("calque-caps", a, b, fix=text if len(common) == len(caps) else None)

    # -- shape and rhythm ----------------------------------------------------------------------------------------------------
    def shape(self) -> None:
        view, low, es = self.view, self.view.low, self.lang == "es"
        both = r"(?:y|e|o|u|ni)" if es else r"(?:and|or|nor)"
        w = r"[^\W\d_]+(?:['’\-][^\W\d_]+)*"
        triad = _pattern(rf"(?P<a>{w}(?: {w}){{0,2}}), (?P<b>{w}(?: {w}){{0,1}}),? {both} (?P<c>{w}(?: {w}){{0,2}})(?=\s*(?:[.,;:!?…)»”\"]|—|$))", False)
        for s in view.sentences:
            line = low[s["start"]:s["end"]]
            if "," in line:
                for m in triad.finditer(line):
                    size = m.group("b").count(" ") + 1
                    head = m.group("a").split(" ")
                    if len(head) < size or m.group("c").count(" ") + 1 > size + 1:
                        continue
                    a = s["start"] + m.start("a") + len(" ".join(head[:-size])) + (1 if len(head) > size else 0)
                    before = low[max(s["start"], a - 2):a]
                    if before == ", ":
                        continue
                    names = [view.clean[s["start"] + m.start(g)] for g in ("b", "c")]
                    if any(n.isupper() for n in names):
                        continue
                    self.add("triad", a, s["start"] + m.end("c"))
        run: list[dict[str, Any]] = []
        for i, s in enumerate(view.sentences + [None]):               # type: ignore[list-item]
            beat = s is not None and view.told(s) and s["words"] <= 4 and re.search(r"[^\W_]\.$", view.clean[s["start"]:s["end"]]) is not None
            if beat and (not run or run[-1]["block"] == s["block"]):
                run.append(s)
                continue
            if len(run) >= 3:
                self.add("triad-beat", run[0]["start"], run[-1]["end"])
            run = [s] if beat else []
        self.adverbs()
        self.rhythm()
        self.synonyms()

    def adverbs(self) -> None:
        view, es = self.view, self.lang == "es"
        found = [(m.start(), m.end()) for m in _pattern(r"(?<!\w)[^\W\d_]{3,}mente(?!\w)" if es else r"(?<!\w)[^\W\d_]{3,}ly(?!\w)", False).finditer(view.low)
                 if m.group() not in self.words["mente"]]
        i = 0
        while i < len(found):
            j = i
            while j + 1 < len(found) and found[j + 1][0] - found[j][1] <= 60 and not re.search(r"[.!?…;:\n]", view.clean[found[j][1]:found[j + 1][0]]):
                j += 1
            if j > i and (es or j > i + 1 or found[i + 1][0] - found[i][1] <= 12):
                self.add("adverbs", found[i][0], found[j][1])
            else:
                for a, b in found[i:j + 1]:
                    self.add("adverb", a, b)
            i = j + 1

    def rhythm(self) -> None:
        view = self.view
        told = [s for s in view.sentences if view.told(s)]
        best: Optional[tuple[int, int]] = None
        i = 0
        while i < len(told):
            low = high = told[i]["words"]
            j = i
            while j + 1 < len(told) and told[j + 1]["words"] >= 7 and told[j + 1]["block"] - told[j]["block"] <= 1:
                n = told[j + 1]["words"]
                if max(high, n) - min(low, n) > max(3, 0.25 * (low + high) / 2):
                    break
                low, high, j = min(low, n), max(high, n), j + 1
            if low >= 7 and j - i + 1 >= 5 and (best is None or j - i > best[1] - best[0]):
                best = (i, j)
            i = max(i + 1, j)
        if best:
            part = [s["words"] for s in told[best[0]:best[1] + 1]]
            n = len(part)
            self.add("even", told[best[0]]["start"], told[best[1]]["end"], why={"es": f"{n} frases seguidas de entre {min(part)} y {max(part)} palabras.", "en": f"{n} sentences in a row of {min(part)} to {max(part)} words."})
        i = 0
        stop = self.words["stop"]
        while i < len(told):
            j = i
            while j + 1 < len(told) and told[j + 1]["first"] == told[i]["first"] and told[j + 1]["block"] - told[j]["block"] <= 1:
                j += 1
            if j - i + 1 >= (4 if told[i]["first"] in stop else 3):
                word = view.clean[told[i]["start"]:told[i]["end"]].split()[0].strip("«“\"¿¡")
                self.add("anaphora", told[i]["start"], told[j]["end"], why={"es": f"{j - i + 1} frases seguidas empiezan por «{word}».", "en": f"{j - i + 1} sentences in a row start with “{word}”."})
            i = j + 1
        ends = []
        paragraphs = 0
        for block in view.blocks:
            part = view.sentences[block["first"]:block["last"]]
            if block["kind"] != "body" or len(part) < 3 or block["words"] < 30:
                continue
            paragraphs += 1
            if part[-1]["words"] <= 5 and (block["words"] - part[-1]["words"]) / (len(part) - 1) >= 10 and not view.spoken(part[-1]["start"], part[-1]["end"]):
                ends.append(part[-1])
        if len(ends) >= 2 and len(ends) >= 0.4 * paragraphs:
            for s in ends:
                self.add("punchline", s["start"], s["end"])

    def synonyms(self) -> None:
        view = self.view
        places: dict[str, list[tuple[int, int, int]]] = {}
        order = 0
        for m in WORD.finditer(view.low):
            order += 1
            places.setdefault(m.group(), []).append((order, m.start(), m.end()))
        for group in self.data["sets"][self.lang]["synonyms"]:
            hits = sorted((o, a, b, word) for word in group for form in (word, word + "s", word + "es") for o, a, b in places.get(form, ()))
            if len({h[3] for h in hits}) < 3:
                continue
            i = 0
            while i < len(hits):
                window = [h for h in hits[i:] if h[0] - hits[i][0] <= 90]
                kinds = list(dict.fromkeys(h[3] for h in window))
                if len(kinds) >= 3:
                    third = next(h for h in window if h[3] == kinds[2])
                    listed = ", ".join(kinds)
                    self.add("synonyms", third[1], third[2], why={"es": f"Cambia de palabra para no repetirla: {listed}.", "en": f"It changes the word so as not to repeat it: {listed}."})
                    i += len(window)
                else:
                    i += 1
        if view.speech:
            fancy = [(a, b) for word in self.words["said"] for _, a, b in places.get(word, ()) if view.beside(a, b)]
            plain = sum(1 for word in self.words["plain"] for _, a, b in places.get(word, ()) if view.beside(a, b))
            if len(fancy) >= 3 and len(fancy) > 0.6 * (len(fancy) + plain):
                for a, b in sorted(fancy):
                    self.add("said", a, b)

    def labels(self) -> None:
        """One label or message of an interface per line."""
        view = self.view
        for block in view.blocks:
            text = view.clean[block["start"]:block["end"]].rstrip()
            if 0 < block["words"] <= 3 and text.endswith(".") and not text.endswith(".."):
                end = block["start"] + len(text)
                self.add("ui-stop", block["start"], end, fix=(end - 1, end, ""))


# --------------------------------------------------------------------------------------------------------------- the judgement
def _settle(reader: _Reader) -> list[dict[str, Any]]:
    """One finding per place, notes that pile up raised to ``check``, in order."""
    found = sorted(reader.found, key=lambda f: (f["start"], -f["end"], -f["grade"], -f["weight"]))
    kept: list[dict[str, Any]] = []
    for f in found:
        clash = next((k for k in reversed(kept[-6:]) if f["start"] < k["end"] and k["start"] < f["end"] and (k["id"] == f["id"] or k["group"] == f["group"] or f["id"] == "empty-word")), None)
        if clash is None or f["group"] in ("rhythm", "typography") and clash["group"] != f["group"]:
            kept.append(f)
        elif (f["grade"], f["weight"]) > (clash["grade"], clash["weight"]):
            kept[kept.index(clash)] = f
    dense = reader.data["tune"].get("dense", {}).get(reader.lang, {})
    usual = {**dense.get("*", {}), **dense.get(reader.genre, {})}
    per = 1000 / max(reader.view.words, 1)
    counts: dict[str, int] = {}
    for f in kept:
        counts[f["id"]] = counts.get(f["id"], 0) + 1
    for f in kept:
        n = counts[f["id"]]
        if f["grade"] == 0 and n >= 3 and n * per > usual.get(f["id"], 6.0):
            f["grade"], f["piled"] = 1, n
    return kept


def _features(reader: _Reader, found: list[dict[str, Any]]) -> dict[str, float]:
    view = reader.view
    per = 1000 / max(view.words, 1)
    out: dict[str, float] = {}
    for f in found:
        out[f["id"]] = out.get(f["id"], 0) + per
    out = {k: math.log1p(v) for k, v in out.items()}
    told = [s["words"] for s in view.sentences if view.told(s)]
    if len(told) >= 5:
        mean = sum(told) / len(told)
        out["~cv"] = math.sqrt(sum((n - mean) ** 2 for n in told) / len(told)) / mean
        out["~mean"] = min(mean, 60) / 20
        out["~short"] = sum(1 for n in told if n <= 5) / len(told)
        out["~long"] = sum(1 for n in told if n >= 35) / len(told)
    return out


def _verdict(reader: _Reader, found: list[dict[str, Any]]) -> tuple[str, Optional[float], list[str]]:
    words = reader.view.words
    tune = reader.data["tune"]
    models = tune.get("model", {}).get(reader.lang, {})
    model = models.get("novel" if reader.genre in ("novel", "diary") else "other")
    features = _features(reader, found)
    if model:
        parts = {k: model["w"].get(k, 0.0) * (v - model.get("mid", {}).get(k, 0.0)) for k, v in features.items()}
        parts.update({k: -w * model.get("mid", {}).get(k, 0.0) for k, w in model["w"].items() if k not in features and k.startswith("~")})
        total = model["bias"] + sum(parts.values())
        score = 1 / (1 + math.exp(-max(-30.0, min(30.0, total))))
        cut = model["cut"]
    else:
        parts = {f["id"]: 0.0 for f in found}
        for f in found:
            parts[f["id"]] += f["weight"] * _FACTOR[f["grade"]] * 1000 / max(words, 1)
        score = 1 - math.exp(-sum(min(v, 12) for v in parts.values()) / 25)
        cut = {"mixed": 0.45, "machine": 0.75}
    left = any(f["id"] in _PROOF and f["grade"] == 2 for f in found)      # nobody writes that; an empty slot or an offer, they might
    if left:
        score = max(score, 0.97)
    reasons = [k for k, v in sorted(parts.items(), key=lambda kv: -kv[1]) if v > 0 and not k.startswith("~")][:5]
    if words < 60 and not left:
        return "short", round(score, 3), reasons
    kinds = len({f["id"] for f in found} - _COMMON)          # one habit, however often, is a writer's; several at once are not
    if not left and kinds < cut.get("kinds", 3):
        score = min(score, cut["machine"] - 0.001)
    return ("machine" if score >= cut["machine"] or left else "mixed" if score >= cut["mixed"] else "clean"), round(score, 3), reasons


def check(text: str, *, genre: Any = "general", lang: Optional[str] = None, voice: Optional[dict[str, Any]] = None, min: str = "note", limit: int = 400) -> dict[str, Any]:
    """Every tell in ``text`` with its place, and a verdict. ``min`` leaves out the lower grades; ``voice`` (a profile of
    :mod:`hoard_link.fam_voice`) adds where the text leaves that voice and forgives what its owner does."""
    began = time.perf_counter()
    text = str(text or "").replace("\r\n", "\n")
    kind = genre_of(genre)
    tongue = "en" if str(lang or "").lower().startswith("en") else "es" if lang else language(text)
    if kind in ("line", "gesture"):
        return _check_line(text, kind, tongue, began)
    view = _View(text, tongue, kind)
    reader = _Reader(view, kind)
    reader.patterns()
    reader.typography()
    reader.shape()
    if kind == "ui":
        reader.labels()
    found = _settle(reader)
    verdict, score, reasons = _verdict(reader, found)
    if voice:
        from . import fam_voice
        found = fam_voice.against(text, voice, found)
    return _answer(text, tongue, kind, found, verdict, score, reasons, view.words, min, limit, began)


def _answer(text: str, lang: str, genre: str, found: list[dict[str, Any]], verdict: str, score: Optional[float], reasons: list[str], words: int, least: str, limit: int, began: float) -> dict[str, Any]:
    by_id = _load()["by_id"]
    floor = GRADES.index(least) if least in GRADES else 0
    counts = {g: 0 for g in GRADES}
    out: list[dict[str, Any]] = []
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    row = 0
    for f in sorted(found, key=lambda f: (f["start"], f["end"])):
        counts[GRADES[f["grade"]]] += 1
        if f["grade"] < floor or len(out) >= limit:
            continue
        while row + 1 < len(starts) and starts[row + 1] <= f["start"]:
            row += 1
        rule = by_id.get(f["id"]) or {}
        hint = f.get("hint") or rule.get("hint") or {}
        item = {"id": f["id"], "group": f["group"], "grade": GRADES[f["grade"]], "weight": f["weight"], "start": f["start"], "end": f["end"], "line": row + 1,
                "quote": text[f["start"]:f["end"]], "why": f["why"][lang] if isinstance(f["why"], dict) else f["why"], "hint": hint.get(lang, "") if isinstance(hint, dict) else hint}
        for key in ("fix", "piled"):
            if f.get(key) is not None:
                item[key] = f[key]
        out.append(item)
    return {"ok": True, "lang": lang, "genre": genre, "words": words, "verdict": verdict, "score": score, "reasons": reasons, "counts": counts, "findings": out,
            "ms": round((time.perf_counter() - began) * 1000, 1)}


def _check_line(text: str, kind: str, lang: str, began: float) -> dict[str, Any]:
    """One line of dialogue or one gesture: the lists of ``lines`` in the data, over the text without accents."""
    from .text import fold
    lists = _load().get("lines") or {}
    found: list[dict[str, Any]] = []
    folded = fold(text)
    for entry in lists.get(kind, {}).get(lang, ()):
        known = entry.get("a")
        if known and not any(k in folded for k in known):
            continue
        for m in _pattern(entry["p"], False).finditer(folded):
            if not m.group().strip():
                continue
            group = lists["groups"][entry["g"]]
            item = {"id": entry["g"], "group": kind, "grade": entry["w"] - 1, "weight": float(entry["w"]), "start": m.start(), "end": m.end(), "why": group["name"], "hint": group["ask"]}
            over = next((i for i, f in enumerate(found) if m.start() < f["end"] and f["start"] < m.end()), None)
            if over is None:
                found.append(item)
            elif found[over]["weight"] < item["weight"]:
                found[over] = item
    worst = max((f["grade"] for f in found), default=-1)
    verdict = "machine" if worst == 2 else "mixed" if worst == 1 else "clean"
    return _answer(text, lang, kind, found, verdict, None, [], sum(1 for _ in WORD.finditer(text)), "note", 400, began)


# ------------------------------------------------------------------------------------------------------------ using the answer
def fix(text: str, seen: Optional[dict[str, Any]] = None, *, ids: Optional[Iterable[str]] = None, **options: Any) -> dict[str, Any]:
    """The text with its mechanical fixes applied (only those of ``ids`` when given): ``{"text", "applied": [...]}``."""
    text = str(text or "").replace("\r\n", "\n")
    seen = seen or check(text, **options)
    wanted = set(ids) if ids is not None else None
    applied: list[dict[str, Any]] = []
    out, last = [], 0
    for f in sorted((f for f in seen["findings"] if f.get("fix") and (wanted is None or f["id"] in wanted)), key=lambda f: (f["fix"]["start"], f["fix"]["end"])):
        a, b, new = f["fix"]["start"], f["fix"]["end"], f["fix"]["text"]
        if a < last:
            continue
        out.append(text[last:a])
        if new == "" and b > a:                       # what stays takes the space and the capital
            while b < len(text) and text[b] in " \t" and (not out[-1] or out[-1][-1:] in " \t\n" or a == 0):
                b += 1
            if (a == 0 or text[:a].rstrip(" \t")[-1:] in "\n.!?…") and text[b:b + 1].islower():
                new, b = text[b].upper(), b + 1
            if a == 0 or text[a - 1] == "\n":
                while text[b:b + 1] == "\n" and not new:
                    b += 1
        out.append(new)
        last = b
        applied.append({"id": f["id"], "before": text[a:f["fix"]["end"]], "after": f["fix"]["text"]})
    out.append(text[last:])
    return {"text": "".join(out), "applied": applied}


def advice(seen: dict[str, Any], *, lang: Optional[str] = None, limit: int = 14) -> str:
    """What to tell whoever writes it again: each fault with its words and what to do, the heaviest first."""
    es = (lang or seen["lang"]) != "en"
    heavy = [f for f in seen["findings"] if f["grade"] != "note"]
    if not heavy:
        return ""
    groups: dict[str, list[dict[str, Any]]] = {}
    for f in heavy:
        groups.setdefault(f["id"], []).append(f)
    order = sorted(groups.values(), key=lambda g: -sum(f["weight"] * _FACTOR[GRADES.index(f["grade"])] for f in g))
    lines = ["Corrige solo esto y deja igual lo demás (datos, nombres, cifras y orden):" if es else "Correct only this and leave the rest as it is (facts, names, figures and order):"]
    for g in order[:limit]:
        quotes = [" ".join(f["quote"].split()) for f in g[:4]]
        shown = "; ".join(f"«{q[:110]}…»" if len(q) > 112 else f"«{q}»" for q in quotes) if es else "; ".join(f"“{q[:110]}…”" if len(q) > 112 else f"“{q}”" for q in quotes)
        more = (f" (y {len(g) - 4} más)" if es else f" (and {len(g) - 4} more)") if len(g) > 4 else ""
        lines.append(f"- {shown}{more}. {g[0]['why']} {g[0]['hint']}")
    lines.append("No metas otros parecidos al corregir. Contesta solo con el texto." if es else "Do not bring in others like them. Answer with the text only.")
    return "\n".join(lines)


_THINGS = (("novel", ("chapter", "writing", "scene", "story", "book")), ("mail", ("mail", "email", "message", "draft", "letter", "reply")), ("report", ("report", "document", "minutes")), ("diary", ("diary", "entry", "journal")))


def genre_of_thing(uri: Any) -> str:
    """The kind of writing of a thing of the family (``hoard://app/type/id``)."""
    kind = (str(uri or "").split("//", 1)[-1].split("/") + ["", ""])[1].lower()
    return next((genre for genre, kinds in _THINGS if kind in kinds), "general")


def written(changes: Iterable[dict[str, Any]], *, genre: Any = "general", limit: int = 10) -> list[str]:
    """For an agent that proposes: what reads as if a machine had written it in the text of its changes (``{"n", "before",
    "after"}``) and was not there before. A fault is enough; doubts count when there are two kinds of them."""
    faults: list[str] = []
    doubts: list[str] = []
    kinds: set[str] = set()
    for change in changes:
        text, was = change.get("after"), change.get("before")
        if not isinstance(text, str) or len(text.split()) < 8:
            continue
        old = " ".join(was.lower().split()) if isinstance(was, str) else ""
        seen = check(text, genre=genre, min="check")
        for f in seen["findings"]:
            quote = " ".join(f["quote"].split())
            if old and quote.lower() in old:
                continue
            shown = quote if len(quote) <= 112 else quote[:110] + "…"
            line = f"[{change.get('n')}] «{shown}»: {f.get('hint') or f['why']}" if seen["lang"] == "es" else f"[{change.get('n')}] “{shown}”: {f.get('hint') or f['why']}"
            if f["grade"] == "fault":
                faults.append(line)
            else:
                doubts.append(line)
                kinds.add(f["id"])
    return list(dict.fromkeys(faults + (doubts if faults or len(kinds) > 1 else [])))[:limit]


def _load_of(seen: dict[str, Any]) -> float:
    return sum(f["weight"] * _FACTOR[GRADES.index(f["grade"])] for f in seen["findings"]) * 1000 / max(seen["words"], 40)


_FACT = re.compile(r"\d+(?:[.,:]\d+)*")


def polish(text: str, again: Callable[[str, str], Any], *, genre: Any = "general", lang: Optional[str] = None, voice: Optional[dict[str, Any]] = None, tries: int = 2) -> dict[str, Any]:
    """Check what an agent is about to hand over; with faults, ``again(text, advice)`` writes it once more, at most ``tries``
    times (two at the very most). Returns the best version: ``{"text", "seen", "rounds", "changed"}``. A version that loses
    figures or too much of its length is thrown away, and so is one that is no better."""
    def facts(value: str) -> set[str]:
        return set(_FACT.findall(value))
    options = {"genre": genre, "lang": lang, "voice": voice}
    done = fix(text, **{k: v for k, v in options.items() if k != "voice"})
    best = done["text"]
    seen = check(best, **options)
    rounds: list[dict[str, Any]] = [{"round": 0, "score": seen["score"], "faults": seen["counts"]["fault"], "checks": seen["counts"]["check"], "fixed": len(done["applied"])}]
    for n in range(1, max(0, 2 if tries > 2 else tries) + 1):
        if seen["verdict"] in ("clean", "short") and not seen["counts"]["fault"] and len({f["id"] for f in seen["findings"] if f["grade"] == "check"}) < 2:
            break
        said = advice(seen)
        if not said:
            break
        try:
            new = str(again(best, said) or "").strip()
        except Exception as exc:  # noqa: BLE001 - the text at hand is still good
            rounds.append({"round": n, "error": f"{type(exc).__name__}: {exc}"[:200]})
            break
        if not new or not facts(best) <= facts(new) or len(new) < (0.6 if len(best) > 800 else 0.4) * len(best) or len(new) > 1.6 * len(best):
            rounds.append({"round": n, "rejected": "facts" if new and not facts(best) <= facts(new) else "length"})
            continue
        new = fix(new, genre=genre, lang=lang)["text"]
        then = check(new, **options)
        better = (then["counts"]["fault"], _load_of(then)) < (seen["counts"]["fault"], _load_of(seen))
        rounds.append({"round": n, "score": then["score"], "faults": then["counts"]["fault"], "checks": then["counts"]["check"], "kept": better})
        if better:
            best, seen = new, then
    return {"text": best, "seen": seen, "rounds": rounds, "changed": best != text}


_WORDS = {"clean": ("limpio", "clean"), "mixed": ("se nota algo", "some tells"), "machine": ("parece de máquina", "reads like a machine"), "short": ("corto para un veredicto", "too short for a verdict")}
_MARK = {"fault": ("FALTA", "FAULT"), "check": ("REVISA", "CHECK"), "note": ("nota", "note")}


def as_text(seen: dict[str, Any], *, path: str = "", sites: int = 4, lang: Optional[str] = None) -> str:
    """The answer for a terminal: one line per rule with its places."""
    n = 1 if (lang or seen["lang"]) == "en" else 0
    c = seen["counts"]
    head = f"{path + ': ' if path else ''}{_WORDS[seen['verdict']][n]}" + (f" ({seen['score']:.2f})" if seen.get("score") is not None else "")
    head += f", {seen['words']} {('palabras', 'words')[n]}, {seen['genre']}/{seen['lang']}. " + ", ".join(f"{c[g]} {_MARK[g][n]}" for g in reversed(GRADES))
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for f in seen["findings"]:
        groups.setdefault((f["grade"], f["id"]), []).append(f)
    lines = [head]
    for (grade, id), found in sorted(groups.items(), key=lambda kv: (-GRADES.index(kv[0][0]), -sum(f["weight"] for f in kv[1]))):
        lines.append(f"{_MARK[grade][n]} {id}{f' ×{len(found)}' if len(found) > 1 else ''}: {found[0]['why']} {found[0]['hint']}")
        for f in found[:sites]:
            quote = " ".join(f["quote"].split())
            shown = quote if len(quote) <= 120 else quote[:70] + " … " + quote[-40:]
            new = f" → «{f['fix']['text']}»" if f.get("fix") else ""
            lines.append(f"    {f['line']}: «{shown}»{new}")
        if len(found) > sites:
            lines.append(f"    … {len(found) - sites} {('más', 'more')[n]}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="prosa", description="Does this text read as if a machine had written it?")
    parser.add_argument("files", nargs="*", help="files to read; - or nothing for the standard input")
    parser.add_argument("-g", "--genre", "--genero", default="general")
    parser.add_argument("-l", "--lang", default=None)
    parser.add_argument("--min", default="note", choices=GRADES)
    parser.add_argument("--sites", type=int, default=4)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--fix", action="store_true", help="print the text with its mechanical fixes")
    parser.add_argument("--advice", action="store_true", help="print what to tell whoever writes it again")
    parser.add_argument("--rules", action="store_true")
    parser.add_argument("--voice", default=None, help="a voice kept as JSON (python -m hoard_link.fam_voice make): also where the text leaves it")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stdin):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    if args.rules:
        for r in rules():
            print(f"{r['id']:15} {r['group']:11} " + " ".join(f"{g}:{v}" for g, v in r["grades"].items()) + f"\n    {r['why']['es']} {r['hint']['es']}")
        return 0
    voice = json.loads(Path(args.voice).read_text(encoding="utf-8")) if args.voice else None
    worst = 0
    for name in args.files or ["-"]:
        text = sys.stdin.read() if name == "-" else Path(name).read_text(encoding="utf-8-sig", errors="replace")
        seen = check(text, genre=args.genre, lang=args.lang, min=args.min, voice=voice)
        if args.fix:
            print(fix(text, seen)["text"], end="")
        elif args.advice:
            print(advice(seen))
        elif args.json:
            print(json.dumps(seen, ensure_ascii=False))
        else:
            print(as_text(seen, path="" if name == "-" else name, sites=args.sites))
        worst = max(worst, 1 if seen["verdict"] == "machine" or seen["counts"]["fault"] else 0)
    return worst


if __name__ == "__main__":
    sys.exit(main())
