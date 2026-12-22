"""The text a procedure answers with, worked out from the good answers.

Three outcomes, the best that holds for every case:

* a template: one of the good answers with its data turned into references (and the lines of a list into a block);
* the data alone, one line each, when the wording changed from one answer to the next but every figure and name is explained;
* ``{"write": true}``: the steps run without a model and the model only writes the answer.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.procedures.figures import worked_out
from src.procedures.program import Phrase, ProcedureError, Unresolved, answer_text, at, fold, number, walk
from src.procedures.trace import NUMBER, STOP, Said, numbers_in

if TYPE_CHECKING:
    from src.procedures.compiler import Compiler

_ATOM = re.compile(r"https?://[^\s)\]>\"']+|\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{4}-\d\d-\d\d|\d{1,2}:\d\d|" + NUMBER.pattern)
SAME_WORDS = 0.6
MOST_DATA = 12


def _content_words(text: str) -> List[str]:
    return [w for w in re.findall(r"[^\W\d_]{3,}", fold(text)) if w not in STOP]


def alike(a: str, b: str) -> float:
    """How much two answers share of their words, 0..1."""
    x, y = set(_content_words(a)), set(_content_words(b))
    return 1.0 if not x and not y else 2 * len(x & y) / (len(x) + len(y))


# ── lists ────────────────────────────────────────────────────────────────

def _list_block(c: "Compiler", b: int) -> Optional[Tuple[str, str, str]]:
    """(text before, block, text after) when the lines of the answer are the items of a result's list, in order."""
    from src.procedures.compiler import align, written_as
    lines = c.cases[b]["answer"].split("\n")
    for k in range(len(c.ids) - 1, -1, -1):
        for spot, items in c._lists(c._shown(b, k)):
            if len(items) < 2:
                continue
            for q in [q for q, v in walk(items[0]) if isinstance(v, str) and len(v) >= 3]:
                where: List[int] = []
                for item in items:
                    value = fold(at(item, q)[1])
                    start = where[-1] + 1 if where else 0
                    hit = next((i for i in range(start, len(lines)) if value and value in fold(lines[i])), None)
                    if hit is None:
                        break
                    where.append(hit)
                gaps = {y - x for x, y in zip(where, where[1:])}
                if len(where) < 2 or len(gaps) != 1:
                    continue
                period, count = gaps.pop(), len(where)
                while where[0] + count * period > len(lines) and count > 1:
                    count -= 1
                blocks = ["\n".join(lines[w:w + period]) for w in where[:count]]
                if count < 2:
                    continue
                pieces: List[str] = []
                for piece in align(blocks):
                    if isinstance(piece, str):
                        pieces.append(piece)
                        continue
                    if all(p.strip() == str(n) for n, p in enumerate(piece, 1)):
                        pieces.append("{{#}}")
                        continue
                    hole = None
                    for pointer, _v in walk(items[0]):
                        got = [at(item, pointer) for item in items[:count]]
                        if all(found for found, _g in got):
                            how = written_as([g for _f, g in got], [p.strip() for p in piece], [c.days[b]] * count)
                            how = "" if how == "text" else how
                            if how is not None:
                                hole = "{{." + pointer + (f"|{how}" if how else "") + "}}"
                                break
                    if hole is None:
                        break
                    lead, tail = re.match(r"\s*", piece[0]).group(0), re.search(r"\s*$", piece[0]).group(0)      # type: ignore[union-attr]
                    pieces.append(lead + hole + tail)
                else:
                    limit = "" if count == len(items) else f" limit {count}"
                    block = "{{#each " + f"{c.ids[k]}:{spot}{limit}" + "}}" + "".join(pieces) + "\n{{/each}}"
                    before = "".join(line + "\n" for line in lines[:where[0]])
                    return before, block, "\n".join(lines[where[0] + count * period:])
    return None


# ── data inside the text ─────────────────────────────────────────────────

def _atoms(c: "Compiler", b: int, text: str) -> List[Tuple[int, int, bool]]:
    """(start, end, is a figure) of the data in ``text``: figures, addresses, and texts that come from a result or the request."""
    found: List[Tuple[int, int, bool]] = []
    words = {str(p["surfaces"][b]) for p in c.params.values()}
    for k in range(len(c.ids)):
        words |= {v.strip() for _p, v in walk(c._shown(b, k)) if isinstance(v, str) and 3 <= len(v.strip()) <= 200 and re.search(r"[^\W\d_]", v)}
    folded = fold_same_length(text)
    words |= _varying(c, b, text)
    for word in sorted(words, key=len, reverse=True):
        for m in re.finditer(r"(?<!\w)" + re.escape(fold_same_length(word)) + r"(?!\w)", folded):
            if not any(m.start() < e and s < m.end() for s, e, _n in found):
                found.append((m.start(), m.end(), False))
    for m in _ATOM.finditer(text):
        if not any(m.start() < e and s < m.end() for s, e, _n in found):
            found.append((m.start(), m.end(), True))
    return sorted(found)


