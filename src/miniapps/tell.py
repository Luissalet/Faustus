"""src/miniapps/tell.py -- a sentence for an app that is closed: «apunta una lavadora de color», «añade leche a la compra».

What can be understood by looking at what the app already keeps is written at once, with no model: the same fields its own
buttons fill, with a value it has seen, one number or a new text. When any word is left without a place, the person's
model reads it with the code of the app in front. The answer says what was written and carries the operations that undo it.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from src import panels

from . import data, maker, store

logger = logging.getLogger(__name__)
_ORDER = re.compile(r"^\W*(?:(?:por favor|oye|venga|faustus|please)\W+)*(?:ap[uú]nt\w*|an[oó]t\w*|a[ñn][aá]d\w*|agr[eé]g\w*|s[uú]ma\w*|reg[ií]str\w*|m[eé]te\w*|pon(?:me|le|er)?|log|add|note(?:\s+down)?|record|put)\s+", re.I)
_SMALL = set("un una uno unos unas el la los las lo de del al a en y e con por para mi mis tu ya hoy ahora mas otra otro que app miniapp lista the an of in to on into and my for with one another more now today list".split())
_TO = set("en a al in to on into".split())
_COUNT = {w: n for n, words in {2: "dos two", 3: "tres three", 4: "cuatro four", 5: "cinco five", 6: "seis six", 7: "siete seven", 8: "ocho eight", 9: "nueve nine", 10: "diez ten"}.items() for w in words.split()}
_UNITS = set("€ $ euro euros eur dolar dolares h hora horas hour hours min minuto minutos minute minutes km kg g gr gramos ml l litro litros cm m metros punto puntos point points vez veces time times pagina paginas page pages".split())
_WORD = re.compile(r"\d+(?:[.,:]\d+)*|[^\W\d_]+|[€$]")
_TOLD = """You write down what a person says in one of their small apps, in its data, exactly as the app itself would.
Answer with one JSON value and nothing else. Leave out what is not needed:
{"add": [{"list": "name", "item": {…the same fields the app gives its items…}}], "set": [{"list": "name", "id": "…", "fields": {…}}], "remove": [{"list": "name", "id": "…"}], "values": {"key": …}, "said": "…"}
- `id` and `at` are put by themselves. Give `at` (local time, `2026-12-21T21:00`) only when the person says another moment.
- `said`: one short line, in the person's language, with what was written down. No name of the app, no full stop.
- Never guess a figure, a date or a name. If something the app needs is missing or it does not fit in this app: {"ask": "what is missing, in a few words"}."""


class _Word(str):
    """A word and where it is in the sentence."""
    start = end = 0


def _words(text: str, start: int = 0) -> List["_Word"]:
    out = []
    for m in _WORD.finditer(text, start):
        w = _Word(m.group())
        w.start, w.end = m.span()
        out.append(w)
    return out


def _plain(word: str) -> str:
    return (panels._ascii(word) or word).lower()  # noqa: SLF001


def _stem(word: str) -> str:
    word = _plain(word)
    return re.sub(r"(?:os|as|es|s|o|a|e)$", "", word) if len(word) > 3 else word


def _stems(text: Any) -> List[str]:
    return [_stem(w) for w in _WORD.findall(str(text or "")) if _plain(w) not in _SMALL]


def _born(app_id: str, kept: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """The items of each list as the app wrote them the first time; as they are now, when the log no longer has it."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for h in reversed(data.history(app_id, 1500)):
        if h["list"] and h["before"] is None and isinstance(h["after"], dict):
            out.setdefault(h["list"], []).append(h["after"])
    return {n: (out.get(n) or rows)[-40:] for n, rows in kept["lists"].items() if rows}


def _without_name(words: List[_Word], name: str) -> List[_Word]:
    """The sentence without «en la compra», and without the noun the app is called by: «una lavadora de color» -> «de color»."""
    called = _stems(name)
    if not called:
        return words
    for i, w in enumerate(words):
        if _plain(w) in _TO:
            j = i + 1
            while j < len(words) and _plain(words[j]) in _SMALL:
                j += 1
            if j < len(words) and _stem(words[j]) == called[0]:
                k = j
                while k < len(words) and (_stem(words[k]) in called or _plain(words[k]) in _SMALL and any(_stem(x) in called for x in words[k + 1:])):
                    k += 1
                return words[:i] + words[k:]
    for i, w in enumerate(words):
        if _plain(w) in _SMALL or _plain(w) in _COUNT or w[0].isdigit():
            continue
        return words[:i] + words[i + 1:] if _stem(w) == called[0] else words
    return words


