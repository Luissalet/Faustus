"""Rounds of practical exams: waiting for the model, the marks by subject and the comparison between two rounds."""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence
import urllib.error
import urllib.request

from .cases import SUBJECTS

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
GROUPS = ("practice", "reserved")


def answers(url: str, model: str, *, key: str = "", timeout: float = 90.0) -> str:
    """Empty when the model answers a real question; otherwise what stopped it. An open port says nothing about a loaded model."""
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "Answer with the number only: 6 times 7"}],
                       "max_tokens": 400, "temperature": 0}).encode()
    headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {})}
    try:
        with _opener.open(urllib.request.Request(url, data=body, headers=headers), timeout=timeout) as answer:
            message = json.loads(answer.read())["choices"][0]["message"]
    except urllib.error.HTTPError as exc:
        return f"{exc.code}: {exc.read()[:200].decode('utf-8', 'replace')}"
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        return str(exc)[:200] or type(exc).__name__
    text = str(message.get("content") or "") + str(message.get("reasoning_content") or message.get("reasoning") or "")
    return "" if "42" in text else f"it answered {text[:80]!r}"


def wait_for_model(url: str, model: str, *, minutes: float, key: str = "", tell: Optional[Callable[[str], None]] = None) -> bool:
    limit, last = time.monotonic() + minutes * 60, None
    while True:
        why = answers(url, model, key=key)
        if not why:
            return True
        if tell and why != last:
            tell(why)
        last = why
        if time.monotonic() >= limit:
            return False
        time.sleep(min(20.0, max(0.0, limit - time.monotonic()) + 0.1))


def read(path: str | Path) -> List[Dict[str, Any]]:
    """The records of a round, the latest of each errand: one that was repeated counts once."""
    found: Dict[str, Dict[str, Any]] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            found.pop(record["case"], None)
            found[record["case"]] = record
    return list(found.values())


def _marks(records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    done = [r for r in records if r.get("state") == "done"]
    if not done:
        return {"errands": 0, "passed": 0, "score": None}
    turns = [r.get("turn") or {} for r in done]
    mean = lambda values: round(sum(values) / len(values), 1)
    return {"errands": len(done), "passed": sum(bool(r["passed"]) for r in done), "score": mean([r["score"] for r in done]),
            "calls": mean([len(t.get("calls") or []) for t in turns]), "rounds": mean([t.get("rounds") or 0 for t in turns]),
            "seconds": mean([t.get("seconds") or 0 for t in turns]),
            "tokens": int(mean([(t.get("tokens") or {}).get("input", 0) + (t.get("tokens") or {}).get("output", 0) for t in turns])),
            "start": int(mean([(t.get("start") or {}).get("tokens") or 0 for t in turns]))}


def summary(records: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Marks by group, and by subject inside each group. What could not be set is told apart: it is not a failure of Faustus."""
    rows = list(records)
    out: Dict[str, Any] = {group: {"all": _marks([r for r in rows if r["group"] == group]),
                                   "subjects": {s: _marks([r for r in rows if r["group"] == group and r["subject"] == s]) for s in SUBJECTS}}
                           for group in GROUPS}
    out["not_set"] = [{"case": r["case"], "error": r.get("error", "")} for r in rows if r.get("state") == "invalid"]
    return out


def compare(before: Iterable[Mapping[str, Any]], after: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Two rounds errand by errand. Only the errands in both, with the same wording, are compared."""
    first, second = ({r["case"]: r for r in rows if r.get("state") == "done"} for rows in (before, after))
    both = [c for c in first if c in second and first[c]["fingerprint"] == second[c]["fingerprint"]]
    rows = [{"case": c, "subject": first[c]["subject"], "group": first[c]["group"], "before": first[c]["score"], "after": second[c]["score"],
             "passed": [bool(first[c]["passed"]), bool(second[c]["passed"])]} for c in both]
    return {"before": summary(first[c] for c in both), "after": summary(second[c] for c in both), "errands": rows,
            "better": [r["case"] for r in rows if r["passed"] == [False, True]], "worse": [r["case"] for r in rows if r["passed"] == [True, False]],
            "only_in_one": sorted((set(first) | set(second)) - set(both))}


def _cell(marks: Mapping[str, Any]) -> str:
    return f"{marks['score']:.1f} ({marks['passed']}/{marks['errands']})" if marks.get("errands") else "-"


def table(rounds: Mapping[str, Mapping[str, Any]], language: str = "es") -> str:
    """Rounds side by side, as Markdown: score out of ten and errands passed, by subject and group."""
    words = {"es": ("Materia", "práctica", "reserva", "Todo", "Llamadas", "Vueltas", "Segundos", "Tokens del encargo", "Tokens de la primera petición"),
             "en": ("Subject", "practice", "reserved", "All", "Calls", "Rounds", "Seconds", "Tokens of the errand", "Tokens of the first request")}[language]
    columns = [(name, group) for group in GROUPS for name in rounds]
    lines = ["| " + " | ".join([words[0], *(f"{name}, {words[1 + GROUPS.index(group)]}" for name, group in columns)]) + " |",
             "|" + "---|" * (len(columns) + 1)]
    for subject, names in SUBJECTS.items():
        lines.append("| " + " | ".join([names[language], *(_cell(rounds[n][g]["subjects"][subject]) for n, g in columns)]) + " |")
    lines.append("| " + " | ".join([f"**{words[3]}**", *(f"**{_cell(rounds[n][g]['all'])}**" for n, g in columns)]) + " |")
    for word, key in zip(words[4:], ("calls", "rounds", "seconds", "tokens", "start")):
        lines.append("| " + " | ".join([word, *(str(rounds[n][g]["all"].get(key, "-")) for n, g in columns)]) + " |")
    return "\n".join(lines)