def _varying(c: "Compiler", b: int, text: str) -> Set[str]:
    """Words that are data of a long text: what is quoted or in bold, or changes from answer to answer, and is in what was read."""
    from src.procedures.compiler import align
    read = " ".join(fold(v) for k in range(len(c.ids)) for _p, v in walk(c.steps[b][k]["payload"]) if isinstance(v, str) and len(v) > 200)
    if not read:
        read = " ".join(fold(s[k]["payload"]) for s in [c.steps[b]] for k in range(len(c.ids)) if isinstance(s[k]["payload"], str))
    found = {m.group(1) or m.group(2) for m in re.finditer(r"\*\*([^*\n]{2,120})\*\*|[«“\"]([^»”\"\n]{2,120})[»”\"]", text)}
    answers = [case["answer"] for case in c.cases]
    if len(answers) > 1 and all(len(a) < 4000 for a in answers):
        found |= {part[b].strip(" *_`.,;:()\n") for part in align(answers) if isinstance(part, list) and "\n" not in part[b].strip()}
    return {f for f in found if f and re.search(r"[^\W\d_]{2,}", f) and len(f) <= 120 and re.search(r"(?<!\w)" + re.escape(fold(f)) + r"(?!\w)", read)}


def fold_same_length(text: str) -> str:
    from src.hoard_link.text import fold as keep
    return keep(text)


def _source(c: "Compiler", b: int, text: str, said: Sequence[Said]) -> Optional[Any]:
    """A reference that gives ``text`` in case ``b`` and something each of the other answers says."""
    from src.procedures.compiler import written_as
    for name, p in c.params.items():
        how = written_as([p["surfaces"][b]], [text], [c.days[b]])
        if how is None and fold(p["surfaces"][b]) == fold(text):
            how = ""
        if how is not None and all(p["surfaces"][i] in s for i, s in enumerate(said) if i != b):
            return {"$input": name, **({"as": how} if how else {})}
    wanted: List[Any] = [text if i == b else s for i, s in enumerate(said)]
    ref = c._from_results(wanted, len(c.ids), "")
    if ref is None:
        ref = c._from_results([text.lower() if i == b else s for i, s in enumerate(said)], len(c.ids), "") if text != text.lower() else None
    return ref if ref is not None else worked_out(c, b, text, said)


def _filled(c: "Compiler", b: int, text: str, said: Sequence[Said], values: Dict[str, Any], strict: bool = True) -> Tuple[str, List[Any]]:
    """``text`` with its data as holes. Raises `Unresolved` with the first piece of data that has no source."""
    from src.procedures.compiler import as_hole
    out, last, refs = [], 0, []
    ordinals = {m.start(1) for m in re.finditer(r"^\s*(\d+)[.)]\s", text, re.M)}
    for start, end, figure in _atoms(c, b, text):
        if start in ordinals:
            continue
        shown = text[start:end]
        ref = _source(c, b, shown, said)
        if ref is None:
            everywhere = all((number(shown) in s.numbers if figure and number(shown) is not None else fold(shown) in s.text) for s in said)
            if everywhere or (figure and number(shown) in numbers_in(c.cases[b]["request"])) or not strict:
                continue
            raise Unresolved(shown)
        hole = as_hole(ref)
        if hole is None:
            name = next((n for n, r in values.items() if r == ref), "")
            if not name:
                hint = _reckoning(ref) or ref.get("after") or (ref["at"] if isinstance(ref.get("at"), str) else (ref.get("at") or [""])[0])
                name = re.sub(r"\W+", "_", fold(str(hint).split("/")[-1])).strip("_") or "value"
                name = f"v_{name}" if name[0].isdigit() else name
                base, n = name, 2
                while name in values or name in c.params:
                    name, n = f"{base}_{n}", n + 1
                values[name] = ref
            hole = "{{" + name + "}}"
        out.append(text[last:start].replace("{{", "{ {") + hole)
        refs.append((ref, hole, shown))
        last = end
    out.append(text[last:].replace("{{", "{ {"))
    return "".join(out), refs


_IN_SPANISH = {"price": "precio", "amount": "importe", "stock": "existencias", "name": "nombre", "title": "título", "date": "fecha", "time": "hora",
               "status": "estado", "state": "estado", "url": "enlace", "link": "enlace", "address": "dirección", "city": "ciudad", "count": "cantidad",
               "quantity": "cantidad", "available": "disponible", "category": "categoría", "description": "descripción", "updated": "actualizado",
               "query": "búsqueda", "size": "tamaño", "temperature": "temperatura", "day": "día", "weight": "peso", "brand": "marca", "model": "modelo", "difference": "diferencia", "days": "días", "average": "media"}


def _heading(word: str, spanish: bool) -> str:
    word = re.sub(r"[_-]+", " ", str(word)).strip(" :")
    word = _IN_SPANISH.get(word.lower(), word) if spanish else word
    return word[:1].upper() + word[1:]


def _reckoning(ref: Mapping[str, Any]) -> str:
    """What a figure that was worked out is called."""
    return ("total" if "$sum" in ref or ref.get("of") == "sum" else "difference" if "$minus" in ref else "days" if "$days" in ref else str(ref.get("of") or ""))


