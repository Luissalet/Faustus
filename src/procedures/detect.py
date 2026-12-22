"""Seeing that the same thing has been solved the same way three times, and turning it into a procedure.

A solved turn (or a finished assignment) becomes a case. Cases with the same useful calls whose requests ask for the same are
compiled together; the program has to solve every one of them again before it is kept. A request worded in another way that the
model solved with the steps of an existing procedure teaches that procedure the new wording.
"""
from __future__ import annotations

import json
import logging
import re
import statistics
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.procedures import match, store
from src.procedures.compiler import MIN_CASES, PAGE_TOOLS, CannotCompile, Compiler
from src.procedures.program import Phrase, ProcedureError, fold, number, said, same, walk
from src.procedures.repair import correct, test
from src.procedures.trace import WRONG, borrowed, case_from, intent_words, leans_on_context, signature, useful

logger = logging.getLogger(__name__)
MOST_CASES = 6
_OPEN_ENDED = re.compile(r"^(bash|python|powershell|run_code|write_file|edit_file|apply_patch|create_document|update_document|edit_document|delegate_agents)$")


def compile_cases(owner: str, cases: Sequence[Mapping[str, Any]], *, name: str = "", status: str = "active", origin: str = "repetition",
                  chosen: bool = True) -> Dict[str, Any]:
    """A procedure from these cases, already replayed against them. `CannotCompile` says what stands in the way.

    ``chosen`` means somebody picked the cases; otherwise requests like these that were solved in another way count too.
    """
    cases = sorted(cases, key=lambda c: c["at"])
    made = Compiler(cases)
    doc = made.build(name)
    for i, case in enumerate(cases):
        case["inputs"] = {n: p["surfaces"][i] for n, p in made.params.items()}         # type: ignore[index]
    report = test(doc, cases)
    if report["passed"] < report["total"]:
        bad = next(r for r in report["cases"] if not r["ok"])
        raise CannotCompile(Phrase("the program does not solve “{request}” again ({why})", request=bad["request"][:80], why=bad.get("why")))
    doc, others = _other_ways(owner, doc, cases, made.notes, refuse=not chosen)
    if others:
        cases = sorted([*cases, *others], key=lambda c: c["at"])
        report = test(doc, cases)
    made_from = Phrase("From {n} solved requests", n=len(cases))
    tokens = [c.get("tokens") or 0 for c in cases]
    seconds = [c.get("seconds") or 0 for c in cases]
    proc = store.create(owner, doc, origin=origin, status=status, made_by="faustus", note=str(made_from), tested={**report, "changes": [said(made_from)]},
                        meta={"model_tokens": int(statistics.median(tokens)), "model_seconds": round(statistics.median(seconds), 2),
                              **({"notes": [said(n) for n in made.notes]} if made.notes else {})})
    for case in cases:
        store.keep_case(owner, proc["id"], case)
    logger.info("[procedures] compiled '%s' from %d cases (%d steps)", proc["name"], len(cases), len(proc["steps"]))
    return proc


def _other_ways(owner: str, doc: Dict[str, Any], cases: Sequence[Mapping[str, Any]], notes: List[str], *, refuse: bool) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """The same request solved with other calls: it is joined as a second way when an answer tells the two apart."""
    key, taken, against = signature(useful(cases[-1])), [], []
    for case in store.cases(owner)[::-1]:
        if signature(useful(case)) == key:
            continue
        read = next((got for phrase in doc["phrases"] if (got := match.reads(doc, phrase, case["request"]))), None)
        if read is None:
            continue
        case = {**case, "inputs": read}
        if test(doc, [case])["passed"] != 1:
            try:
                other, report, note = correct(doc, case, [*cases, *taken])
            except ProcedureError:
                against.append(case)
                continue
            if report.get("not_comparable"):
                against.append(case)
                continue
            doc = other
            notes += [Phrase(*c[:1], **c[1]) for c in report["changes"]]
        taken.append(case)
    if refuse and against and 3 * len(against) >= len(cases):
        raise CannotCompile(Phrase("“{request}” was solved in another way, and nothing in the answers tells the two apart", request=against[0]["request"][:80]))
    return doc, taken


