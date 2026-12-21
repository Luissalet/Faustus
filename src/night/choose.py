"""Which of the unfinished things are worth a night: score, discard, ask the model what is really missing, vary."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from . import sources, store
from .brain import Brain, Stopped
from .sources import Candidate

logger = logging.getLogger(__name__)

THRESHOLD = 45.0
SIMILAR = 0.6
JUDGED = 8
MARKED = 8              # things the person asked for in one night

_DUE = ((0.5, 30, "vence hoy", "due today"), (1.5, 28, "es para mañana", "due tomorrow"), (3.5, 22, None, None), (5.5, 14, None, None), (8.5, 8, None, None))
_DAYS_ES = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_DAYS_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _due(cand: Candidate, now: float) -> Tuple[float, str, str]:
    if not cand.due:
        return 0.0, "", ""
    days = (datetime.fromtimestamp(cand.due).date() - datetime.fromtimestamp(now).date()).days
    if days < 0:
        return 0.0, "", ""
    for limit, points, es, en in _DUE:
        if days <= limit:
            weekday = datetime.fromtimestamp(cand.due).weekday()
            es, en = es or f"es para el {_DAYS_ES[weekday]}", en or f"due on {_DAYS_EN[weekday]}"
            if cand.due_title:
                es, en = f"{es} («{cand.due_title}»)", f"{en} (“{cand.due_title}”)"
            return float(points), es, en
    return 0.0, "", ""


def score(cand: Candidate, now: Optional[float] = None) -> float:
    """0..100: how near its date is, how clear it is what is missing, whether it can be finished alone and checked."""
    now = now or time.time()
    due, due_es, due_en = _due(cand, now)
    weights = sorted((s.weight for s in cand.signals), reverse=True)
    clear = min(42.0, (weights[0] if weights else 0) + 0.35 * sum(weights[1:]))
    age = max(0.0, (now - cand.touched) / 86400) if cand.touched else 30
    fresh = 12 if age <= 2 else 9 if age <= 4 else 5 if age <= 8 else 2 if age <= 15 else 0
    cand.score = min(100.0, due + clear + fresh + 16 * cand.finish + 10 * cand.check)
    top = sorted(cand.signals, key=lambda s: -s.weight)[:2]
    cand.why = {"es": "; ".join([s.es for s in top] + ([due_es] if due_es else [])),
                "en": "; ".join([s.en for s in top] + ([due_en] if due_en else []))}
    return cand.score


def alike(a: str, b: str) -> float:
    """Shared share of the words that name each thing (0..1)."""
    x, y = sources.words(a), sources.words(b)
    return len(x & y) / len(x | y) if x and y else 0.0


def refuse(cand: Candidate, lessons: List[Dict[str, Any]], recent: List[Dict[str, Any]]) -> str:
    """Why a candidate is out before asking anything, or empty. A mark of the person is never out."""
    if cand.mark_id:
        return ""
    if cand.decision:
        return cand.decision
    mine = [x for x in lessons if x["key"] == cand.key and x["verdict"] == "discarded"]
    if len(mine) >= 2:
        return "ya lo descartaste dos veces"
    if mine and cand.touched <= mine[0]["created"]:
        return "lo descartaste y no ha cambiado desde entonces"
    for x in lessons:
        if x["verdict"] == "discarded" and x["key"] != cand.key and alike(x["title"], cand.title) >= SIMILAR:
            return f"se parece a algo que descartaste («{x['title']}»)"
    tries = [p for p in recent if p.get("key") == cand.key]
    if any(p["state"] in ("ready", "making") for p in tries):
        return "ya hay una pieza esperando tu decisión"
    if any(p["state"] in ("kept", "continued") and (p.get("decided_at") or 0) >= cand.touched for p in tries):
        return "ya te la quedaste"
    if sum(1 for p in tries if p["state"] == "dropped") >= 2:
        return "se intentó dos noches y no salió bien"
    if any(p["state"] == "dropped" and p["created"] >= cand.touched for p in tries):
        return "se intentó y no salió bien; no ha cambiado desde entonces"
    if cand.finish < 0.3:
        return "no se puede terminar sin ti"
    if cand.score < THRESHOLD:
        return "no está claro que merezca una noche"
    return ""


_JUDGE = """You decide whether something a person left half done can be finished overnight without them.
Read the material and answer with one JSON object:
{"unfinished": true|false, "missing": "what is left to do, one or two sentences, in the language of the material",
 "title": "short title for the finished piece, in the language of the material",
 "alone": 0.0-1.0, "needs_person": "" or "the decision, taste, private fact or permission only the person can give",
 "checkable": 0.0-1.0}
