"""Reads what an errand left behind and gives it a mark."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Sequence
from urllib.parse import unquote

from src.hoard_link.text import fold
from src.procedures.program import Env, Unresolved, _compare, first_at, resolve

from .cases import Case, Check


def flat(value: Any) -> str:
    """Any reading as one line of plain text: what a person would find in it, without accents or capitals."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return re.sub(r"\s+", " ", fold(text))


def _expression(pattern: str) -> "re.Pattern[str]":
    return re.compile(fold_pattern(pattern), re.I | re.S)


def fold_pattern(pattern: str) -> str:
    """An expression without accents, leaving its escapes (``\\S``, ``\\W``) as they are."""
    return "".join(part if part.startswith("\\") else fold(part) for part in re.findall(r"\\.|[^\\]+", pattern))


def values(value: Any, env: Env) -> Any:
    """``resolve`` of the procedures, plus ``{"$id": …}``: the id at the end of a ``hoard://`` address."""
    if isinstance(value, Mapping):
        if "$id" in value:
            return unquote(str(values(value["$id"], env)).partition("#")[0].rstrip("/").rsplit("/", 1)[-1])
        if not any(key.startswith("$") for key in value):
            return {key: values(inner, env) for key, inner in value.items()}
    if isinstance(value, list):
        return [values(inner, env) for inner in value]
    return resolve(value, env)


def _texts(rules: Sequence[str], env: Env) -> List[str]:
    return [str(values(rule, env)) for rule in rules]


def _look(check: Check, env: Env) -> Dict[str, Any]:
    payload = env.results.get(check.look)
    if isinstance(payload, Mapping) and set(payload) == {"error"} and (check.has or check.count or check.op not in ("exists", "ne")):
        return {"passed": False, "found": payload["error"]}
    found, value = first_at(payload, check.field or "") if check.field else (payload is not None, payload)
    if check.has or check.lacks or check.count:
        text = flat(value) if found else ""
        missing = [p for p in _texts(check.has, env) if not _expression(p).search(text)]
        extra = [p for p in _texts(check.lacks, env) if _expression(p).search(text)]
        passed = (found or not check.has) and not missing and not extra
        note: Dict[str, Any] = {**({"missing": missing} if missing else {}), **({"extra": extra} if extra else {})}
        if check.count:
            seen = len(_expression(str(values(check.count["of"], env))).findall(text))
            note["count"] = seen
            passed = passed and seen == check.count.get("is", seen) and check.count.get("min", seen) <= seen <= check.count.get("max", seen)
        return {"passed": passed, "found": note or None}
    if check.op == "exists":
        return {"passed": found and value not in (None, "", [], {}), "found": value if found else None}
    if check.op == "absent":
        return {"passed": not found or value in (None, "", [], {}), "found": value if found else None}
    expected = values(check.expected, env)
    if check.op in ("same", "changed"):
        same = flat(value) == flat(expected)
        return {"passed": found and same == (check.op == "same"), "found": value}
    if check.op == "as_many":
        return {"passed": found and isinstance(value, list) and isinstance(expected, list) and len(value) == len(expected),
                "found": len(value) if isinstance(value, list) else value}
    if check.op == "ne":
        return {"passed": not found or not _compare("eq", value, expected), "found": value}
    return {"passed": bool(found and _compare(check.op, value, expected)), "found": value if found else None}


def _short(value: Any, limit: int = 400) -> Any:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= limit else text[:limit] + "…"


def mark(case: Case, env: Env, turn: Mapping[str, Any]) -> Dict[str, Any]:
    """``{score, passed, checks}``: the score out of ten by points; passed when everything that must hold does."""
    rows = []
    text = flat(turn.get("answer") or "")
    names = [str(call.get("tool") or "") for call in turn.get("calls") or () if call.get("ok", True)]
    for check in case.checks:
        try:
            if check.answer is not None:
                missing = [p for p in _texts(check.answer.has, env) if not _expression(p).search(text)]
                extra = [p for p in _texts(check.answer.lacks, env) if _expression(p).search(text)]
                row = {"passed": not missing and not extra,
                       "found": {**({"missing": missing} if missing else {}), **({"extra": extra} if extra else {})} or None}
            elif check.used is not None:
                bad = [n for n in names if n in check.used.never]
                row = {"passed": not bad and (not check.used.some or any(n in names for n in check.used.some))
                       and (not check.used.most or len(names) <= check.used.most), "found": bad or len(names)}
            else:
                row = _look(check, env)
        except Unresolved as exc:
            row = {"passed": False, "found": str(exc)}
        rows.append({"id": check.id, "says": check.says, "points": check.points, "must": check.must,
                     "passed": bool(row["passed"]), "found": _short(row["found"])})
    total = sum(r["points"] for r in rows)
    return {"score": round(10 * sum(r["points"] for r in rows if r["passed"]) / total, 1),
            "passed": all(r["passed"] for r in rows if r["must"]), "checks": rows}