def _alike(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if fold(a["request"]) == fold(b["request"]):
        return True
    x, y = intent_words(a, useful(a)), intent_words(b, useful(b))
    return bool(x & y) and len(x & y) >= 0.5 * min(len(x), len(y))


def attempt(owner: str, key: str, latest: Optional[Mapping[str, Any]] = None, *, status: str = "active") -> Tuple[Optional[Dict[str, Any]], str]:
    """(procedure, "") from the loose cases with this signature, or (None, why not)."""
    cases = store.cases(owner, signature=key)
    if len(cases) < MIN_CASES:
        return None, Phrase("{n} of {total} times", n=len(cases), total=MIN_CASES)
    latest = latest or cases[-1]
    close = [c for c in cases if _alike(c, latest)]
    groups = [close[-MOST_CASES:], close[-MIN_CASES:]]
    if any(t.split(":")[0].count("__") >= 2 or "/" in t for t in key.split(" > ")):
        groups.append(cases[-MIN_CASES:])          # an app's own tools with explained arguments say enough by themselves
    why, tried = Phrase("{n} of {total} times with a similar request", n=len(close), total=MIN_CASES), []
    for group in groups:
        ids = [c.get("id") for c in group]
        if len(group) < MIN_CASES or ids in tried:
            continue
        tried.append(ids)
        read_pages(group)
        try:
            return compile_cases(owner, group, status=status, chosen=False), ""
        except ProcedureError as exc:
            why = exc.args[0]
    return None, why


def note(owner: str, case: Optional[Mapping[str, Any]], *, source: str = "", compile_now: bool = True) -> Optional[Dict[str, Any]]:
    """Keeps a solved case; returns the procedure when this one completes three."""
    if not case:
        return None
    steps = useful(case)
    if not steps or all(_OPEN_ENDED.match(s["tool"]) for s in steps):
        return None
    if source and store.has_source(owner, source):
        return None
    ordered = _known_order(owner, case["request"], steps)
    if ordered is not steps:
        case, steps = {**case, "steps": ordered}, ordered
    key = signature(steps)
    if compile_now and (taught := _new_wording(owner, case, steps)):
        return taught
    if _solved(owner, case):
        return None
    kept = dict(case)
    kept["id"] = store.add_case(owner, kept, key, source=source)
    if not compile_now:
        return None
    made, why = attempt(owner, key, kept)
    if made is None:
        logger.debug("[procedures] not compiled (%s): %s", key[:80], why)
    return made


def _solved(owner: str, case: Mapping[str, Any]) -> bool:
    """Whether a procedure, also one that is off, already answers this request with these calls."""
    key = signature(_as_read(useful(case)))
    for proc in store.every(owner):
        read = next((got for phrase in proc["phrases"] if (got := match.reads(proc, phrase, case["request"])) is not None), None)
        if read is not None and (any(signature(_as_read(w)) == key for w in _ways(proc)) or test(proc, [{**case, "inputs": read}])["passed"] == 1):
            return True
    return False


def _known_order(owner: str, request: str, steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Readings that do not depend on each other come in any order: they are put in the order already seen."""
    parts = [signature([s]) for s in steps]
    if len(parts) < 2 or any(s["effect"] != "read" for s in steps):
        return steps
    seen = [*store.loose_signatures(owner), *(signature(_as_read(p["steps"])) for p in store.every(owner))]
    if " > ".join(parts) in seen:
        return steps
    for other in seen:
        theirs = other.split(" > ")
        if sorted(theirs) != sorted(parts):
            continue
        left, order = list(range(len(steps))), []
        for part in theirs:
            order.append(next(i for i in left if parts[i] == part))
            left.remove(order[-1])
        moved_up = [(i, j) for n, j in enumerate(order) for i in order[n + 1:] if i < j]
        if not any(_uses(steps[j], steps[i], request) for i, j in moved_up):
            return [steps[i] for i in order]
    return steps


def _uses(step: Mapping[str, Any], earlier: Mapping[str, Any], request: str) -> bool:
    """Whether a call was made with something an earlier one answered."""
    given = {fold(v) for _p, v in walk(earlier["payload"]) if not isinstance(v, bool) and v not in (None, "")}
    whole = fold(earlier["payload"]) if isinstance(earlier["payload"], str) else ""
    return any(len(t) > 1 and t not in fold(request) and (t in given or t in whole)
               for t in (fold(v) for _p, v in walk(step["args"]) if not isinstance(v, bool) and v is not None))


# ── another way of asking ────────────────────────────────────────────────

def _inputs_of(proc: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """The inputs with which this program makes exactly these calls."""
    found: Dict[str, Any] = {}
    for step, made in zip(proc["steps"], steps):
        actual = dict(walk(made["args"]))
        for pointer, value in list(_inputs_in(step["args"])):
            if pointer in actual and value["$input"] not in found:
                found[value["$input"]] = actual[pointer]
    return found if set(found) >= {p["name"] for p in proc["params"] if p["required"]} else None


def _inputs_in(value: Any, path: str = "") -> List[Tuple[str, Dict[str, Any]]]:
    if isinstance(value, Mapping):
        if "$input" in value:
            return [(path, dict(value))]
        return [r for k, v in value.items() for r in _inputs_in(v, f"{path}/{str(k).replace('~', '~0').replace('/', '~1')}")]
    if isinstance(value, list):
        return [r for i, v in enumerate(value) for r in _inputs_in(v, f"{path}/{i}")]
    return []


def _spoken(request: str, value: Any) -> str:
    """The words of the request that say ``value``."""
    probe = Compiler([{"request": request, "at": time.time(), "steps": [], "answer": ""}], [[]])
    return (probe._surfaces([value]) or [""])[0]


def _as_read(steps: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """A page read with rules is the same step as the page read whole."""
    return [{**s, "tool": PAGE_TOOLS[0]} if s["tool"] == "page_fields" else dict(s) for s in steps]


def _ways(proc: Mapping[str, Any]) -> List[List[Dict[str, Any]]]:
    return [[s for s in proc["steps"] if not s.get("unless")], [s for s in proc["steps"] if not s.get("when")]]


def _new_wording(owner: str, case: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    for proc in store.every(owner):
        if proc["status"] == "draft" or not proc["params"]:
            continue
        way = next((w for w in _ways(proc) if signature(_as_read(w)) == signature(_as_read(steps))), None)
        inputs = _inputs_of({**proc, "steps": way}, steps) if way else None
        if inputs is None:
            continue
        spoken = {n: _spoken(case["request"], v) for n, v in inputs.items()}
        if not all(spoken.values()):
            continue
        known = {**case, "inputs": spoken}
        if test(proc, [known])["passed"] != 1:
            continue
        phrase = case["request"].replace("{", "(").replace("}", ")")
        for name, words in sorted(spoken.items(), key=lambda s: -len(s[1])):
            phrase = re.sub(r"(?<!\w)" + re.escape(words) + r"(?!\w)", lambda _m, n=name: "{" + n + "}", phrase, count=1)
        if any(fold(phrase) == fold(p) for p in proc["phrases"]):
            return None
        doc = {k: proc[k] for k in ("name", "intent", "phrases", "params", "steps", "answer")}
        doc["phrases"] = [phrase, *doc["phrases"]]
        store.keep_case(owner, proc["id"], known)
        logger.info("[procedures] '%s' learned another wording", proc["name"])
        heard = Phrase("Another way of asking: {phrase}", phrase=phrase[:120])
        return store.add_version(owner, proc["id"], doc, note=str(heard), made_by="faustus", tested={**proc["tested"], "changes": [said(heard)]})
    return None


# ── what is already there ────────────────────────────────────────────────

def from_assignment(doc: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The case of a finished assignment. One with steps done by hand is not a program."""
    if any(s["state"] != "done" or not s["tool"] for s in doc["steps"]):
        return None
    from src import assignments
    calls = [{"tool": s["tool"], "app": s["app"], "args": assignments._resolve(s["arguments"], doc), "state": "ok", "payload": s["answer"], "ms": 0} for s in doc["steps"]]
    last = doc["steps"][-1]["result"]
    given = " ".join(f"{k}: {v}" for k, v in doc["inputs"].items() if isinstance(v, (str, int, float)))
    answer = "\n".join(str(v) for _p, v in walk(last) if isinstance(v, (str, int, float)) and not isinstance(v, bool))[:2000]
    return case_from(f"{doc['goal']} {given}".strip(), calls, answer, at=doc["updated_at"], trigger="assignment")


def note_assignment(owner: str, assignment_id: str) -> Optional[Dict[str, Any]]:
    from src import assignments
    return note(owner, from_assignment(assignments._load(assignment_id, owner)), source=f"assignment:{assignment_id}")


def scan_history(owner: str, *, days: int = 60, most: int = 5000) -> Dict[str, Any]:
    """Cases from the conversations already stored. Answers that were cut when they were saved cannot teach anything."""
    import datetime as dt
    from core.database import ChatMessage, Session as DbSession, SessionLocal
    from sqlalchemy import and_, case as case_when, func, or_
    since, added, cut, turns = dt.datetime.now() - dt.timedelta(days=days), 0, 0, 0
    db = SessionLocal()
    used = ChatMessage.meta_data.like('%"tool_events"%')
    ask, waiting, talk = ("", ""), None, ""

    def keep(row: Optional[Tuple[Dict[str, Any], str]]) -> int:
        if row is None or store.has_source(owner, row[1]) or _solved(owner, row[0]):
            return 0
        note(owner, row[0], source=row[1], compile_now=False)
        return 1

    try:
        rows = (db.query(ChatMessage.session_id, ChatMessage.role, case_when((ChatMessage.role == "user", func.substr(ChatMessage.content, 1, 4001)), else_=ChatMessage.content),
                         case_when((used, ChatMessage.meta_data), else_=None), ChatMessage.timestamp, ChatMessage.id)
                .join(DbSession, DbSession.id == ChatMessage.session_id)
                .filter(ChatMessage.timestamp >= since, DbSession.owner == owner if owner else DbSession.id.isnot(None),
                        or_(ChatMessage.role == "user", and_(ChatMessage.role == "assistant", used)))
                .order_by(ChatMessage.session_id, ChatMessage.timestamp).yield_per(100))
        for session_id, role, content, meta, when, mid in rows:
            if session_id != ask[0] or role == "user":
                if not (session_id == ask[0] and WRONG.match(str(content or ""))):
                    added += keep(waiting)               # the next thing the person said did not call it wrong
                talk = f"{talk} {ask[1]}" if session_id == ask[0] else ""
                waiting, ask = None, (session_id, str(content or "") if role == "user" else "")
            if role == "user" or not ask[1] or len(ask[1]) > 4000 or leans_on_context(ask[1]):
                continue
            try:
                data = json.loads(meta or "{}")
            except ValueError:
                continue
            events = data.get("tool_events") if isinstance(data, dict) else None
            if not isinstance(events, list) or data.get("procedure"):
                continue
            turns += 1
            if turns > most:
                break
            calls, whole = _calls_of(events)
            cut += not whole
            case = case_from(ask[1], calls, str(content or ""), at=when.timestamp(), tokens=data.get("total_tokens") or 0,
                             seconds=data.get("total_time") or 0, model=str(data.get("model") or ""), trigger="history", session_id=session_id) if calls else None
            if case and not borrowed(ask[1], useful(case), talk, unseen=True):
                waiting = (case, f"message:{mid}")
            talk = f"{talk} {str(content or '')[:20_000]}"[-200_000:]
        added += keep(waiting)
    finally:
        db.close()
    return {"turns": min(turns, most), "added": added, "cut": cut}


def _calls_of(events: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    """The calls of a stored turn, and whether every answer was stored whole (one that was cut cannot teach anything)."""
    from src.procedures.trace import arguments_of, outcome, payload_of
    calls = []
    for ev in events:
        output, tool = str(ev.get("output") or ""), str(ev.get("tool") or "")
        if "... (truncated, " in output[-80:]:
            return [], False
        result = {"output": output, "exit_code": ev.get("exit_code"), **({"ask_user": ev["ask_user"]} if ev.get("ask_user") else {})}
        state, why = outcome(tool, result)
        calls.append({"tool": tool, "args": arguments_of(tool, ev.get("full_command") or ev.get("command") or ""), "state": state, "why": why,
                      "payload": payload_of(result), "ms": ev.get("duration_ms") or 0, "approved": bool(ev.get("approved"))})
    return calls, True


def repeated(owner: str) -> List[Dict[str, Any]]:
    """What has been solved the same way at least twice and is not a procedure yet."""
    out = [{"signature": key, "times": len(rows), "last": rows[-1]["request"][:200], "cases": [r["id"] for r in rows[-MOST_CASES:]], "at": rows[-1]["at"]}
           for key, rows in store.loose_signatures(owner).items() if len(rows) >= 2]
    return sorted(out, key=lambda r: (-r["times"], -r["at"]))


def compile_all(owner: str, *, status: str = "active") -> Dict[str, Any]:
    """Tries every group with enough cases."""
    made, refused = [], []
    for key, rows in store.loose_signatures(owner).items():
        if len(rows) < MIN_CASES:
            continue
        proc, why = attempt(owner, key, status=status)
        (made if proc else refused).append({"id": proc["id"], "name": proc["name"]} if proc else {"signature": key, "times": len(rows), "last": rows[-1]["request"][:160], "why": str(why), "said": said(why)})
    return {"compiled": made, "not_compiled": refused}


def read_pages(cases: Sequence[Mapping[str, Any]]) -> int:
    """Loads now the pages a case read without keeping them, so rules can be learned. One that no longer says the same teaches nothing."""
    from src.procedures import pages
    loaded, seen = 0, {}
    for case in cases:
        for step in case["steps"]:
            url = step["args"].get("url")
            if step["tool"] not in PAGE_TOOLS or step.get("pages") or not url:
                continue
            if url not in seen:
                got = pages.load(str(url))
                seen[url] = {"url": str(got.get("final_url") or url), "body": str(got.get("text") or ""), "type": ""} if got.get("ok") else None
            if seen[url]:
                step["pages"], loaded = [seen[url]], loaded + 1
    return loaded


__all__ = ["note", "note_assignment", "compile_cases", "compile_all", "attempt", "repeated", "scan_history", "read_pages", "number", "same"]