- unfinished is false when the person already got what they asked for, or it was small talk or a one-off question.
- alone is how likely a careful writer with only this material finishes it well. Anything that needs buying, sending, installing,
  running on a machine, measuring something or facts that are not in the material is below 0.3.
- needs_person stays empty unless the work really stops without that answer.
"""


async def judge(brain: Brain, cand: Candidate) -> None:
    """Let the model read the candidate and correct the estimate."""
    due = f"\nIt is due: {datetime.fromtimestamp(cand.due):%Y-%m-%d} ({cand.due_title})" if cand.due else ""
    said = "; ".join(s.en for s in cand.signals)
    data = await brain.ask_json(_JUDGE, f"Title: {cand.title}\nWhy it looks unfinished: {said}{due}\nWhat seems missing: {cand.missing}\n\n"
                                        f"MATERIAL\n{sources.clip(cand.material, 20_000)}", max_tokens=1200)
    if not data:
        return
    def share(key: str, old: float) -> float:
        try:
            return min(1.0, max(0.0, float(data.get(key))))
        except (TypeError, ValueError):
            return old
    if data.get("unfinished") is False:
        cand.decision = "ya estaba terminado"
    elif str(data.get("needs_person") or "").strip():
        cand.decision = str(data["needs_person"]).strip()[:300]
    cand.finish, cand.check = share("alone", cand.finish), share("checkable", cand.check)
    if str(data.get("missing") or "").strip():
        cand.missing = str(data["missing"]).strip()[:1500] + (f"\n\n{cand.missing}" if cand.base else "")
    if str(data.get("title") or "").strip() and cand.source in ("chat", "note"):
        cand.title = str(data["title"]).strip()[:120]
    score(cand)


def vary(ranked: List[Candidate], limit: int) -> List[Candidate]:
    """Marks first, then the best ones, each repeated source or project counting less than the one before."""
    chosen: List[Candidate] = [c for c in ranked if c.mark_id][:max(limit, MARKED)]
    rest = [c for c in ranked if not c.mark_id]
    while rest and len(chosen) < limit:
        def worth(c: Candidate) -> float:
            same_group = sum(1 for x in chosen if x.group == c.group and c.group)
            same_source = sum(1 for x in chosen if x.source == c.source)
            twin = max((alike(x.title, c.title) for x in chosen), default=0.0)
            return c.score - 14 * same_group - 8 * same_source - 40 * twin
        best = max(rest, key=worth)
        rest.remove(best)
        if worth(best) >= THRESHOLD - 12:
            chosen.append(best)
    return chosen


async def plan(owner: str, *, limit: int = 3, brain: Optional[Brain] = None, spare: int = 3) -> Dict[str, Any]:
    """The night's choice: `chosen` in order (with `spare` ones in case some do not come out well) and what was left out and why."""
    found, coming, failed = sources.gather(owner)
    lessons = store.lessons(owner)
    recent = store.pieces(owner, limit=200)
    out: List[Dict[str, Any]] = []
    good: List[Candidate] = []
    marked: List[Candidate] = []
    for mark in store.marks(owner, state="queued"):
        try:
            cand = sources.from_mark(owner, mark)
        except Exception as exc:  # noqa: BLE001 - the thing may be gone; the person is told in the plan
            logger.warning("night: mark %s: %s", mark["id"], exc)
            out.append({"key": f"mark:{mark['id']}", "title": mark.get("title"), "reason": f"no se pudo leer: {exc}"[:200], "marked": True})
            continue
        score(cand)
        marked.append(cand)
    keys = {c.key for c in marked}
    for cand in found:
        if cand.key in keys:
            continue
        score(cand)
        why = refuse(cand, lessons, recent)
        (out.append({**cand.public(), "reason": why}) if why else good.append(cand))
    good.sort(key=lambda c: -c.score)
    if brain is not None and not brain.usable():
        for cand in good[:JUDGED]:
            try:
                await judge(brain, cand)
            except Stopped:
                raise
            except Exception as exc:  # noqa: BLE001 - the estimate without the model stands
                logger.warning("night: could not judge %s: %s", cand.key, exc)
        for cand in list(good):
            why = refuse(cand, lessons, recent)
            if why:
                good.remove(cand)
                out.append({**cand.public(), "reason": why})
        good.sort(key=lambda c: -c.score)
    chosen = vary(marked + good, limit + spare)
    taken = {c.key for c in chosen}
    out += [{**c.public(), "reason": "había otras cosas antes"} for c in good if c.key not in taken]
    return {"chosen": chosen, "left_out": sorted(out, key=lambda r: -(r.get("score") or 0))[:40], "agenda": coming, "failed_sources": failed}