def _number(word: str) -> Optional[float]:
    if not re.fullmatch(r"\d+(?:[.,]\d+)?", word):
        return None
    value = float(word.replace(",", "."))
    return int(value) if value == int(value) else value


def understood(kept: Dict[str, Any], born: Dict[str, List[Dict[str, Any]]], name: str, text: str, day: str = "") -> Optional[Tuple[str, List[Dict[str, Any]], str]]:
    """`(list, new items, what they say)`, or None when some word has no place of its own."""
    order = _ORDER.match(text)
    if not order or not born:
        return None
    words = _words(text, order.end())
    if len(born) > 1:
        said = set(_stems(text))
        named = [n for n in born if said & set(_stems(re.sub(r"([a-z])([A-Z])", r"\1 \2", n)))]
        if len(named) != 1:
            return None
        target = named[0]
    else:
        target = next(iter(born))
    rows, words = born[target], _without_name(words, name)
    fields = list(dict.fromkeys(k for r in rows for k in r if k not in ("id", "at")))
    item: Dict[str, Any] = {}
    texts: List[str] = []
    numbers: List[str] = []
    shown: List[str] = []
    left = list(words)
    for f in fields:
        seen = [r.get(f) for r in rows]
        full = [v for v in seen if v not in (None, "", False) and v != [] and v != {}]
        if not full:
            item[f] = seen[-1]
        elif all(isinstance(v, bool) for v in full) or any(isinstance(v, (dict, list)) for v in full):
            return None
        elif all(isinstance(v, (int, float)) for v in full):
            numbers.append(f)
        elif all(isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}", v) for v in full):
            if any(r.get(f) != str(r.get("at") or "")[:10] for r in rows):
                return None
            item[f] = day or datetime.now().strftime("%Y-%m-%d")
        else:
            texts.append(f)
    for f in list(texts):                                        # a value it has seen before: «de color»
        have = {_stem(w): i for i, w in enumerate(left)}
        for value in sorted({r[f] for r in rows if isinstance(r.get(f), str) and r[f]}, key=len, reverse=True):
            stems = _stems(value)
            if stems and all(s in have for s in stems):
                item[f] = value
                shown.append(value)
                left = [w for w in left if _stem(w) not in stems]
                texts.remove(f)
                break
    figures = [w for w in left if _number(w) is not None]
    if numbers:
        if len(numbers) != 1 or len(figures) != 1:
            return None
        i = left.index(figures[0])
        unit = left[i + 1] if i + 1 < len(left) and _plain(left[i + 1]) in _UNITS else ""
        item[numbers[0]] = _number(figures[0])
        shown.append(f"{figures[0]} {unit}".strip())
        left = left[:i] + left[i + (2 if unit else 1):]
    if len(texts) > 1:
        return None
    if texts:                                                    # a text that is new each time: what is left of the sentence
        values = [r[texts[0]] for r in rows if isinstance(r.get(texts[0]), str) and r[texts[0]]]
        if len(values) < 3 or len(set(values)) < 0.8 * len(values):
            return None
        at = words.index(left[0]) if left else 0
        if not left or [w.start for w in words[at:at + len(left)]] != [w.start for w in left]:
            return None
        rest = text[left[0].start:left[-1].end]
        if re.search(r"[,;]|\s(?:y|e|and)\s", rest):             # it may be several things
            return None
        rest = re.sub(r"^(?:(?:un|una|unos|unas|el|la|los|las|a|an|the|de|que)\s+)|(?:\s+(?:en|a|de|por|in|to|for))$", "", rest, flags=re.I).strip()
        if not rest:
            return None
        if sum(v[:1].isupper() for v in values) > len(values) / 2:
            rest = rest[:1].upper() + rest[1:]
        item[texts[0]] = rest
        shown.insert(0, rest)
        left = []
    times = 1
    if left and not numbers and (n := _COUNT.get(_plain(left[0])) or _number(left[0])):
        if not isinstance(n, int) or not 1 <= n <= 20:
            return None
        times, left = n, left[1:]
    if any(_plain(w) not in _SMALL for w in left):
        return None
    return target, [dict(item) for _ in range(times)], ", ".join(([str(times)] if times > 1 else []) + shown)


def _undo(kept: Dict[str, Any], ops: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    before = {(n, r["id"]): r for n, rows in kept["lists"].items() for r in rows} | {("", k): v for k, v in kept["values"].items()}
    return [{"l": op.get("l") or "", "k": op["k"], "t": "put", "v": before[(op.get("l") or "", op["k"])]} if (op.get("l") or "", op["k"]) in before else {"l": op.get("l") or "", "k": op["k"], "t": "del"} for op in reversed(ops)]


def _new(name: str, item: Dict[str, Any]) -> Dict[str, Any]:
    row = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), **item, "id": uuid.uuid4().hex[:12]}
    return {"l": name, "k": row["id"], "t": "put", "v": row}


