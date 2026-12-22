"""From solved cases to a program: what is constant, what comes from the request and what comes from an earlier answer.

Every argument and every value of the answer has to be explained in all the cases by one readable reference: a parameter found
in the request, a field of an earlier result (at a fixed place, or the item of a list that fits a condition), a day counted
from today, or rules that read a page. What nothing explains is said, and nothing is compiled. The program is then replayed
against the stored cases, with their own answers in place of the tools, before anybody uses it.
"""
from __future__ import annotations

import datetime as dt
import difflib
import json
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.procedures import pages as page_rules
from src.procedures.program import (Phrase, DATE_FORMATS, NUMBER_FORMATS, TEXT_FORMATS, Env, ProcedureError, Unresolved, at, after, convert, first_at,
                                    fold, normalise, number, pick_item, same, spoken_day, walk)
from src.procedures.trace import Said, numbers_in, signature, useful

PAGE_TOOLS = ("web_fetch",)
MIN_CASES = 3
_NARRATIVE = frozenset("reason why description note purpose explanation thought rationale comment intent motivo".split())
_SIZES = frozenset("limit max_results top_k count page_size max n num results per_page k max_chars".split())
_PLAIN_KEYS = {"q": "query", "content": "text", "value": "value", "input": "text"}
_SUPERLATIVE = re.compile(r"\b(mas barat|barat|cheap|lowest|menor|minim|min\b|mas car|highest|mayor|maxim|mejor|best|mas alt|mas baj|mas reciente|latest|newest)")
_TOKEN = re.compile(r"https?://[^\s)\]>\"']+|\d(?:[\d.,:/-]*\d)?|\w+|\s+|[^\w\s]")
_LEAVES = 20_000


class CannotCompile(ProcedureError):
    def __init__(self, text: str):
        super().__init__(text, "procedures.cannot_compile")


def _norm(value: Any) -> str:
    return re.sub(r"[\W_]+", " ", fold(value)).strip()


