"""The shape of a procedure, and how its values, checks and answer are read.

A procedure is data a person can read and edit: parameters, tool steps with checks, and the text of the answer. This module
validates that data and evaluates it; it calls no tool and no model. The checks are the ones `src/assignments.py` uses.

Values inside a step's ``args`` (at any depth)::

    {"$input": "city", "as": "lower"}
    {"$result": "find", "at": "/items/0/id"}                    a list of pointers = the first one that exists
    {"$result": "find", "in": "/items", "where": {"field": "/name", "op": "eq", "value": {"$input": "name"}},
                        "pick": {"by": "/price", "order": "min"}, "at": "/id"}
    {"$result": "read", "after": "Price:", "kind": "money"}     text that follows an anchor
    {"$date": 1, "format": "%Y-%m-%d"}                          days from today
    {"$text": ["order-", {"$input": "n"}]}                      parts joined
    "text with {{city}} or {{find:/items/0/id|es}}"
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, quote_plus

from src import assignments
from src.assignment_schemas import CHECK_OPS
from src.hoard_link.money import parse_amount
from src.hoard_link.text import fold as _fold, slugify

EFFECTS = ("read", "write", "external")
PARAM_TYPES = ("text", "number", "date", "url", "path", "bool", "choice")
STATUSES = ("active", "draft", "disabled")
ORIGINS = ("repetition", "demonstration", "assignment", "manual")
MAX_STEPS = 40
DEFAULT_TIMEOUT_S = 120
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,59}")
_STEP_ID = re.compile(r"[\w.-]{1,60}")
_HOLE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_EACH = re.compile(r"\{\{#each\s+([\w.-]+):(\S*?)(?:\s+limit\s+(\d+))?\s*\}\}(.*?)(?:\{\{else\}\}(.*?))?\{\{/each\}\}", re.S)
_RESULT_HOLE = re.compile(r"[\w.-]+:(/|$)")

MONTHS_ES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")
WORDS = {"un": 1, "uno": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
         "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


class ProcedureError(ValueError):
    """A request that cannot be carried out, worded for whoever made it."""

    def __init__(self, text: str, code: str = "procedures.refused"):
        super().__init__(text)
        self.code = code


class Phrase(str):
    """A sentence that keeps its pattern and its values apart, so the screen can say it in the reader's language."""

    pattern: str
    values: Dict[str, Any]

    def __new__(cls, pattern: str, **values: Any) -> "Phrase":
        made = super().__new__(cls, pattern.format(**values))
        made.pattern, made.values = pattern, {k: v if isinstance(v, (int, float)) else str(v) for k, v in values.items()}
        return made


def said(text: Any) -> List[Any]:
    """``[pattern, values]`` of a sentence or of the error that carries it."""
    text = text.args[0] if isinstance(text, Exception) and text.args else text
    return [text.pattern, text.values] if isinstance(text, Phrase) else [str(text), {}]


class Unresolved(Exception):
    """A value the program needs is not there."""


# ── text and numbers ─────────────────────────────────────────────────────

def fold(value: Any) -> str:
    return re.sub(r"\s+", " ", _fold(value, keep_length=False)).strip()


def number(value: Any) -> Optional[float]:
    """The number a value says ("1.234,50 €", 12, "tres"), or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value).strip()
    if len(text) > 40:
        return None
    if fold(text) in WORDS:
        return float(WORDS[fold(text)])
    if not re.search(r"\d", text):
        return None
    got = parse_amount(text)
    return float(got) if got is not None else None


def same(a: Any, b: Any) -> bool:
    """Equal for the purpose of following a value from one place to another."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        x, y = number(a), number(b)
        return x is not None and x == y
    if isinstance(a, str) and isinstance(b, str):
        return a.strip() == b.strip()
    return a == b


def _must(value: Any) -> float:
    n = number(value)
    if n is None:
        raise Unresolved(f"{value!r} is not a number")
    return n


def _to_number(value: Any) -> Any:
    n = _must(value)
    return int(n) if n == int(n) else n