def _ops(value: Dict[str, Any], kept: Dict[str, Any], code: str) -> List[Dict[str, Any]]:
    """What the model answered, as operations; ValueError says what is wrong with it."""
    ids = {n: {r["id"] for r in rows} for n, rows in kept["lists"].items()}
    ops: List[Dict[str, Any]] = []
    for x in value.get("add") or []:
        name = str(x.get("list") or "")
        if name not in ids and not re.search(rf"useList\(\s*['\"`]{re.escape(name)}['\"`]", code):
            raise ValueError(f"the app has no list {name!r}")
        if not isinstance(x.get("item"), dict):
            raise ValueError("`item` is an object")
        ops.append(_new(name, {k: v for k, v in x["item"].items() if k != "id"}))
    for x in [*(value.get("set") or []), *(value.get("remove") or [])]:
        name, key = str(x.get("list") or ""), str(x.get("id") or "")
        if key not in ids.get(name, ()):
            raise ValueError(f"there is no item {key!r} in {name!r}")
        ops.append({"l": name, "k": key, "t": "set", "v": {k: v for k, v in x["fields"].items() if k != "id"}} if isinstance(x.get("fields"), dict) else {"l": name, "k": key, "t": "del"})
    ops += [{"l": "", "k": str(k), "t": "put", "v": v} for k, v in (value.get("values") or {}).items()]
    if not ops:
        raise ValueError("there is nothing in it to write down")
    return ops


async def _asked(app: Dict[str, Any], kept: Dict[str, Any], text: str, ask: maker.Ask) -> Tuple[List[Dict[str, Any]], str]:
    from src import fresh_llm
    holds = "\n".join(f"- list `{n}`, {len(rows)} items, the last ones: {json.dumps(rows[-10:], ensure_ascii=False)[:3000]}" for n, rows in kept["lists"].items())
    holds += "".join(f"\n- value `{k}`: {json.dumps(v, ensure_ascii=False)[:400]}" for k, v in kept["values"].items() if not k.startswith(("things:", "seed:", "fold:")))
    messages = [{"role": "system", "content": _TOLD}, {"role": "user", "content": f"The app is «{app['name']}». Its code:\n```js\n{app['code'][:16_000]}\n```\n\nWhat it keeps now:\n{holds or 'nothing yet'}\n\n"
                                                                                   f"Now it is {datetime.now():%A %Y-%m-%dT%H:%M}.\n\nThe person says: {text}"}]
    for _ in range(2):
        answer, _model = await ask(messages)
        value = fresh_llm.parse_json(answer)
        if isinstance(value, dict) and value.get("ask"):
            raise panels.PanelError(str(value["ask"])[:300], "miniapp.unclear")
        try:
            if not isinstance(value, dict):
                raise ValueError("it is not one JSON value")
            return _ops(value, kept, app["code"]), str(value.get("said") or "").strip().rstrip(".")[:200]
        except (ValueError, AttributeError, TypeError) as exc:
            wrong = str(exc)
            messages += [{"role": "assistant", "content": answer[:3000] or "…"}, {"role": "user", "content": f"That cannot be written: {wrong}. Only the JSON, corrected."}]
    logger.info("miniapps: %r could not be written in %s: %s", text[:200], app["id"], wrong)
    raise panels.PanelError("No he sabido apuntarlo: dilo de otra manera / I could not work out how to note it: say it another way", "miniapp.unclear")


async def tell(app_id: str, text: str, *, owner: str = "", ask: Optional[maker.Ask] = None) -> Dict[str, Any]:
    """Write in the data of an app what a sentence says. `{id, name, said, undo: [operations], model}`."""
    import asyncio
    text = " ".join(str(text or "").split())[:2000]
    if len(text) < 2:
        raise panels.PanelError("Di qué apunto / Say what to note", "miniapp.bad_args")
    app = await asyncio.to_thread(store.get, app_id)
    kept = await asyncio.to_thread(data.read, app_id)
    found = understood(kept, await asyncio.to_thread(_born, app_id, kept), app["name"], text)
    if found:
        ops, said = [_new(found[0], item) for item in found[1]], found[2]
    else:
        ops, said = await _asked(app, kept, text, ask or maker._asker(owner, timeout=180.0, lang=app["lang"]))  # noqa: SLF001
    await asyncio.to_thread(data.write, app_id, ops, who="person")
    store.touched(app_id, "told")                                # nobody has it open: its line and its picture are taken now
    return {"id": app_id, "name": app["name"], "said": said, "undo": _undo(kept, ops), "model": not found}