def _exact(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b or (not isinstance(a, bool) and not isinstance(b, bool) and isinstance(a, (int, float)) and isinstance(b, (int, float)) and a == b)


def _day_of(case: Mapping[str, Any]) -> dt.datetime:
    return dt.datetime.fromtimestamp(float(case["at"]))


def written_as(source: Sequence[Any], wanted: Sequence[Any], days: Sequence[dt.datetime]) -> Optional[str]:
    """The format that turns every source value into the wanted one: "" when they are already equal, None when there is none."""
    if any(isinstance(w, Said) and s not in w for s, w in zip(source, wanted)):
        return None
    known = [(s, w, d) for s, w, d in zip(source, wanted, days) if not isinstance(w, Said)]
    source, wanted, days = [k[0] for k in known], [k[1] for k in known], [k[2] for k in known]
    if all(_exact(s, w) for s, w in zip(source, wanted)):
        return ""
    if any(s is None for s in source):
        return None
    if all(isinstance(w, (int, float)) and not isinstance(w, bool) for w in wanted):
        return "number" if all(number(s) is not None and number(s) == float(w) for s, w in zip(source, wanted)) else None
    options = [*(NUMBER_FORMATS if all(number(s) is not None for s in source) else ()), *TEXT_FORMATS, "plus", *DATE_FORMATS]
    for how in options:
        try:
            if all(convert(s, how) == w for s, w in zip(source, wanted)):
                return how
        except (Unresolved, ProcedureError, ValueError, TypeError, OverflowError):
            continue
    try:
        if all(spoken_day(s, d.date()) == w for s, w, d in zip(source, wanted, days)):
            return "date"
    except (Unresolved, ValueError):
        pass
    return None


def _near_enough(source: Any, wanted: Any) -> bool:
    """A cheap test before trying the formats."""
    if isinstance(wanted, Said):
        return source in wanted
    if same(source, wanted):
        return True
    if isinstance(source, bool) or source is None or isinstance(wanted, bool):
        return False
    a, b = number(source), number(wanted)
    if a is not None and b is not None:
        return a == b or round(a, 2) == b or round(a) == b or round(a, 1) == b
    if isinstance(source, str) and isinstance(wanted, str):
        if _norm(source) == _norm(wanted):
            return True
        return bool(re.match(r"\d{4}-\d\d-\d\d", source)) and bool(re.search(r"\d", wanted)) and len(wanted) < 40
    return False


def _with(ref: Dict[str, Any], how: str) -> Dict[str, Any]:
    return {**ref, "as": how} if how else ref


def as_hole(ref: Any) -> Optional[str]:
    """The ``{{…}}`` form of a reference, or None when it only fits as an object."""
    if not isinstance(ref, Mapping):
        return None
    how = f"|{ref['as']}" if ref.get("as") and ref["as"] != "text" else ""
    if "$input" in ref:
        return "{{" + ref["$input"] + how + "}}"
    if "$date" in ref:
        return "{{today" + (f"{ref['$date']:+d}" if ref["$date"] else "") + f"|{ref.get('format') or '%Y-%m-%d'}" + "}}"
    if set(ref) <= {"$result", "at", "as"}:
        spots = ref.get("at") or ""
        return "{{" + ref["$result"] + ":" + (spots if isinstance(spots, str) else " or ".join(spots)) + how + "}}"
    return None


def align(texts: Sequence[str]) -> List[Any]:
    """Literal strings and variable regions (a list with each text's part), in order."""
    split = [_TOKEN.findall(t) for t in texts]
    base, maps = split[0], []
    for other in split[1:]:
        found: Dict[int, int] = {}
        for a, b, size in difflib.SequenceMatcher(None, base, other, autojunk=False).get_matching_blocks():
            found.update({a + i: b + i for i in range(size)})
        maps.append(found)
    out: List[Any] = []
    cursor = [0] * len(texts)

    def region(ends: List[int]) -> None:
        parts = ["".join(split[i][cursor[i]:ends[i]]) for i in range(len(texts))]
        if any(parts):
            out.append(parts)

    for n, token in enumerate(base):
        if not all(n in m for m in maps):
            continue
        spots = [n, *(m[n] for m in maps)]
        region(spots)
        if out and isinstance(out[-1], str):
            out[-1] += token
        else:
            out.append(token)
        cursor = [s + 1 for s in spots]
    region([len(s) for s in split])
    # values of several words: a gap of spaces or one stray mark between two regions belongs to the value
    joined: List[Any] = []
    for part in out:
        if (isinstance(part, list) and len(joined) >= 2 and isinstance(joined[-1], str) and isinstance(joined[-2], list)
                and (not joined[-1].strip() or re.fullmatch(r"\s*[-/&+']\s*|\s\w{1,3}\s", joined[-1]))):
            gap = joined.pop()
            joined[-1] = [a + gap + b for a, b in zip(joined[-1], part)]
        else:
            joined.append(part)
    return joined


class Compiler:
    def __init__(self, cases: Sequence[Mapping[str, Any]], steps: Optional[Sequence[List[Dict[str, Any]]]] = None):
        self.cases = list(cases)
        self.steps = [list(s) for s in steps] if steps is not None else [useful(c) for c in self.cases]
        self.days = [_day_of(c) for c in self.cases]
        self.params: Dict[str, Dict[str, Any]] = {}
        self.ids: List[str] = []
        self.fields: Dict[int, Dict[str, Any]] = {}
        self.notes: List[str] = []
        self._pages: Dict[Tuple[int, int], Optional[page_rules.Page]] = {}
        self._loose = False

    # ── sources ──────────────────────────────────────────────────────────

    def _surfaces(self, values: Sequence[Any]) -> Optional[List[str]]:
        """How each case's request says its value."""
        out = []
        for case, value, day in zip(self.cases, values, self.days):
            if isinstance(value, bool) or value is None or value == "":
                return None
            request = case["request"]
            spans = [(m.start(), m.end()) for m in re.finditer(r"\S+", request)]
            target, n, is_day = _norm(value), number(value), isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", value)
            hit = None
            for size in range(min(12, len(spans)), 0, -1):
                for i in range(len(spans) - size + 1):
                    raw = request[spans[i][0]:spans[i + size - 1][1]].strip(" ,;:¿?¡!()[]{}\"'«»“”")
                    raw = raw[:-1] if raw.endswith(".") else raw
                    if not raw:
                        continue
                    if (target and _norm(raw) == target) or (n is not None and size == 1 and number(raw) == n):
                        hit = raw
                    elif is_day and size <= 4:
                        try:
                            hit = raw if spoken_day(raw, day.date()) == value else None
                        except (Unresolved, ValueError):
                            hit = None
                    if hit:
                        break
                if hit:
                    break
            if not hit:
                return None
            out.append(hit)
        return out

    def _name(self, key: str) -> str:
        base = re.sub(r"\W+", "_", _PLAIN_KEYS.get(key, key)).strip("_").lower() or "value"
        base = f"v_{base}" if base[0].isdigit() else base
        name, n = base, 2
        while name in self.params:
            name, n = f"{base}_{n}", n + 1
        return name

    def _from_input(self, values: Sequence[Any], upto: int, key: str) -> Optional[Dict[str, Any]]:
        found = self._surfaces(values)
        if not found or len({fold(f) for f in found}) == 1:
            return None
        how = written_as(found, values, self.days)
        if how is None:
            if not all(_norm(f) == _norm(v) for f, v in zip(found, values)):
                return None
            how = ""
            self._loose = True
        for name, p in self.params.items():
            if [fold(s) for s in p["surfaces"]] == [fold(f) for f in found]:
                return _with({"$input": name}, how)
        kind = ("date" if how == "date" else "url" if all(re.match(r"https?://", f) for f in found) else
                "number" if all(number(f) is not None and re.fullmatch(r"[\d.,]+", f) for f in found) else "text")
        name = self._name(key)
        self.params[name] = {"surfaces": found, "type": kind}
        return _with({"$input": name}, "" if kind == "number" and how == "number" else how)

    def _payloads(self, k: int) -> List[Any]:
        return [s[k]["payload"] for s in self.steps]

    def _page(self, c: int, k: int) -> Optional[page_rules.Page]:
        if (c, k) not in self._pages:
            step = self.steps[c][k]
            seen = (step.get("pages") or [None])[-1] if step["tool"] in PAGE_TOOLS else None
            self._pages[(c, k)] = page_rules.Page(seen["body"], seen["url"]) if seen else None
        return self._pages[(c, k)]

    def _from_page(self, values: Sequence[Any], k: int, key: str) -> Optional[Dict[str, Any]]:
        found = [self._page(c, k) for c in range(len(self.cases))]
        if any(p is None for p in found) or any(isinstance(v, bool) or v is None for v in values):
            return None
        sure = [i for i, v in enumerate(values) if not isinstance(v, Said)]
        spec = page_rules.learn([found[i] for i in sure], [values[i] for i in sure], most=3 if len(sure) == len(values) else 12)    # type: ignore[misc]
        if spec is None:
            return None
        if len(sure) < len(values):
            good = [r for r in spec["rules"] if all(page_rules.read_field(p, {"kind": spec["kind"], "rules": [r]}) in v       # type: ignore[arg-type]
                                                    for p, v in zip(found, values) if isinstance(v, Said))]
            if not good:
                return None
            spec = {**spec, "rules": good[:3]}
        mine = self.fields.setdefault(k, {})
        name = next((n for n, s in mine.items() if s == spec), "")
        if not name:
            rule = spec["rules"][0]
            near = next((r["near"] for r in spec["rules"] if "near" in r), "")
            marks = re.findall(r"[#.]([A-Za-z][\w-]*)|=\"([^\"]+)\"", str(rule.get("css") or ""))
            hint = key or str(rule.get("at") or rule.get("json") or rule.get("meta") or near or next((a or b for a, b in marks), "")).replace(":", "/").rstrip("/").split("/")[-1]
            base = re.sub(r"\W+", "_", fold(hint)).strip("_")[:30] or ("price" if spec["kind"] == "money" else spec["kind"])
            name, n = base, 2
            while name in mine:
                name, n = f"{base}_{n}", n + 1
        read = [page_rules.read_field(p, spec) for p in found]        # type: ignore[arg-type]
        how = written_as(read, values, self.days)
        if how is None:
            return None
        mine[name] = spec
        return _with({"$result": self.ids[k], "at": f"/fields/{name}"}, how)

    def _fixed(self, values: Sequence[Any], k: int, key: str) -> List[Tuple[int, Dict[str, Any]]]:
        """Fields at the same place of the k-th answer in every case, with a cost: the lower the better."""
        payloads, out = self._payloads(k), []
        for n, (pointer, value) in enumerate(walk(payloads[0])):
            if n > _LEAVES:
                break
            if not _near_enough(value, values[0]):
                continue
            row = [value]
            for payload, wanted in zip(payloads[1:], values[1:]):
                found, got = at(payload, pointer)
                if not found or not _near_enough(got, wanted):
                    break
                row.append(got)
            if len(row) < len(values):
                continue
            how = written_as(row, values, self.days)
            if how is None:
                continue
            parts = pointer.split("/")[1:]
            cost = len(parts) + 4 * any(p.isdigit() and p != "0" for p in parts) + (0 if parts and _norm(key) and _norm(key) in _norm(parts[-1]) else 2) + (how != "")
            out.append((cost, _with({"$result": self.ids[k], "at": pointer}, how)))
        return sorted(out, key=lambda r: r[0])

    def _lists(self, payload: Any, path: str = "", depth: int = 0) -> Iterable[Tuple[str, List[Any]]]:
        if depth > 6:
            return
        if isinstance(payload, list):
            if payload and all(isinstance(i, dict) for i in payload):
                yield path, payload
            for i, v in enumerate(payload[:1]):
                yield from self._lists(v, f"{path}/{i}", depth + 1)
        elif isinstance(payload, dict):
            for key, v in payload.items():
                yield from self._lists(v, f"{path}/{str(key).replace('~', '~0').replace('/', '~1')}", depth + 1)

    def _chosen(self, values: Sequence[Any], k: int, key: str) -> Optional[Dict[str, Any]]:
        """The value belongs to an item of a list: the rule that picks that item in every case."""
        payloads = self._payloads(k)
        asks_extreme = all(_SUPERLATIVE.search(fold(c["request"])) for c in self.cases)
        for spot, _items in self._lists(payloads[0]):
            lists = [at(p, spot)[1] for p in payloads]
            if not all(isinstance(rows, list) and rows and all(isinstance(i, dict) for i in rows) for rows in lists):
                continue
            leaves = [q for q, v in walk(lists[0][0])]
            wanted_at = []
            for q in dict.fromkeys(q for item in lists[0][:200] for q, v in walk(item) if _near_enough(v, values[0])):
                hits = [{j for j, item in enumerate(rows) if _near_enough(at(item, q)[1], v)} for rows, v in zip(lists, values)]
                if all(hits):
                    wanted_at.append((q.count("/") + (0 if _norm(key) and _norm(key) in _norm(q) else 2), q, hits))
            for _cost, q, hits in sorted(wanted_at, key=lambda w: w[0]):
                first = [min(h) for h in hits]
                source = [at(rows[j], q)[1] for rows, j in zip(lists, first)]
                how = written_as(source, values, self.days)
                if how is None:
                    continue
                base = _with({"$result": self.ids[k], "in": spot, "at": q}, how)
                filters: List[Optional[Dict[str, Any]]] = []
                for op in ("eq", "contains"):
                    for name in self.params:
                        filters += [{"field": f, "op": op, "value": {"$input": name}} for f in leaves if not f.endswith(q) or op == "contains"]
                constants = [{"field": f, "op": "eq", "value": got[0]} for f in leaves
                             for got in [[at(rows[j], f)[1] for rows, j in zip(lists, first)]]
                             if got[0] is not None and all(_exact(g, got[0]) for g in got) and not all(at(i, f)[1] == got[0] for rows in lists for i in rows)]
                orders = [{"by": f, "order": o} for f in leaves if all(number(at(i, f)[1]) is not None for rows in lists for i in rows[:50]) for o in ("min", "max")]
                always_first = all(0 in h for h in hits)
                several = sum(len(rows) > 1 for rows in lists) >= min(2, len(lists))
                ways: List[Tuple[Any, Any]] = [(f, None) for f in filters if f["op"] == "eq"]         # type: ignore[index]
                if asks_extreme:
                    ways += [(None, o) for o in orders] + [(f, o) for f in filters for o in orders]
                if always_first and not asks_extreme:
                    ways.append((None, None))
                ways += [(f, None) for f in filters if f["op"] == "contains"]                        # type: ignore[index]
                ways += [(c, None) for c in constants]
                if several and not asks_extreme:
                    ways += [(None, o) for o in orders] + [(f, o) for f in filters for o in orders]
                if always_first:
                    ways.append((None, None))
                for where, order in ways[:400]:
                    ref = {**base, **({"where": where} if where else {}), **({"pick": order} if order else {})}
                    if all(self._picks(ref, c, rows, h) for c, (rows, h) in enumerate(zip(lists, hits))):
                        if where is None and order is None:
                            return _with({"$result": self.ids[k], "at": f"{spot}/0{q}"}, how)
                        return ref
        return None

    def _picks(self, ref: Mapping[str, Any], c: int, rows: List[Any], hits: set) -> bool:
        try:
            item = pick_item(rows, {"in": "", **{key: ref[key] for key in ("where", "pick") if key in ref}}, self._env(c))
        except (Unresolved, ProcedureError):
            return False
        return any(item is rows[j] for j in hits)

    def _anchored(self, values: Sequence[Any], k: int) -> Optional[Dict[str, Any]]:
        """The value follows the same words in every text answer."""
        payloads, spot = self._payloads(k), ""
        if all(isinstance(p, dict) and isinstance(p.get("text"), str) for p in payloads):
            payloads, spot = [p["text"] for p in payloads], "/text"
        if not all(isinstance(p, str) for p in payloads) or any(isinstance(v, bool) or v is None or len(str(v)) < 1 for v in values):
            return None
        b = next(i for i, v in enumerate(values) if not isinstance(v, Said))
        kind = {"url": "url", "date": "date", "money": "money", "number": "number"}.get(page_rules.kind_of([values[b]]), "line")
        for m in list(re.finditer(r"(?<!\w)" + re.escape(str(values[b])) + r"(?!\w)", payloads[b]))[:30]:
            before = payloads[b][payloads[b].rfind("\n", 0, m.start()) + 1:m.start()]
            words = before.split()
            for size in range(1, min(5, len(words)) + 1):
                anchor = " ".join(words[-size:])
                if not re.search(r"\w", anchor):
                    continue
                for how_far in dict.fromkeys((kind, "word", "line")):
                    row = [after(p, anchor, how_far)[1] for p in payloads]
                    how = written_as(row, values, self.days)
                    if how is not None:
                        return _with({"$result": self.ids[k], **({"at": spot} if spot else {}), "after": anchor, "kind": how_far}, how)
        return None

    def _from_results(self, values: Sequence[Any], upto: int, key: str) -> Optional[Dict[str, Any]]:
        best: List[Tuple[int, Dict[str, Any]]] = []
        for back, k in enumerate(range(upto - 1, -1, -1)):
            if any(isinstance(p, (str, type(None))) or (isinstance(p, dict) and set(p) == {"text"}) for p in self._payloads(k)):
                ref = self._from_page(values, k, key) or (None if self.fields.get(k) else self._anchored(values, k))
                if ref:
                    best.append((3 + back, ref))
                continue
            fixed = self._fixed(values, k, key)
            if fixed and not any(p.isdigit() for p in fixed[0][1]["at"].split("/")):
                best.append((fixed[0][0] + back, fixed[0][1]))
                continue
            chosen = self._chosen(values, k, key)
            if chosen:
                best.append((4 + back, chosen))
            elif fixed:
                best.append((fixed[0][0] + back, fixed[0][1]))
        if not best:
            return None
        return min(best, key=lambda b: b[0])[1]

    def _from_date(self, values: Sequence[Any], constant: bool = False) -> Optional[Dict[str, Any]]:
        if not all(isinstance(v, str) and 4 <= len(v) <= 25 for v in values):
            return None
        for form in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y%m%d", "%Y-%m-%dT00:00:00", "%Y-%m-%dT23:59:59", "%Y-%m-%d 00:00", "%Y-%m-%d 23:59", "%Y-%m"):
            try:
                read = [dt.datetime.strptime(v, form) for v in values]
            except ValueError:
                continue
            gaps = {(r.date() - d.date()).days for r, d in zip(read, self.days)} if form != "%Y-%m" else \
                {0 if (r.year, r.month) == (d.year, d.month) else 999 for r, d in zip(read, self.days)}
            if len(gaps) != 1:
                continue
            gap = gaps.pop()
            if abs(gap) > 366:
                continue
            if constant and gap and not all(re.search(r"\b(manana|tomorrow|ayer|yesterday|semana|week|dias|days|proxim|next)", fold(c["request"])) for c in self.cases):
                continue
            return {"$date": gap, "format": form}
        return None

    def _env(self, c: int) -> Env:
        return Env({n: p["surfaces"][c] for n, p in self.params.items()}, {sid: self._shown(c, k) for k, sid in enumerate(self.ids)}, self.days[c])

    def _shown(self, c: int, k: int) -> Any:
        """The answer a step gives in the program: the page's fields once the step reads by rules."""
        if self.fields.get(k) and (page := self._page(c, k)) is not None:
            return {"ok": True, "url": page.url, "title": page.title, "fields": {n: page_rules.read_field(page, s) for n, s in self.fields[k].items()}}
        return self.steps[c][k]["payload"]

    # ── arguments ────────────────────────────────────────────────────────

    def explain(self, values: Sequence[Any], upto: int, key: str, parts: bool = True) -> Any:
        """One value or reference that gives every case its own. `Unresolved` when there is none."""
        if len(self.cases) == 1:
            return self._alone(values[0], upto, key)
        if all(_exact(v, values[0]) for v in values):
            return self._from_date(values, constant=True) or values[0]
        ref = self._from_input(values, upto, key) or self._from_results(values, upto, key) or self._from_date(values)
        if ref is not None:
            return ref
        if parts and all(isinstance(v, str) for v in values):
            made = self._pieces(values, upto, key)
            if made is not None:
                return made
        raise Unresolved(", ".join(json.dumps(v, ensure_ascii=False, default=str)[:60] for v in values))

    def _alone(self, value: Any, upto: int, key: str) -> Any:
        """With a single case (a correction): an input or an earlier result when the value is one, otherwise the value itself."""
        if isinstance(value, bool) or value in (None, ""):
            return value
        for name, p in self.params.items():
            how = written_as(p["surfaces"], [value], self.days)
            if how is not None or _norm(p["surfaces"][0]) == _norm(value):
                return _with({"$input": name}, how or "")
        telling = len(str(value)) >= 4 or key.lower().endswith(("id", "uri", "ref", "key", "code")) or bool(re.search(r"\d", str(value)) and re.search(r"[A-Za-z]", str(value)))
        ref = self._from_results([value], upto, key) if telling else None
        if ref is not None:
            return ref
        made = self._from_date([value], constant=True)
        if made is not None:
            return made
        if isinstance(value, str) and any(len(str(p["surfaces"][0])) >= 3 and fold(p["surfaces"][0]) in fold(value) for p in self.params.values()):
            for name, p in self.params.items():
                value = re.sub(r"(?<!\w)" + re.escape(str(p["surfaces"][0])) + r"(?!\w)", lambda _m, n=name: "{{" + n + "}}", value, flags=re.I)
        return value

    def _pieces(self, values: Sequence[str], upto: int, key: str) -> Any:
        pieces = align(values)
        if not any(isinstance(p, str) and p.strip() for p in pieces):
            return None
        refs: List[Any] = []
        for piece in pieces:
            if isinstance(piece, str):
                refs.append(piece)
                continue
            if not all(p.strip() for p in piece):
                return None
            try:
                refs.append(self.explain([p.strip() for p in piece], upto, key, parts=False))
            except Unresolved:
                return None
        return join(refs)

    def _unify(self, values: Sequence[Any], upto: int, key: str, where: str) -> Any:
        present = [v for v in values if v is not _ABSENT]
        if len(present) < len(values):
            if 2 * len(present) > len(values) and all(_exact(v, present[0]) or v == present[0] for v in present):
                return present[0]
            return _ABSENT
        if all(isinstance(v, dict) for v in values):
            out = {}
            for name in dict.fromkeys(k for v in values for k in v):
                got = self._unify([v.get(name, _ABSENT) for v in values], upto, name, f"{where}.{name}")
                if got is not _ABSENT:
                    out[name] = got
            return out
        if all(isinstance(v, list) for v in values) and len({len(v) for v in values}) == 1:
            return [self._unify([v[i] for v in values], upto, key, f"{where}[{i}]") for i in range(len(values[0]))]
        try:
            return self.explain(values, upto, key)
        except Unresolved as exc:
            if key.lower() in _NARRATIVE:
                return values[-1]
            if key.lower() in _SIZES and all(isinstance(v, int) for v in values):
                return max(values)
            raise CannotCompile(Phrase("{where} changes and comes neither from the request nor from an earlier result ({value})", where=where, value=exc)) from None

    # ── checks ───────────────────────────────────────────────────────────

    def _checks(self, k: int, uses: List[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        shown = [self._shown(c, k) for c in range(len(self.cases))]
        out: List[Dict[str, Any]] = []

        def add(field: Any, op: str, expected: Any = None) -> None:
            row = {"key": f"{(field if isinstance(field, str) else field[0]) or '/'} {op}", "field": field, "op": op, "expected": expected}
            if not any(o["field"] == field and o["op"] == op for o in out):
                out.append(row)

        kinds = {type(p) for p in shown}
        if len(kinds) == 1 and kinds <= {dict, list}:
            add("", "type", "object" if kinds == {dict} else "list")
        for name in ("ok", "status", "state", "success"):
            got = [p.get(name) if isinstance(p, dict) else None for p in shown]
            if got[0] is not None and not isinstance(got[0], (dict, list)) and all(_exact(g, got[0]) for g in got):
                add(f"/{name}", "eq", got[0])
        for ref in uses:
            if "in" in ref:
                add(ref["in"], "min_items", 1)
                continue
            if "after" in ref:
                add(ref.get("at") or "", "contains", ref["after"])
                continue
            spot = ref.get("at") or ""
            got = [first_at(p, spot)[1] for p in shown]
            if all(isinstance(g, (int, float)) and not isinstance(g, bool) for g in got):
                add(spot, "type", "number")
                if min(got) >= 0:
                    counts = all(g == int(g) for g in got)
                    add(spot, "between", [0 if counts or not min(got) else round(min(got) / 20, 4), round(max(max(got), 1) * (1000 if counts else 20), 4)])
            elif all(isinstance(g, str) for g in got):
                add(spot, "type", "text")
                add(spot, "exists")
            elif all(isinstance(g, list) for g in got):
                add(spot, "type", "list")
        if isinstance(shown[0], dict):
            for name, p in self.params.items():
                for field, value in shown[0].items():
                    if isinstance(value, (str, int, float)) and not isinstance(value, bool) and all(
                            isinstance(s, dict) and s.get(field) is not None and _norm(s[field]) == _norm(p["surfaces"][c]) for c, s in enumerate(shown)):
                        add(f"/{field}", "eq", {"$input": name})
        return out

    # ── the program ──────────────────────────────────────────────────────

    def _step_id(self, tool: str) -> str:
        short = "page" if tool in PAGE_TOOLS else tool.rsplit("__", 1)[-1]
        owner = tool.split("__")[1] if tool.count("__") >= 2 else ""
        words = [w for w in re.split(r"[^A-Za-z0-9]+", short) if w and w.lower() not in re.split(r"[^a-z0-9]+", owner.lower())]
        base = "_".join(words)[:32].lower() or "step"
        name, n = base, 2
        while name in self.ids:
            name, n = f"{base}_{n}", n + 1
        return name

    def build(self, name: str = "") -> Dict[str, Any]:
        first = self.steps[0]
        if any(signature(s) != signature(first) for s in self.steps):
            raise CannotCompile("The cases do not use the same tools in the same order")
        if any(s.get("too_large") for steps in self.steps for s in steps):
            raise CannotCompile("An answer is too large to learn from")
        rows: List[Dict[str, Any]] = []
        for k, step in enumerate(first):
            args = self._unify([s[k]["args"] for s in self.steps], k, "", self._step_id(step["tool"]))
            self.ids.append(self._step_id(step["tool"]))
            took = max(s[k].get("ms") or 0 for s in self.steps)
            effect = "external" if any(s[k]["effect"] == "external" for s in self.steps) else step["effect"]
            rows.append({"id": self.ids[k], "tool": step["tool"], **({"app": step["app"]} if step.get("app") else {}), "args": args, "effect": effect,
                         "timeout_s": int(min(900, max(30, 5 * took / 1000))), **({"confirm": True} if any(s[k].get("approved") for s in self.steps) else {})})
        from src.procedures.answer import build_answer
        answer = build_answer(self)
        if not answer.get("write") and all(r["effect"] == "read" for r in rows) and not _result_refs(answer) and ":" not in "".join(re.findall(r"\{\{[^{}]*\}\}", answer.get("text") or "")):
            raise CannotCompile("the answer does not use anything the tools answered")
        for k, row in enumerate(rows):
            if self.fields.get(k):
                row.update(tool="page_fields", args={"url": row["args"].get("url"), "fields": self.fields[k]})
            elif any(s[k].get("browsed") for s in self.steps):
                raise CannotCompile("what the browser showed could not be found in the page on its own")
        uses: Dict[str, List[Mapping[str, Any]]] = {}
        for ref in _result_refs([r["args"] for r in rows]) + _result_refs(answer):
            uses.setdefault(str(ref["$result"]), []).append(ref)
        for k, row in enumerate(rows):
            row["checks"] = self._checks(k, uses.get(row["id"], []))
        phrases = self._phrases()
        params = [{"name": n, "type": p["type"], "example": p["surfaces"][-1], "required": True} for n, p in self.params.items()]
        if self._loose:
            self.notes.append("A value is passed as the request writes it; the earlier runs changed its capitals or accents")
        return normalise({"name": name or _title(phrases[0], self.cases[-1]), "intent": self.cases[-1]["request"][:300], "phrases": phrases, "params": params,
                          "steps": rows, "answer": answer})

    def _phrases(self) -> List[str]:
        out = []
        for c, case in enumerate(self.cases):
            text = case["request"].replace("{", "(").replace("}", ")")
            for name, p in sorted(self.params.items(), key=lambda x: -len(x[1]["surfaces"][c])):
                text = re.sub(r"(?<!\w)" + re.escape(p["surfaces"][c].replace("{", "(").replace("}", ")")) + r"(?!\w)", lambda _m, n=name: "{" + n + "}", text, count=1)
            if not any(fold(text) == fold(o) for o in out):
                out.append(text)
        return out[::-1]


class _Absent:
    def __repr__(self) -> str:
        return "absent"


_ABSENT = _Absent()


def join(refs: List[Any]) -> Any:
    """Literals and references as one text template, or as parts when a reference does not fit in a text."""
    holes = [r if isinstance(r, str) else as_hole(r) for r in refs]
    return "".join(holes) if all(h is not None for h in holes) else {"$text": refs}     # type: ignore[arg-type]


def _result_refs(value: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if isinstance(value, Mapping):
        if "$result" in value:
            out.append(dict(value))
        for v in value.values():
            out += _result_refs(v)
    elif isinstance(value, list):
        for v in value:
            out += _result_refs(v)
    elif isinstance(value, str) and "{{" in value:
        for sid, spot in re.findall(r"\{\{#each\s+([\w.-]+):(\S*?)(?:\s+limit\s+\d+)?\s*\}\}", value):
            out.append({"$result": sid, "at": spot, "list": True})
        for sid, spots in re.findall(r"\{\{\s*([\w.-]+):(/[^|{}]*?)\s*(?:\|[^{}]*)?\}\}", value):
            options = [s.strip() for s in spots.split(" or ")]
            out.append({"$result": sid, "at": options if len(options) > 1 else options[0]})
    return out


def _title(phrase: str, case: Mapping[str, Any]) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"\{\w+\}", "…", phrase)).strip(" ¿?¡!.")
    text = text[:1].upper() + text[1:]
    return text if len(text) <= 80 else text[:77].rsplit(" ", 1)[0] + "…"


def covers(shown: str, wanted: str, case: Mapping[str, Any]) -> Tuple[bool, str]:
    """Whether the program's answer says every figure and every piece of data the good answer said."""
    ordinals = {number(m) for m in re.findall(r"^\s*(\d+)[.)]", wanted, re.M)}
    lost = {n for n in numbers_in(wanted) - numbers_in(shown) - numbers_in(case["request"]) if n not in ordinals}
    if lost:
        return False, "it does not say " + ", ".join(f"{n:g}" for n in sorted(lost)[:4])
    said, meant = f" {fold(shown)} ", f" {fold(wanted)} "
    for step in useful(case):
        for _p, value in walk(step["payload"]):
            if isinstance(value, str) and 4 <= len(value) <= 200:
                text = fold(value)
                if re.search(r"[^\W\d]", text) and re.search(r"(?<!\w)" + re.escape(text) + r"(?!\w)", meant) and text not in said:
                    if text not in fold(case["request"]):
                        return False, f"it does not say '{value[:60]}'"
    return True, ""


__all__ = ["Compiler", "CannotCompile", "align", "join", "as_hole", "covers", "written_as", "MIN_CASES", "PAGE_TOOLS"]