def _written(value: Any, decimals: Optional[int], *, comma: bool, group: bool, trim: bool = False) -> str:
    n, sep = _must(value), "," if group else ""
    if decimals is None or (trim and n == int(n)):
        text = format(int(n), f"{sep}d") if n == int(n) else format(n, f"{sep}") if group else repr(n)
    else:
        text = format(n, f"{sep}.{decimals}f")
    return text.translate(str.maketrans(",.", ".,")) if comma else text


def _day(value: Any) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    found = re.search(r"(\d{4})-(\d\d)-(\d\d)", str(value))
    if not found:
        raise Unresolved(f"{value!r} is not a date")
    return dt.date(*map(int, found.groups()))


def _moment(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return value
    try:
        return dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return dt.datetime.combine(_day(value), dt.time())


#: How a value is written in an argument or in the answer.
FORMATS: Dict[str, Callable[[Any], Any]] = {
    "text": lambda v: "" if v is None else ("true" if v is True else "false" if v is False else str(v)),
    "lower": lambda v: str(v).lower(), "upper": lambda v: str(v).upper(), "title": lambda v: str(v).title(),
    "sentence": lambda v: str(v)[:1].upper() + str(v)[1:], "plain": fold, "slug": slugify, "url": lambda v: quote(str(v), safe=""),
    "plus": lambda v: quote_plus(str(v)),
    "number": _to_number, "int": lambda v: str(int(round(_must(v)))),
    "es": lambda v: _written(v, 2, comma=True, group=True), "en": lambda v: _written(v, 2, comma=False, group=True),
    "es_trim": lambda v: _written(v, 2, comma=True, group=True, trim=True), "en_trim": lambda v: _written(v, 2, comma=False, group=True, trim=True),
    "comma": lambda v: _written(v, None, comma=True, group=False), "dot": lambda v: _written(v, None, comma=False, group=False),
    "dec1": lambda v: _written(v, 1, comma=False, group=False), "dec1_comma": lambda v: _written(v, 1, comma=True, group=False),
    "dec2": lambda v: _written(v, 2, comma=False, group=False), "dec2_comma": lambda v: _written(v, 2, comma=True, group=False),
    "date_es": lambda v: f"{_day(v).day} de {MONTHS_ES[_day(v).month - 1]}",
    "date_es_year": lambda v: f"{_day(v).day} de {MONTHS_ES[_day(v).month - 1]} de {_day(v).year}",
}
#: Tried in order when the way a value was written is worked out: the first one that explains every case is kept.
TEXT_FORMATS = ("text", "lower", "upper", "title", "sentence", "plain", "slug", "url", "plus")
NUMBER_FORMATS = ("text", "es", "en", "es_trim", "en_trim", "comma", "dot", "dec2_comma", "dec2", "dec1_comma", "dec1", "int")
DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%d/%m", "%d/%m/%y", "%Y-%m-%d", "%H:%M", "%d/%m/%Y %H:%M", "date_es_year", "date_es")


def convert(value: Any, how: str) -> Any:
    if not how:
        return value
    if how.startswith("%"):
        return _moment(value).strftime(how)
    if how == "date":
        return spoken_day(value)
    if how not in FORMATS:
        raise ProcedureError(f"'{how}' is not a known format ({', '.join(FORMATS)}, date or %Y-%m-%d)")
    return FORMATS[how](value)


def spoken_day(value: Any, today: Optional[dt.date] = None) -> str:
    """"mañana", "el viernes", "21/12" or an ISO date, as an ISO date."""
    from src.hoard_link import dates
    today = today or dt.date.today()
    text = fold(value)
    near = {"hoy": 0, "today": 0, "manana": 1, "tomorrow": 1, "pasado manana": 2, "ayer": -1, "yesterday": -1}
    if text in near:
        return (today + dt.timedelta(days=near[text])).isoformat()
    for word in text.split():
        week = dates.weekday_number(word) if len(word) > 3 else None
        if week is not None:
            return dates.next_weekday(today, week).isoformat()
    hits = dates.find_dates(str(value), today=today, loose=True)
    if not hits:
        raise Unresolved(f"{value!r} is not a date")
    return hits[0].date.isoformat()


# ── pointers and text anchors ────────────────────────────────────────────

at = assignments._at

KINDS = {
    "money": r"(?:€|\$|£)\s?\d[\d.,]*|[-−]?\d{1,3}(?:[.,’' \u00a0]\d{3})*(?:[.,]\d{1,2})?(?!\d)\s*(?:€|\$|£|EUR|USD|GBP)?|[-−]?\d+(?:[.,]\d+)?\s*(?:€|\$|£|EUR|USD|GBP)?",
    "number": r"[-−]?\d[\d.,]*", "date": r"\d{4}-\d\d-\d\d|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?", "url": r"https?://[^\s\"'<>)\]]+",
    "id": r"[\w.-]*\d[\w.-]*", "word": r"[^\s,;|]+", "line": r"[^\n]+",
}


def after(text: str, anchor: str, kind: str = "line", nth: int = 1) -> Tuple[bool, Any]:
    """What follows the ``nth`` appearance of ``anchor`` on its line, cut to ``kind``."""
    body = r"\s+".join(re.escape(w) for w in anchor.split())
    found = re.compile(body + r"[^\S\n]*(" + KINDS.get(kind, KINDS["line"]) + ")", re.I)
    for n, hit in enumerate(found.finditer(text), 1):
        if n == nth:
            value = hit.group(1).strip()
            value = value if kind == "line" else value.rstrip(".,;:")
            return bool(value), value
    return False, None


def first_at(payload: Any, pointer: Any) -> Tuple[bool, Any]:
    """``pointer`` is a JSON pointer or a list of them: the first one that exists."""
    for one in ([pointer] if isinstance(pointer, str) else pointer or [""]):
        found, value = at(payload, one)
        if found:
            return True, value
    return False, None


def _compare(op: str, actual: Any, expected: Any) -> bool:
    if op == "eq" and isinstance(actual, str) and isinstance(expected, str):
        return fold(actual) == fold(expected)
    if op == "contains" and isinstance(actual, str):
        return all(w in fold(actual) for w in fold(expected).split())
    if op == "eq":
        return same(actual, expected)
    return assignments._passes({"field": "", "op": op, "expected": expected}, actual)["passed"]


# ── evaluation ───────────────────────────────────────────────────────────

class Env:
    """What a value can refer to: the inputs, the results so far and the clock."""

    def __init__(self, inputs: Mapping[str, Any], results: Optional[Dict[str, Any]] = None, now: Optional[dt.datetime] = None):
        self.inputs, self.results = dict(inputs or {}), results if results is not None else {}
        self.now = now or dt.datetime.now()
        self.values: Dict[str, Any] = {}

    def result(self, sid: str) -> Any:
        if sid not in self.results:
            raise Unresolved(f"step '{sid}' has no result")
        return self.results[sid]


def _figure(value: float) -> Any:
    return int(value) if value == int(value) else round(value, 4)


def _over_list(payload: Any, spec: Mapping[str, Any], env: Env) -> Any:
    """How many items, or the sum or average of one of their figures."""
    items, of = _items(payload, spec, env), spec["of"]
    if of == "count":
        return len(items)
    row = [n for i in items if (n := number(first_at(i, spec.get("at") or "")[1])) is not None]
    if of not in ("sum", "average"):
        raise ProcedureError("of is count, sum or average")
    if of == "average" and not row:
        raise Unresolved("there is nothing to average")
    return _figure(sum(row) / (len(row) if of == "average" else 1))


def _items(payload: Any, spec: Mapping[str, Any], env: Env) -> List[Any]:
    found, items = first_at(payload, spec.get("in") or "")
    if not found or not isinstance(items, list):
        raise Unresolved(f"there is no list at {spec.get('in') or '/'}")
    where = spec.get("where")
    for cond in ([where] if isinstance(where, Mapping) else where or []):
        wanted = resolve(cond.get("value"), env)
        items = [i for i in items if (got := first_at(i, cond.get("field") or ""))[0] and _compare(cond.get("op") or "eq", got[1], wanted)]
    return items


def pick_item(payload: Any, spec: Mapping[str, Any], env: Env) -> Any:
    """The item of a list a ``$result`` with ``in`` points at."""
    items = _items(payload, spec, env)
    order = spec.get("pick") or {}
    if order:
        rated = [(number(first_at(i, order.get("by") or "")[1]), i) for i in items]
        rated = [r for r in rated if r[0] is not None]
        items = [sorted(rated, key=lambda r: r[0], reverse=order.get("order") == "max")[0][1]] if rated else []
    if not items:
        raise Unresolved("no item fits " + json.dumps({k: spec[k] for k in ("in", "where", "pick") if k in spec}, ensure_ascii=False))
    return items[0]


def resolve(value: Any, env: Env) -> Any:
    """``value`` with every reference replaced. `Unresolved` says which one is missing."""
    if isinstance(value, list):
        return [resolve(v, env) for v in value]
    if isinstance(value, str):
        return fill(value, env) if "{{" in value else value
    if not isinstance(value, Mapping):
        return value
    if "$input" in value:
        name = str(value["$input"])
        if name not in env.inputs:
            raise Unresolved(f"the input '{name}' is missing")
        got = env.inputs[name]
        return spoken_day(got, env.now.date()) if value.get("as") == "date" else convert(got, str(value.get("as") or ""))
    if "$date" in value:
        return convert(env.now + dt.timedelta(days=int(value["$date"] or 0)), str(value.get("format") or "%Y-%m-%d"))
    if "$text" in value:
        return "".join(FORMATS["text"](resolve(part, env)) for part in value["$text"])
    if "$sum" in value or "$minus" in value:
        row = [number(resolve(v, env)) for v in value.get("$sum") or value["$minus"]]
        if any(n is None for n in row):
            raise Unresolved("one of the figures to work out is not a number")
        total = sum(row) if "$sum" in value else row[0] - sum(row[1:])
        return convert(_figure(total), str(value.get("as") or ""))
    if "$days" in value:
        gap = (_day(resolve(value["$days"], env)) - env.now.date()).days
        return convert(-gap if value.get("since") else gap, str(value.get("as") or ""))
    if "$result" in value:
        payload = env.result(str(value["$result"]))
        if "of" in value:
            return convert(_over_list(payload, value, env), str(value.get("as") or ""))
        if "in" in value:
            payload = pick_item(payload, value, env)
        if "after" in value:
            text = payload if isinstance(payload, str) else str(first_at(payload, value.get("at") or "")[1] or "")
            found, got = after(text, str(value["after"]), str(value.get("kind") or "line"), int(value.get("nth") or 1))
            if not found:
                raise Unresolved(f"nothing follows '{value['after']}' in the result of '{value['$result']}'")
        else:
            found, got = first_at(payload, value.get("at") or "")
            if not found:
                raise Unresolved(f"the result of '{value['$result']}' has no {value.get('at')}")
        return convert(got, str(value.get("as") or ""))
    return {k: resolve(v, env) for k, v in value.items()}


def _hole(expression: str, env: Env, item: Any = None, index: int = 0) -> str:
    body, _bar, how = (part.strip() for part in expression.partition("|"))
    if body == "#":
        return str(index)
    if body.startswith("."):
        found, got = first_at(item, [p.strip().lstrip(".") for p in body.split(" or ")])
        if not found:
            raise Unresolved(f"an item has no {body[1:]}")
    elif _RESULT_HOLE.match(body):
        sid, _colon, pointer = body.partition(":")
        got = resolve({"$result": sid, "at": [p.strip() for p in pointer.split(" or ")] if pointer else ""}, env)
    elif re.fullmatch(r"today([+-]\d+)?", body):
        got, how = env.now + dt.timedelta(days=int(body[5:] or 0)), how or "%Y-%m-%d"
    elif body in env.values:
        got = env.values[body]
    elif body in env.inputs:
        got = env.inputs[body]
    else:
        raise Unresolved(f"'{body}' is not an input nor a value")
    got = convert(got, how) if how else got
    return json.dumps(got, ensure_ascii=False) if isinstance(got, (dict, list)) else FORMATS["text"](got)


def fill(template: str, env: Env) -> str:
    """A text template with its holes and ``{{#each}}`` blocks filled."""
    def block(match: "re.Match[str]") -> str:
        sid, pointer, limit, body, other = match.groups()
        found, items = first_at(env.result(sid), pointer or "")
        if not found or not isinstance(items, list):
            raise Unresolved(f"the result of '{sid}' has no list at {pointer or '/'}")
        if not items:
            return _HOLE.sub(lambda m: _hole(m.group(1), env), other or "")
        rows = items[:int(limit)] if limit else items
        return "".join(_HOLE.sub(lambda m, i=i, n=n: _hole(m.group(1), env, i, n), body) for n, i in enumerate(rows, 1))
    return _HOLE.sub(lambda m: _hole(m.group(1), env), _EACH.sub(block, template))


def answer_for(answer: Mapping[str, Any], env: Env) -> Mapping[str, Any]:
    """The answer that applies: its own, or the one under ``else`` when its ``when`` does not hold."""
    while answer.get("when") and not holds(answer["when"], env):
        answer = answer.get("else") or {}
    return answer


def answer_text(answer: Mapping[str, Any], env: Env) -> str:
    answer = answer_for(answer, env)
    env.values = {}
    for name, ref in (answer.get("values") or {}).items():
        env.values[name] = resolve(ref, env)
    return fill(str(answer.get("text") or ""), env).strip()


def check(checks: Iterable[Mapping[str, Any]], payload: Any, env: Env) -> List[Dict[str, Any]]:
    """Every check with what was found. ``field`` may be a list of pointers: the first that exists is compared."""
    rows = []
    for raw in checks:
        field = raw.get("field") or ""
        options = [field] if isinstance(field, str) else list(field)
        chosen = next((p for p in options if at(payload, p)[0]), options[0] if options else "")
        try:
            expected = resolve(raw.get("expected"), env)
        except Unresolved as exc:
            rows.append({**raw, "field": chosen, "passed": False, "found": None, "why": str(exc)})
            continue
        one = {"key": raw.get("key") or "", "field": chosen, "op": raw.get("op") or "eq", "expected": expected}
        row = assignments._passes(one, payload)
        if not row["passed"] and one["op"] in ("eq", "contains"):
            found, actual = at(payload, chosen)
            row["passed"] = bool(found and _compare(one["op"], actual, expected))
        rows.append(row)
    return rows


def holds(when: Optional[Mapping[str, Any]], env: Env) -> bool:
    """Whether a step's ``when`` lets it run. A value that is not there counts as absent, not as an error."""
    if not when:
        return True
    try:
        actual = resolve(when.get("value"), env)
        return _compare(when.get("op") or "exists", actual, resolve(when.get("expected"), env))
    except Unresolved:
        return (when.get("op") or "exists") == "ne"


# ── validation ───────────────────────────────────────────────────────────

def walk(value: Any, path: str = "") -> Iterator[Tuple[str, Any]]:
    """(pointer, scalar) of every leaf."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            yield from walk(v, f"{path}/{str(k).replace('~', '~0').replace('/', '~1')}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from walk(v, f"{path}/{i}")
    else:
        yield path, value


def references(value: Any) -> Iterator[Tuple[str, str]]:
    """("input" | "result", name) of everything a value refers to."""
    if isinstance(value, list):
        for v in value:
            yield from references(v)
    elif isinstance(value, str) and "{{" in value:
        for m in _EACH.finditer(value):
            yield "result", m.group(1)
        for m in _HOLE.finditer(_EACH.sub(lambda m: (m.group(4) or "") + (m.group(5) or ""), value)):
            body = m.group(1).partition("|")[0].strip()
            if body == "#" or body.startswith(".") or re.fullmatch(r"today([+-]\d+)?", body):
                continue
            yield ("result", body.partition(":")[0]) if _RESULT_HOLE.match(body) else ("input", body)
    elif isinstance(value, Mapping):
        if "$input" in value:
            yield "input", str(value["$input"])
        if "$result" in value:
            yield "result", str(value["$result"])
        for k, v in value.items():
            if k not in ("$input", "$result"):
                yield from references(v)


def _words(value: Any, limit: int) -> str:
    return re.sub(r"[ \t]+", " ", str(value or "")).strip()[:limit]


def _label(value: Any) -> Dict[str, str]:
    if isinstance(value, str):
        value = {"es": value, "en": value}
    return {k: _words(v, 200) for k, v in value.items() if k in ("es", "en") and v} if isinstance(value, Mapping) else {}


def _params(raw: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in raw or ():
        if not isinstance(p, Mapping) or not _NAME.fullmatch(str(p.get("name") or "")):
            raise ProcedureError("Each parameter needs a name of letters, digits and '_'")
        kind = str(p.get("type") or "text")
        if kind not in PARAM_TYPES:
            raise ProcedureError(f"{p['name']}: type is one of {', '.join(PARAM_TYPES)}")
        if any(o["name"] == p["name"] for o in out):
            raise ProcedureError(f"The parameter '{p['name']}' is repeated")
        out.append({"name": str(p["name"]), "type": kind, "example": p.get("example"), "required": p.get("required", p.get("default") is None) is not False,
                    "default": p.get("default"), "description": _words(p.get("description"), 300),
                    **({"choices": list(p["choices"])} if p.get("choices") else {})})
    return out


def _check_list(raw: Any, where: str, known: Callable[[Any], None]) -> List[Dict[str, Any]]:
    out = []
    for n, c in enumerate(raw or (), 1):
        if not isinstance(c, Mapping) or (c.get("op") or "eq") not in CHECK_OPS:
            raise ProcedureError(f"{where}: check {n} needs field, op ({', '.join(CHECK_OPS)}) and expected")
        field = c.get("field") or ""
        if any(p and not str(p).startswith("/") for p in ([field] if isinstance(field, str) else field)):
            raise ProcedureError(f"{where}: check {n}: field is a JSON pointer such as /result/uri")
        known(c.get("expected"))
        out.append({"key": str(c.get("key") or f"check-{n}"), "field": field, "op": c.get("op") or "eq", "expected": c.get("expected")})
    return out


def _condition(raw: Any, where: str, refs_known: Callable[..., None]) -> Dict[str, Any]:
    if not isinstance(raw, Mapping) or (raw.get("op") or "exists") not in CHECK_OPS:
        raise ProcedureError(f"{where} is {{value, op, expected}}")
    refs_known(raw, where)
    return {"value": raw.get("value"), "op": raw.get("op") or "exists", "expected": raw.get("expected")}


def _answer(raw: Any, refs_known: Callable[..., None], depth: int = 0) -> Dict[str, Any]:
    raw = {"text": raw} if isinstance(raw, str) else dict(raw or {})
    values = raw.get("values") or {}
    refs_known(values, "answer")
    refs_known(str(raw.get("text") or ""), "answer", extra=tuple(values))
    out = {k: v for k, v in (("text", str(raw.get("text") or "")), ("values", values), ("write", bool(raw.get("write")))) if v}
    if raw.get("when") and depth < 6:
        out["when"] = _condition(raw["when"], "answer: when", refs_known)
        out["else"] = _answer(raw.get("else"), refs_known, depth + 1)
    return out


def normalise(doc: Mapping[str, Any]) -> Dict[str, Any]:
    """The document complete and consistent, or a `ProcedureError` that says what is wrong."""
    name = _words(doc.get("name"), 120)
    if not name:
        raise ProcedureError("name is required")
    params = _params(doc.get("params"))
    inputs = {p["name"] for p in params}
    raw_steps = doc.get("steps")
    if not isinstance(raw_steps, (list, tuple)) or not raw_steps:
        raise ProcedureError("steps: at least one step is needed")
    if len(raw_steps) > MAX_STEPS:
        raise ProcedureError(f"steps: at most {MAX_STEPS}")
    seen: List[str] = []

    def refs_known(value: Any, where: str, extra: Sequence[str] = ()) -> None:
        for kind, ref in references(value):
            if kind == "input" and ref not in inputs and ref not in extra:
                raise ProcedureError(f"{where}: '{ref}' is not one of the parameters")
            if kind == "result" and ref not in seen:
                raise ProcedureError(f"{where}: '{ref}' is a later or unknown step")

    steps = []
    for n, s in enumerate(raw_steps, 1):
        if not isinstance(s, Mapping):
            raise ProcedureError(f"steps: step {n} is not an object")
        sid = str(s.get("id") or f"step-{n}")
        if not _STEP_ID.fullmatch(sid) or sid in seen:
            raise ProcedureError(f"steps: step {n} needs an id of its own (letters, digits, '.', '-', '_')")
        tool, app = str(s.get("tool") or "").strip(), str(s.get("app") or "").strip()
        if not tool:
            raise ProcedureError(f"{sid}: tool is required")
        args = s.get("args") if s.get("args") is not None else s.get("arguments") or {}
        if not isinstance(args, Mapping):
            raise ProcedureError(f"{sid}: args is an object")
        refs_known(args, sid)
        effect = str(s.get("effect") or "") or effect_of(tool, args, app)
        if effect not in EFFECTS:
            raise ProcedureError(f"{sid}: effect is one of {', '.join(EFFECTS)}")
        row: Dict[str, Any] = {"id": sid, "label": _label(s.get("label")), "tool": tool, "args": json.loads(json.dumps(args, ensure_ascii=False)),
                               "effect": effect, "timeout_s": max(1, min(3600, int(s.get("timeout_s") or DEFAULT_TIMEOUT_S))), "checks": []}
        if app:
            row["app"] = app
        if s.get("confirm"):
            row["confirm"] = True
        for gate in ("when", "unless"):
            if s.get(gate):
                row[gate] = _condition(s[gate], f"{sid}: {gate}", refs_known)
        rehearse = s.get("rehearse")
        if rehearse:
            if not isinstance(rehearse, Mapping) or not isinstance(rehearse.get("args", {} if rehearse.get("tool") else None), Mapping):
                raise ProcedureError(f"{sid}: rehearse is {{\"args\": {{…}}, \"tool\": the one that rehearses it, when it is another}}")
            refs_known(rehearse, f"{sid}: rehearse")
            row["rehearse"] = {"args": dict(rehearse.get("args") or {}), **({"tool": _words(rehearse["tool"], 200)} if rehearse.get("tool") else {})}
        row["checks"] = _check_list(s.get("checks"), sid, lambda v, w=sid: refs_known(v, w))
        seen.append(sid)
        steps.append(row)
    answer = _answer(doc.get("answer"), refs_known)
    phrases: List[str] = []
    for phrase in doc.get("phrases") or ():
        text = _words(phrase, 4000)
        unknown = [h for h in re.findall(r"\{(\w+)\}", text) if h not in inputs]
        if unknown:
            raise ProcedureError(f"The phrase '{text[:60]}' uses {{{unknown[0]}}}, which is not a parameter")
        if text and text not in phrases:
            phrases.append(text)
    return {"name": name, "intent": _words(doc.get("intent"), 500), "phrases": phrases[:40], "params": params, "steps": steps, "answer": answer}


def inputs_for(doc: Mapping[str, Any], given: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The inputs of a run: given values in their type, defaults filled in."""
    given, out, missing = dict(given or {}), {}, []
    for p in doc["params"]:
        value = given.pop(p["name"], None)
        if value in (None, ""):
            value = p.get("default")
        if value in (None, ""):
            if p["required"]:
                missing.append(p["name"])
            continue
        if p["type"] == "number":
            if number(value) is None:
                raise ProcedureError(f"{p['name']} has to be a number")
            value = _to_number(value)
        elif p["type"] == "bool" and not isinstance(value, bool):
            value = fold(value) in ("1", "true", "si", "yes", "on")
        elif p["type"] == "choice" and p.get("choices"):
            hit = next((c for c in p["choices"] if fold(c) == fold(value)), None)
            if hit is None:
                raise ProcedureError(f"{p['name']} is one of {', '.join(map(str, p['choices']))}")
            value = hit
        out[p["name"]] = value
    if missing:
        raise ProcedureError("Missing: " + ", ".join(missing), "procedures.missing_input")
    if given:
        raise ProcedureError("Not a parameter of this procedure: " + ", ".join(map(str, given)))
    return out


# ── what a step does to the world ────────────────────────────────────────

_EXTERNAL = re.compile(r"(?:^|_)(send|reply|forward|post|publish|tweet|buy|purchase|order|checkout|pay|delete|remove|purge|erase|"
                       r"submit|book|cancel|transfer|enviar|publicar|comprar|pagar|borrar|eliminar|reservar)(?:_|$)")
_READ = re.compile(r"(?:^|_)(list|get|search|find|read|view|show|status|check|query|lookup|fetch|describe|preview|count|stats|browse|summary|"
                   r"history|recent|snapshot|inspect|info|fields)(?:_|$)")


def _read_effects() -> frozenset:
    from src.tool_capabilities import ToolEffect as E
    return frozenset({E.READ_PUBLIC, E.READ_PRIVATE, E.READ_WORKSPACE, E.BROKERED_NETWORK_READ, E.NETWORK_EGRESS})


def effect_of(tool: str, args: Any = None, app: str = "") -> str:
    """`read`, `write`, or `external` for what cannot be taken back: sending, buying, deleting, publishing."""
    from src.tool_capabilities import ToolEffect, capabilities_for_action
    action = str(args.get("action") or "") if isinstance(args, Mapping) else ""
    short = f"{tool.rsplit('__', 1)[-1]}_{action}".lower().strip("_")
    annotated = None
    if not app:
        caps = capabilities_for_action(tool, json.dumps(args, ensure_ascii=False, default=str) if isinstance(args, Mapping) else "")
        if caps.known:
            changes = caps.effects - _read_effects()
            if not changes:
                return "read"
            return "external" if ToolEffect.DESTRUCTIVE in caps.effects or _EXTERNAL.search(short) else "write"
        annotated = _annotated_read(tool)
    if annotated:
        return "read"
    if _EXTERNAL.search(short):
        return "external"
    return "read" if annotated is None and _READ.search(short) else "write"


def _annotated_read(tool: str) -> Optional[bool]:
    """What the app itself declares about the tool, or None when it says nothing."""
    try:
        from src.tool_utils import get_mcp_manager
        _mcp, server, name = tool.split("__", 2)
        row = next(t for t in get_mcp_manager()._tools.get(server, []) if t.get("name") == name)
    except Exception:  # noqa: BLE001 - no manager, no such tool: it declares nothing
        return None
    notes = row.get("annotations")
    hint = notes.get("readOnlyHint") if isinstance(notes, Mapping) else getattr(notes, "readOnlyHint", None)
    return hint if isinstance(hint, bool) else None


__all__ = ["ProcedureError", "Unresolved", "Env", "normalise", "inputs_for", "resolve", "check", "holds", "answer_for", "answer_text", "fill", "effect_of",
           "same", "number", "fold", "at", "first_at", "after", "walk", "references", "convert", "spoken_day", "FORMATS", "TEXT_FORMATS",
           "NUMBER_FORMATS", "DATE_FORMATS", "KINDS", "STATUSES", "ORIGINS", "EFFECTS"]
