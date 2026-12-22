"""Figures an answer works out from what the tools gave: how many, how much in all, the difference, the days left.

Only sums over one list, two figures of the same object and days from today. A figure counts as worked out when the same sum
gives it in every case and the cases differ, so it is not a coincidence.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import TYPE_CHECKING, Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from src.procedures.program import ProcedureError, Unresolved, at, number, resolve, walk

if TYPE_CHECKING:
    from src.procedures.compiler import Compiler

_DAY = re.compile(r"\d{4}-\d\d-\d\d(?!\d)")
_MOST = 40


def _objects(value: Any, path: str = "", depth: int = 0) -> Iterator[Tuple[str, Dict[str, float]]]:
    """(pointer, its figures) of every object outside lists."""
    if isinstance(value, Mapping) and depth < 5:
        figures = {k: float(v) for k, v in value.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        if len(figures) > 1:
            yield path, dict(list(figures.items())[:_MOST])
        for k, v in value.items():
            yield from _objects(v, f"{path}/{str(k).replace('~', '~0').replace('/', '~1')}", depth + 1)


def _lists(value: Any, path: str = "", depth: int = 0) -> Iterator[Tuple[str, List[Any]]]:
    if isinstance(value, list):
        yield path, value
    elif isinstance(value, Mapping) and depth < 5:
        for k, v in value.items():
            yield from _lists(v, f"{path}/{str(k).replace('~', '~0').replace('/', '~1')}", depth + 1)


def _columns(items: Sequence[Any]) -> List[str]:
    """The figures every item of a list has."""
    first = [p for p, v in walk(items[0]) if isinstance(v, (int, float)) and not isinstance(v, bool)] if items else []
    return [p for p in first[:_MOST] if all(number(at(i, p)[1]) is not None for i in items)]


def reckoned(payload: Any, day: dt.datetime) -> Set[float]:
    """Every figure that could be worked out from an answer, to know whether a call was of use."""
    out: Set[float] = set()
    for _path, items in _lists(payload):
        if items:
            out.add(float(len(items)))
            for q in _columns(items):
                total = sum(number(at(i, q)[1]) or 0 for i in items)
                out |= {round(total, 2), round(total / len(items), 2), round(total / len(items), 1)}
    for _path, figures in _objects(payload):
        names = list(figures)
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                out |= {round(figures[a] + figures[b], 2), round(abs(figures[a] - figures[b]), 2)}
    for _path, value in walk(payload):
        if isinstance(value, str) and _DAY.match(value):
            try:
                out.add(float(abs((dt.date.fromisoformat(value[:10]) - day.date()).days)))
            except ValueError:
                pass
    return out


def _ways(c: "Compiler", b: int, k: int) -> Iterable[Dict[str, Any]]:
    """The sums to try over the k-th answer, the plainest first."""
    sid, payload = c.ids[k], c._shown(b, k)
    for spot, items in _lists(payload):
        if not items:
            continue
        base = {"$result": sid, "in": spot}
        whole = isinstance(items[0], Mapping)
        filters = [None, *({"field": f, "op": "eq", "value": {"$input": name}} for name in c.params for f, v in (walk(items[0]) if whole else ()) if isinstance(v, str))]
        for where in filters[:_MOST]:
            row = {**base, **({"where": where} if where else {})}
            yield {**row, "of": "count"}
            for q in _columns(items) if whole else ():
                yield {**row, "of": "sum", "at": q}
                yield {**row, "of": "average", "at": q}
    for path, figures in _objects(payload):
        names = [f"{path}/{str(n).replace('~', '~0').replace('/', '~1')}" for n in figures]
        for i, x in enumerate(names):
            for y in names[i + 1:]:
                one, other = {"$result": sid, "at": x}, {"$result": sid, "at": y}
                yield {"$sum": [one, other]}
                yield {"$minus": [one, other]}
                yield {"$minus": [other, one]}
    for pointer, value in walk(payload):
        if isinstance(value, str) and _DAY.match(value) and not any(p.isdigit() and p != "0" for p in pointer.split("/")):
            yield {"$days": {"$result": sid, "at": pointer}}
            yield {"$days": {"$result": sid, "at": pointer}, "since": True}


def worked_out(c: "Compiler", b: int, text: str, said: Sequence[Any]) -> Optional[Dict[str, Any]]:
    """The sum that gives ``text`` in case ``b`` and a figure the others say in theirs."""
    from src.procedures.compiler import written_as
    wanted = number(text)
    if wanted is None or len(c.cases) < 2:
        return None
    envs = [c._env(i) for i in range(len(c.cases))]
    for k in range(len(c.ids) - 1, -1, -1):
        for ref in _ways(c, b, k):
            try:
                mine = resolve(ref, envs[b])
                if round(float(mine), 2) != round(wanted, 2) and round(float(mine), 1) != wanted:
                    continue
                row = [resolve(ref, env) for env in envs]
            except (Unresolved, ProcedureError, TypeError, ValueError):
                continue
            if len(set(row)) < 2 or not all(v in s for i, (v, s) in enumerate(zip(row, said)) if i != b):
                continue
            how = written_as(row, [text if i == b else s for i, s in enumerate(said)], c.days)
            if how is not None:
                return {**ref, "as": how} if how else ref
    return None


__all__ = ["worked_out", "reckoned"]