def _label(ref: Mapping[str, Any], spanish: bool) -> str:
    if _reckoning(ref):
        return _heading(_reckoning(ref), spanish)
    spot = ref.get("at") if isinstance(ref.get("at"), str) else (ref.get("at") or [""])[0]
    return _heading(ref.get("$input") or ref.get("after") or str(spot).rstrip("/").split("/")[-1], spanish)


def _spanish(text: str) -> bool:
    from src.reply_language import language_of
    return (language_of(text) or "es").lower().startswith("es")


def render(c: "Compiler", answer: Mapping[str, Any], i: int) -> str:
    return answer_text(answer, c._env(i))


def build_answer(c: "Compiler") -> Dict[str, Any]:
    from src.procedures.compiler import covers
    texts = [case["answer"] for case in c.cases]
    if not any(texts):
        return {}
    said = [Said(t) for t in texts]
    order = sorted(range(len(texts)), key=lambda i: -sum(alike(texts[i], t) for t in texts))
    explained: Optional[List[Any]] = None
    why = ""
    kept_fields = {k: dict(v) for k, v in c.fields.items()}
    longest = sorted(order, key=lambda i: -texts[i].count("\n"))
    for b in dict.fromkeys([*longest[:1], *order]):
        c.fields = {k: dict(v) for k, v in kept_fields.items()}
        values: Dict[str, Any] = {}
        block = _list_block(c, b)
        try:
            if block:
                head, _r = _filled(c, b, block[0], said, values)
                tail, _r = _filled(c, b, block[2], said, values)
                text, refs = head + block[1] + tail, []
            else:
                text, refs = _filled(c, b, texts[b], said, values)
        except Unresolved as exc:
            why = why or f"'{exc}' in the answer comes from no step"
            continue
        answer = {"text": text, **({"values": values} if values else {})}
        try:
            shown = [render(c, answer, i) for i in range(len(texts))]
        except (Unresolved, ProcedureError) as exc:
            why = why or str(exc)
            continue
        full = [covers(s, t, case) for s, t, case in zip(shown, texts, c.cases)]
        if not all(ok for ok, _w in full):
            why = why or next(w for ok, w in full if not ok)
            continue
        if all(alike(s, t) >= SAME_WORDS for s, t in zip(shown, texts)):
            return answer
        why = why or "the wording changes from one answer to the next"
        if refs and explained is None and not _spare_words(texts, refs):
            explained = refs
            data_fields = {k: dict(v) for k, v in c.fields.items()}
    if explained:
        c.fields = data_fields
        data = _data_answer(c, explained, texts)
        if data:
            c.notes.append("The wording changed from one answer to the next: the procedure answers with the data alone")
            return data
    c.fields = kept_fields
    c.notes.append(Phrase("The model writes the answer: {why}", why=why or "it does not follow from the steps"))
    return {"write": True}


def _spare_words(texts: Sequence[str], refs: List[Any]) -> bool:
    """Whether the answers say much more than the data that is explained."""
    return max(len(_content_words(t)) for t in texts) > 25 + 3 * len(refs)


def _data_answer(c: "Compiler", refs: List[Any], texts: Sequence[str]) -> Optional[Dict[str, Any]]:
    """One line per piece of data, plus the fields beside them that change from case to case."""
    from src.procedures.compiler import covers
    rows: Dict[str, str] = {}
    values: Dict[str, Any] = {}
    places = set()
    spanish = _spanish(" ".join(texts))
    for ref, hole, _shown in refs:
        if hole in rows.values():
            continue
        label, n = _label(ref, spanish), 2
        while label in rows:
            label, n = f"{_label(ref, spanish)} {n}", n + 1
        rows[label] = hole
        if "$result" in ref and isinstance(ref.get("at"), str) and "in" not in ref and "after" not in ref:
            places.add((ref["$result"], ref["at"].rsplit("/", 1)[0]))
        if hole.startswith("{{") and ":" not in hole and "$result" in ref:
            values[hole.strip("{}")] = ref
    for sid, parent in sorted(places):
        shown = [at(c._shown(i, c.ids.index(sid)), parent)[1] for i in range(len(c.cases))]
        if not all(isinstance(s, dict) for s in shown):
            continue
        for key, value in shown[0].items():
            got = [s.get(key) for s in shown]
            if not re.search(r"(^|_)(u?id|uri|key|ref|sku)$", key.lower()) and isinstance(value, (str, int, float, bool)) and len(str(value)) <= 80 and any(g != got[0] for g in got) and all(g is not None for g in got):
                figure = isinstance(value, float) and spanish
                hole = "{{" + f"{sid}:{parent}/{key}" + ("|comma" if figure else "") + "}}"
                name = _heading(key, spanish)
                if name not in rows and not any(f"{sid}:{parent}/{key}" in h for h in rows.values()) and len(rows) < MOST_DATA:
                    rows[name] = hole
    answer = {"text": "\n".join(f"{name}: {hole}" for name, hole in rows.items()), **({"values": values} if values else {})}
    try:
        good = all(covers(render(c, answer, i), t, case)[0] for i, (t, case) in enumerate(zip(texts, c.cases)))
    except (Unresolved, ProcedureError):
        return None
    return answer if good and rows else None
