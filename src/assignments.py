"""src/assignments.py -- a request kept as a sequence that can be picked up again.

An assignment is a goal, its inputs and an ordered list of steps. Each step says
what result is expected, how to tell that it is right, and which action gets it:
a tool of a family app, called through the Hub, or an instruction the agent
carries out with its own tools. What every step returned stays on disk, so the
work goes on from the first step without a confirmed result after a cut, a
restart or in another chat.

Three rules:

* **Never twice on a guess.** "Sent" is written before a call. A step found in
  that state asks the receiver for its receipt (`family_delivery_get`, the
  family delivery contract) and is sent again only when the receiver says it
  never arrived. A receiver that cannot answer leaves the step at
  `needs_confirm` until somebody says so.
* **Done means checked.** A step whose answer misses one of its checks is
  `failed`, with the value that was found.
* **A good run is an example.** A finished assignment is recorded in the central
  memory by its goal. `reuse` finds one, copies its steps, puts the new inputs in,
  compares every argument with the schema the app has today and says what it
  changed and what still needs a decision.

Arguments may hold `{"$result": "<step id>"}` (that step's reference, or its
whole answer) and `{"$input": "<name>"}` anywhere.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from src import constants, family_memory
from src.assignment_schemas import CHECK_OPS, READ_ACTIONS, WRITE_ACTIONS

URI = "hoard://faustus/assignment/"
OPEN_STATES = ("waiting", "running", "pending", "needs_confirm", "failed")
MAX_STEPS = 40
_ANSWER_CHARS = 20_000
_FILLED = ("v", "request_id", "flow_id", "scope", "project")


class AssignmentError(ValueError):
    """A request that cannot be carried out, worded for whoever made it."""


# ── storage ──────────────────────────────────────────────────────────────

@contextmanager
def _store() -> Iterator[sqlite3.Connection]:
    path = Path(constants.DATA_DIR) / "assignments.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS assignments
            (id TEXT PRIMARY KEY, owner TEXT NOT NULL, goal TEXT NOT NULL, state TEXT NOT NULL,
             updated_at REAL NOT NULL, revision INTEGER NOT NULL, doc TEXT NOT NULL)""")
        yield db


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load(assignment_id: str, owner: str) -> Dict[str, Any]:
    with _store() as db:
        row = db.execute("SELECT doc, revision FROM assignments WHERE id = ? AND owner = ?", (assignment_id, owner)).fetchone()
    if not row:
        raise AssignmentError(f"There is no assignment '{assignment_id}'")
    return {**json.loads(row[0]), "revision": row[1]}


def _save(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Write `doc` over the revision it was read at; a concurrent change is an error, never an overwrite."""
    body = {k: v for k, v in doc.items() if k != "revision"}
    body["updated_at"] = time.time()
    with _store() as db:
        done = db.execute("UPDATE assignments SET doc = ?, state = ?, updated_at = ?, revision = revision + 1 WHERE id = ? AND revision = ?",
                          (_dump(body), _state(body), body["updated_at"], doc["id"], doc["revision"]))
        if done.rowcount != 1:
            raise AssignmentError("The assignment changed meanwhile; read it again and repeat")
    return {**body, "revision": doc["revision"] + 1}


# ── shape ────────────────────────────────────────────────────────────────

def _text(value: Any, field: str, limit: int = 2000) -> str:
    text = str(value or "").strip()
    if not text:
        raise AssignmentError(f"{field} is required")
    return text[:limit]


def _checks(raw: Any, where: str) -> List[Dict[str, Any]]:
    out = []
    for n, check in enumerate(raw or [], 1):
        if not isinstance(check, dict) or check.get("op", "eq") not in CHECK_OPS:
            raise AssignmentError(f"{where}: check {n} needs field, op ({', '.join(CHECK_OPS)}) and expected")
        field = str(check.get("field") or "")
        if field and not field.startswith("/"):
            raise AssignmentError(f"{where}: check {n}: field is a JSON pointer such as /result/uri")
        out.append({"key": str(check.get("key") or f"check-{n}"), "field": field, "op": check.get("op", "eq"),
                    "expected": check.get("expected")})
    return out


def _refs(value: Any, key: str) -> Iterable[str]:
    if isinstance(value, dict):
        if set(value) == {key}:
            yield str(value[key])
            return
        for item in value.values():
            yield from _refs(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from _refs(item, key)


def _steps(raw: Any, inputs: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise AssignmentError("steps: at least one step is needed")
    if len(raw) > MAX_STEPS:
        raise AssignmentError(f"steps: at most {MAX_STEPS}")
    out: List[Dict[str, Any]] = []
    seen: List[str] = []
    for n, step in enumerate(raw, 1):
        if not isinstance(step, dict):
            raise AssignmentError(f"steps: step {n} is not an object")
        sid = str(step.get("id") or f"step-{n}").strip()
        if not re.fullmatch(r"[\w.-]{1,60}", sid) or sid in seen:
            raise AssignmentError(f"steps: step {n} needs an id of its own (letters, digits, '.', '-', '_')")
        app, tool = str(step.get("app") or "").strip(), str(step.get("tool") or "").strip()
        instruction = str(step.get("instruction") or "").strip()[:4000]
        if bool(app) != bool(tool) or not (app or instruction):
            raise AssignmentError(f"{sid}: say either app and tool, or an instruction")
        arguments = step.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise AssignmentError(f"{sid}: arguments is an object")
        needs = list(dict.fromkeys([*map(str, step.get("needs") or []), *_refs(arguments, "$result")]))
        unknown = [x for x in needs if x not in seen]
        if unknown:
            raise AssignmentError(f"{sid}: needs a later or unknown step ({', '.join(unknown)})")
        missing = [x for x in _refs(arguments, "$input") if x not in inputs]
        if missing:
            raise AssignmentError(f"{sid}: the input {', '.join(missing)} is not among the inputs")
        seen.append(sid)
        out.append({"id": sid, "expected": _text(step.get("expected"), f"{sid}: expected"), "needs": needs,
                    "checks": _checks(step.get("checks"), sid), "app": app, "tool": tool, "arguments": arguments,
                    "instruction": instruction, "state": "waiting", "attempts": 0, "result": None, "answer": None,
                    "checked": [], "note": ""})
    return out


def _state(doc: Dict[str, Any]) -> str:
    states = {s["state"] for s in doc["steps"]}
    if states == {"done"}:
        return "done"
    for state in ("needs_confirm", "failed", "pending", "running"):
        if state in states:
            return state
    return "in_progress" if "done" in states else "waiting"


def _next(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    done = {s["id"] for s in doc["steps"] if s["state"] == "done"}
    return next((s for s in doc["steps"] if s["state"] != "done" and set(s["needs"]) <= done), None)


def view(doc: Dict[str, Any], *, full: bool = False) -> Dict[str, Any]:
    """What a person or a model needs to go on: the state, the last result and the next step."""
    upcoming = _next(doc)
    confirmed = [s for s in doc["steps"] if s["state"] == "done"]
    steps = []
    for s in doc["steps"]:
        row = {k: s[k] for k in ("id", "expected", "state", "result", "note", "attempts") if s[k] not in (None, "", 0)}
        row["by"] = f"{s['app']}/{s['tool']}" if s["tool"] else "agent"
        if s["checked"]:
            row["checked"] = s["checked"]
        if full or s is upcoming:
            row.update({k: s[k] for k in ("instruction", "arguments", "checks", "needs") if s[k]})
            if full and s["answer"] is not None:
                row["answer"] = s["answer"]
        steps.append(row)
    out = {"id": doc["id"], "uri": URI + doc["id"], "goal": doc["goal"], "result_kind": doc["result_kind"], "state": _state(doc),
           "revision": doc["revision"], "progress": {"done": len(confirmed), "total": len(doc["steps"])}, "inputs": doc["inputs"],
           "steps": steps, "last_result": confirmed[-1]["result"] if confirmed else None,
           "next_step": upcoming["id"] if upcoming else None, "updated_at": doc["updated_at"]}
    for key in ("project", "from_example", "adapted", "to_review", "example"):
        if doc.get(key):
            out[key] = doc[key]
    return out


# ── begin, read ──────────────────────────────────────────────────────────

def begin(data: Dict[str, Any], *, owner: str = "", ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Save a new assignment. Repeating the same `assignment_id` with the same content returns the saved one."""
    inputs = data.get("inputs") or {}
    if not isinstance(inputs, dict):
        raise AssignmentError("inputs is an object {name: value}")
    content = {"goal": _text(data.get("goal"), "goal"), "result_kind": str(data.get("result_kind") or "result").strip()[:80],
               "inputs": inputs, "project": data.get("project") or None, "steps": _steps(data.get("steps"), inputs)}
    scope = data.get("scope") or family_memory.scope_for({**(ctx or {}), "owner": owner})[0]
    assignment_id = str(data.get("assignment_id") or uuid.uuid4().hex[:16]).strip()
    if not re.fullmatch(r"[\w.-]{1,80}", assignment_id):
        raise AssignmentError("assignment_id: letters, digits, '.', '-' and '_'")
    now = time.time()
    doc = {"id": assignment_id, "owner": owner, "scope": scope, **content, "created_at": now, "updated_at": now,
           "fingerprint": hashlib.sha256(_dump(content).encode()).hexdigest(),
           **{k: data[k] for k in ("from_example", "adapted", "to_review") if data.get(k)}}
    with _store() as db:
        db.execute("INSERT OR IGNORE INTO assignments(id, owner, goal, state, updated_at, revision, doc) VALUES(?,?,?,?,?,1,?)",
                   (assignment_id, owner, content["goal"], _state(doc), now, _dump(doc)))
    saved = _load(assignment_id, owner)
    if saved["fingerprint"] != doc["fingerprint"]:
        raise AssignmentError(f"'{assignment_id}' already names a different assignment")
    return view(saved)


def get(assignment_id: str, *, owner: str = "", full: bool = False) -> Dict[str, Any]:
    return view(_load(assignment_id, owner), full=full)


def recent(*, owner: str = "", state: str = "", query: str = "", limit: int = 20) -> Dict[str, Any]:
    """The latest assignments, unfinished ones first unless a state is asked for."""
    sql, args = "SELECT doc, revision FROM assignments WHERE owner = ?", [owner]
    if state == "unfinished":
        sql += " AND state != 'done'"
    elif state:
        sql, args = sql + " AND state = ?", [*args, state]
    if query.strip():
        sql, args = sql + " AND goal LIKE ?", [*args, f"%{query.strip()}%"]
    with _store() as db:
        rows = db.execute(sql + " ORDER BY (state = 'done'), updated_at DESC LIMIT ?", [*args, max(1, min(200, int(limit)))]).fetchall()
    items = []
    for raw, revision in rows:
        full = view({**json.loads(raw), "revision": revision})
        items.append({k: full[k] for k in ("id", "uri", "goal", "state", "progress", "next_step", "last_result", "updated_at")})
    return {"assignments": items}


# ── run a step ───────────────────────────────────────────────────────────

def _resolve(value: Any, doc: Dict[str, Any]) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$input"}:
            return doc["inputs"][value["$input"]]
        if set(value) == {"$result"}:
            return next(s for s in doc["steps"] if s["id"] == value["$result"])["result"]
        return {k: _resolve(v, doc) for k, v in value.items()}
    return [_resolve(v, doc) for v in value] if isinstance(value, list) else value


def _at(value: Any, pointer: str) -> Tuple[bool, Any]:
    for part in pointer.split("/")[1:] if pointer else []:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return False, None
    return True, value


def _kind(value: Any) -> str:
    """The JSON type a `type` check compares with."""
    for kind, types in (("boolean", bool), ("number", (int, float)), ("text", str), ("list", list), ("object", dict)):
        if isinstance(value, types):
            return kind
    return "null"


def _passes(check: Dict[str, Any], answer: Any) -> Dict[str, Any]:
    found, actual = _at(answer, check["field"])
    op, expected = check["op"], check["expected"]
    try:
        ok = found and {"eq": lambda: actual == expected, "ne": lambda: actual != expected,
                        "contains": lambda: expected in actual, "gte": lambda: actual >= expected,
                        "lte": lambda: actual <= expected, "exists": lambda: actual not in (None, "", [], {}),
                        "type": lambda: _kind(actual) == expected, "between": lambda: expected[0] <= actual <= expected[1],
                        "min_items": lambda: isinstance(actual, (list, dict)) and len(actual) >= expected,
                        "matches": lambda: re.search(expected, str(actual)) is not None}[op]()
    except (TypeError, IndexError, re.error):
        ok = False
    shown = actual if len(_dump(actual)) <= 400 else _dump(actual)[:400] + "…"
    return {**check, "passed": bool(ok), "found": shown if found else None}


def _close(step: Dict[str, Any], answer: Any, note: str = "") -> None:
    """Take an answer as the step's result, if it passes the step's checks."""
    ref = answer.get("result") if isinstance(answer, dict) and isinstance(answer.get("result"), dict) else answer
    step["checked"] = [_passes(c, answer) for c in step["checks"]]
    wrong = [c for c in step["checked"] if not c["passed"]]
    step["result"] = {k: ref[k] for k in ("uri", "revision", "locator") if ref.get(k)} \
        if isinstance(ref, dict) and family_memory.valid_uri(ref.get("uri")) else answer
    step["answer"] = answer if len(_dump(answer)) <= _ANSWER_CHARS else {"shortened": _dump(answer)[:_ANSWER_CHARS]}
    step["state"] = "failed" if wrong else "done"
    step["note"] = note or "; ".join(f"{c['key']}: expected {c['op']} {_dump(c['expected'])}, found {_dump(c['found'])}" for c in wrong)


def _catalogue(app: str) -> Dict[str, Dict[str, Any]]:
    status, body = family_memory.hub_call("GET", f"/api/apps/{app}/tools", None, 12)
    if status != 200 or not isinstance(body, dict):
        raise AssignmentError(f"The Hub does not answer for '{app}' now; the step keeps its place")
    return {t["name"]: t.get("inputSchema") or {} for t in body.get("tools") or [] if isinstance(t, dict) and t.get("name")}


def _mismatch(schema: Dict[str, Any], arguments: Dict[str, Any]) -> List[Dict[str, str]]:
    """What the app's schema of today says about these arguments."""
    known = schema.get("properties") or {}
    out = [{"field": f, "reason": "the app now requires it"} for f in schema.get("required") or []
           if f not in arguments and f not in _FILLED]
    if schema.get("additionalProperties") is False:
        out += [{"field": f, "reason": "the app no longer takes it"} for f in arguments if f not in known]
    for field, value in arguments.items():
        choices = (known.get(field) or {}).get("enum")
        if choices and not isinstance(value, dict) and value not in choices:
            out.append({"field": field, "reason": f"the app now takes {', '.join(map(str, choices[:8]))}"})
    return out


def _call(app: str, tool: str, arguments: Dict[str, Any], timeout_s: int = 60) -> Tuple[str, Any, str]:
    """(`ok` | `refused` | `unknown`, answer, reason). `unknown`: it may have arrived."""
    status, body = family_memory.hub_call("POST", f"/api/apps/{app}/call",
                                          {"tool": tool, "arguments": arguments, "timeout_s": timeout_s}, timeout_s + 5)
    if status is None or status >= 500 or not isinstance(body, dict):
        return "unknown", None, "the answer was lost"
    error = body.get("error") or body.get("detail")
    if status != 200 or body.get("ok") is False:
        return "refused", None, str(error or f"HTTP {status}")[:400]
    answer = body.get("result", body)
    if isinstance(answer, dict) and (answer.get("ok") is False or answer.get("status") == "failed"):
        return "refused", answer, str(answer.get("error") or answer.get("code") or "the app refused it")[:400]
    return "ok", answer, ""


def _receipt(app: str, request_id: str, tools: Dict[str, Any]) -> Tuple[str, Any]:
    """What the receiver says about an earlier delivery: done, pending, missing, failed or unknown."""
    if "family_delivery_get" not in tools:
        return "unknown", None
    outcome, answer, _why = _call(app, "family_delivery_get", {"request_id": request_id}, 15)
    if outcome == "ok" and isinstance(answer, dict) and answer.get("request_id") == request_id:
        return str(answer.get("status") or "unknown"), answer
    return ("failed", answer) if isinstance(answer, dict) and answer.get("status") == "failed" else ("unknown", None)


def run(assignment_id: str, *, owner: str = "", step_id: str = "", confirm: bool = False) -> Dict[str, Any]:
    """Carry out the next step (or `step_id`) and keep its answer.

    An agent step is handed back with its instruction: do it and `record` the
    result. `confirm` sends again a step whose arrival could not be settled."""
    doc = _load(assignment_id, owner)
    step = next((s for s in doc["steps"] if s["id"] == step_id), None) if step_id else _next(doc)
    if step is None:
        if step_id:
            raise AssignmentError(f"There is no step '{step_id}'")
        return {**view(doc), "did": "nothing: every step has its result"}
    done = {s["id"] for s in doc["steps"] if s["state"] == "done"}
    if step["state"] == "done":
        return {**view(doc), "did": f"nothing: {step['id']} already has its result"}
    if not set(step["needs"]) <= done:
        raise AssignmentError(f"{step['id']} waits for {', '.join(x for x in step['needs'] if x not in done)}")
    if not step["tool"]:
        return {**view(doc), "do": {"step": step["id"], "instruction": step["instruction"], "expected": step["expected"],
                                    "arguments": _resolve(step["arguments"], doc), "then": "record the result of this step"}}
    tools = _catalogue(step["app"])
    if step["tool"] not in tools:
        step.update(state="failed", note=f"{step['app']} has no tool '{step['tool']}' now")
        return view(_save(doc))
    schema = tools[step["tool"]]
    arguments = _resolve(step["arguments"], doc)
    known = schema.get("properties") or {}
    request_id = step.get("request_id") or f"{doc['id']}.{step['id']}"
    filled = {"v": 1, "request_id": request_id, "flow_id": doc["id"], "scope": doc["scope"], "project": doc["project"]}
    arguments = {**{k: v for k, v in filled.items() if k in known and v is not None}, **arguments}
    step["request_id"] = str(arguments.get("request_id") or request_id)
    if step["state"] in ("running", "pending", "needs_confirm"):
        said, answer = _receipt(step["app"], step["request_id"], tools)
        if said == "done":
            _close(step, answer)
            return view(_save(doc))
        if said == "pending":
            step.update(state="pending", note="the app is still working on it")
            return view(_save(doc))
        if said == "unknown" and not confirm:
            step.update(state="needs_confirm", note=f"it was sent and {step['app']} cannot say whether it arrived; look there, then run it "
                                                    "again with confirm or record its result")
            return view(_save(doc))
    differences = _mismatch(schema, arguments)
    if differences:
        step.update(state="waiting", note="the app's tool changed: " + "; ".join(f"{d['field']} ({d['reason']})" for d in differences))
        return {**view(_save(doc)), "schema_changed": differences}
    step.update(state="running", attempts=step["attempts"] + 1, note="")
    doc = _save(doc)
    step = next(s for s in doc["steps"] if s["id"] == step["id"])
    outcome, answer, why = _call(step["app"], step["tool"], arguments)
    if outcome == "unknown":
        step["note"] = why
    elif outcome == "refused":
        step.update(state="failed", note=why, answer=answer)
    elif isinstance(answer, dict) and answer.get("status") == "pending":
        step.update(state="pending", note="the app is working on it", answer=answer)
    else:
        _close(step, answer)
    return view(_save(doc))


def record(assignment_id: str, step_id: str, result: Any, *, owner: str = "", note: str = "") -> Dict[str, Any]:
    """Keep the result of a step the agent did, or of one confirmed by hand. The step's checks still decide."""
    doc = _load(assignment_id, owner)
    step = next((s for s in doc["steps"] if s["id"] == step_id), None)
    if step is None:
        raise AssignmentError(f"There is no step '{step_id}'")
    if result in (None, "", {}, []):
        raise AssignmentError("result is required: the reference or the data this step produced")
    if step["state"] == "done" and step["answer"] == result:
        return view(doc)
    if step["state"] == "done":
        raise AssignmentError(f"{step_id} already has its result; begin another assignment to redo it")
    step["attempts"] += 1
    _close(step, result, "")
    if note and step["state"] == "done":
        step["note"] = str(note)[:500]
    return view(_save(doc))


def amend(assignment_id: str, *, owner: str = "", step_id: str = "", inputs: Optional[Dict[str, Any]] = None,
          changes: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Change inputs, or a step without a result, and keep what was changed."""
    doc = _load(assignment_id, owner)
    adapted = doc.setdefault("adapted", [])
    for name, value in (inputs or {}).items():
        if doc["inputs"].get(name) != value:
            adapted.append({"what": f"input {name}", "from": doc["inputs"].get(name), "to": value})
            doc["inputs"][name] = value
    if changes:
        step = next((s for s in doc["steps"] if s["id"] == step_id), None)
        if step is None or step["state"] == "done":
            raise AssignmentError("Choose a step without a result to change it")
        allowed = {"expected", "instruction", "app", "tool", "arguments", "checks"}
        if set(changes) - allowed:
            raise AssignmentError(f"A step can change: {', '.join(sorted(allowed))}")
        position = doc["steps"].index(step)
        rebuilt = _steps([{**{k: s[k] for k in ("id", "needs", *allowed)}, **(changes if s is step else {})} for s in doc["steps"]], doc["inputs"])[position]
        for key in changes:
            if step[key] != rebuilt[key]:
                adapted.append({"what": f"{step_id}: {key}", "from": step[key], "to": rebuilt[key]})
        # a changed delivery is another delivery
        if any(step[k] != rebuilt[k] for k in ("app", "tool", "arguments")) and step["attempts"]:
            rebuilt["request_id"] = f"{doc['id']}.{step_id}.{step['attempts'] + 1}"
        doc["steps"][position] = {**rebuilt, "attempts": step["attempts"], "request_id": rebuilt.get("request_id") or step.get("request_id")}
    changed = {a["what"] for a in adapted}
    doc["to_review"] = [r for r in doc.get("to_review") or [] if r["what"] not in changed]
    return view(_save(doc))


# ── examples ─────────────────────────────────────────────────────────────

def _memory(tool: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    outcome, answer, why = _call("mopple", tool, arguments, 20)
    return answer if outcome == "ok" and isinstance(answer, dict) else {"ok": False, "error": why or "the central memory did not answer"}


def keep_as_example(assignment_id: str, *, owner: str = "") -> Dict[str, Any]:
    """Record a finished assignment in the central memory by its goal, so another request finds it."""
    doc = _load(assignment_id, owner)
    if _state(doc) != "done":
        raise AssignmentError("Only an assignment with every result confirmed can be an example")
    if doc.get("example"):
        return view(doc)
    output = next((s["result"] for s in reversed(doc["steps"]) if isinstance(s["result"], dict) and s["result"].get("uri")), None)
    steps = {"goal": doc["goal"], "steps": [{k: s[k] for k in ("id", "expected", "app", "tool", "arguments", "instruction", "checks", "needs")} for s in doc["steps"]]}
    revision = "sha256:" + hashlib.sha256(_dump(steps).encode()).hexdigest()
    run_revision = "sha256:" + hashlib.sha256(_dump([s["answer"] for s in doc["steps"]]).encode()).hexdigest()
    here = URI + doc["id"]
    checks = [{"key": f"{s['id']}.{c['key']}", "field": c["field"], "op": c["op"], "expected": c["expected"], "passed": c["passed"]}
              for s in doc["steps"] for c in s["checked"] if c["op"] in ("eq", "contains", "gte")]
    checks = checks or [{"key": "every-step", "field": "/state", "op": "eq", "expected": "done", "passed": True}]
    saved = _memory("mopple_record_procedure_example", {
        "request_id": f"{doc['id']}.example", "goal": doc["goal"], "result_kind": doc["result_kind"],
        "procedure": {"uri": here, "revision": revision}, "run": {"uri": here, "revision": run_revision, "locator": "run"},
        "output": {"uri": output["uri"], "revision": str(output.get("revision") or run_revision)} if output else {"uri": here, "revision": run_revision},
        "checks": checks, "scope": {k: v for k, v in doc["scope"].items() if k in ("sphere", "project", "world")}})
    if not saved.get("uri"):
        raise AssignmentError(f"The example was not saved: {saved.get('error') or 'no confirmation'}. The assignment stays complete; repeat later")
    doc["example"] = {"uri": saved["uri"], "verified": bool(saved.get("verified"))}
    return view(_save(doc))


def find_examples(goal: str, *, owner: str = "", result_kind: str = "", ctx: Optional[Dict[str, Any]] = None, limit: int = 8) -> Dict[str, Any]:
    """Checked runs whose goal matches: the family's, from the central memory, and the finished assignments here."""
    goal = _text(goal, "goal")
    scope = family_memory.scope_for({**(ctx or {}), "owner": owner})[0]
    found, notes = [], []
    words = [w for w in re.findall(r"\w{4,}", goal.lower())]
    asked: List[str] = []
    for query in [goal, *sorted(set(words), key=len, reverse=True)[:3]]:
        if query in asked or len(found) >= limit:
            continue
        asked.append(query)
        answer = _memory("mopple_procedure_examples", {"goal": query, "limit": limit, "scope": scope, "scope_mode": "sphere",
                                                       **({"result_kind": result_kind} if result_kind else {})})
        if not isinstance(answer.get("items"), list):
            notes.append(f"The central memory was not read: {answer.get('error')}")
            break
        known = {f["uri"] for f in found}
        found += [{"uri": i["uri"], "goal": i.get("goal"), "result_kind": i.get("result_kind"), "procedure": i.get("procedure"),
                   "run": i.get("run"), "output": i.get("output"), "checks": i.get("checks") or [], "from": "memory"}
                  for i in answer["items"] if i.get("uri") not in known]
    recorded = {str((f["procedure"] or {}).get("uri")) for f in found}
    with _store() as db:
        rows = db.execute("SELECT doc FROM assignments WHERE owner = ? AND state = 'done' ORDER BY updated_at DESC LIMIT 200", (owner,)).fetchall()
    scored = []
    for (raw,) in rows:
        doc = json.loads(raw)
        hits = sum(w in doc["goal"].lower() for w in set(words)) if words else int(goal.lower() in doc["goal"].lower())
        if hits and URI + doc["id"] not in recorded and (not result_kind or doc["result_kind"] == result_kind):
            scored.append((hits, {"uri": URI + doc["id"], "goal": doc["goal"], "result_kind": doc["result_kind"],
                                  "output": doc["steps"][-1]["result"], "from": "assignments"}))
    found += [row for _hits, row in sorted(scored, key=lambda r: -r[0])]
    return {"examples": found[:limit], **({"notes": notes} if notes else {})}


def _same(value: Any, old: Any, name: str) -> Any:
    """`value` with every occurrence of an old literal input turned into a named input."""
    if value == old and old not in (None, "", True, False):
        return {"$input": name}
    if isinstance(value, dict):
        return {k: _same(v, old, name) for k, v in value.items()}
    return [_same(v, old, name) for v in value] if isinstance(value, list) else value


def reuse(goal: str, *, example: str = "", inputs: Optional[Dict[str, Any]] = None, owner: str = "", assignment_id: str = "",
          result_kind: str = "", project: Any = None, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A new assignment made from an example: its steps, the new inputs, and what is different.

    Without `example`, the best match for the goal is taken. `adapted` says what
    was changed; `to_review` what still carries a value of the earlier run or no
    longer fits the app's tool, to settle with `amend` before that step runs."""
    inputs = dict(inputs or {})
    if not example:
        options = find_examples(goal, owner=owner, result_kind=result_kind, ctx=ctx, limit=5)
        if not options["examples"]:
            raise AssignmentError("No checked example matches that goal" + (f" ({options['notes'][0]})" if options.get("notes") else "")
                                  + "; begin the assignment with its steps")
        chosen = options["examples"][0]
    else:
        chosen = {"uri": example}
        if not example.startswith(URI):
            match = family_memory.valid_uri(example)
            if not match:
                raise AssignmentError("example is the address of an example or of an assignment")
            listed = _memory("mopple_procedure_examples", {"goal": "", "limit": 200, "scope_mode": "all"}).get("items") or []
            chosen = next((i for i in listed if i.get("uri") == example), None)
            if chosen is None:
                raise AssignmentError("The central memory does not have that example now")
    origin = chosen["uri"] if chosen["uri"].startswith(URI) else str((chosen.get("procedure") or {}).get("uri") or "")
    adapted: List[Dict[str, Any]] = []
    review: List[Dict[str, Any]] = []
    if origin.startswith(URI):
        try:
            old = _load(origin[len(URI):], owner)
        except AssignmentError:
            raise AssignmentError("The steps of that example are not on this installation any more") from None
        merged = {**old["inputs"], **inputs}
        steps = [{k: s[k] for k in ("id", "expected", "needs", "checks", "app", "tool", "arguments", "instruction")} for s in old["steps"]]
        for name, value in inputs.items():
            if name in old["inputs"] and old["inputs"][name] != value:
                steps = [{**s, "arguments": _same(s["arguments"], old["inputs"][name], name)} for s in steps]
                adapted.append({"what": f"input {name}", "from": old["inputs"][name], "to": value})
            elif name not in old["inputs"]:
                adapted.append({"what": f"input {name}", "from": None, "to": value})
        review += [{"what": f"input {name}", "value": value, "reason": "it is the value of the earlier run"}
                   for name, value in old["inputs"].items() if name not in inputs]
        catalogues: Dict[str, Any] = {}
        for s in steps:
            for check in s["checks"]:
                for name, value in old["inputs"].items():
                    if name in inputs and check["expected"] == value and value not in (None, "", True, False):
                        check["expected"] = inputs[name]
            if not s["tool"]:
                continue
            if s["app"] not in catalogues:
                try:
                    catalogues[s["app"]] = _catalogue(s["app"])
                except AssignmentError as exc:
                    catalogues[s["app"]] = str(exc)
            tools = catalogues[s["app"]]
            if isinstance(tools, str):
                review.append({"what": f"{s['id']}: arguments", "reason": f"not compared with the app's tool: {tools}"})
            elif s["tool"] not in tools:
                review.append({"what": f"{s['id']}: tool", "reason": f"{s['app']} has no tool '{s['tool']}' now"})
            else:
                review += [{"what": f"{s['id']}: arguments", "field": d["field"], "reason": d["reason"]}
                           for d in _mismatch(tools[s["tool"]], s["arguments"])]
        kind, project = result_kind or old["result_kind"], project or old["project"]
    else:
        # another app's procedure: follow it and answer for the same checks
        merged, kind = inputs, result_kind or chosen.get("result_kind") or "result"
        procedure = chosen.get("procedure") or {}
        steps = [{"id": "follow", "expected": f"A {kind} that passes the checks of the example",
                  "instruction": f"Read the procedure at {procedure.get('uri')} and follow it for: {goal}. The run to compare with is "
                                 f"{(chosen.get('run') or {}).get('uri')} and its result {(chosen.get('output') or {}).get('uri')}.",
                  "checks": [{k: c.get(k) for k in ("key", "field", "op", "expected")} for c in chosen.get("checks") or []]}]
        review.append({"what": "follow: checks", "reason": "they come from the example; change the expected values that depend on the input"})
    return begin({"assignment_id": assignment_id, "goal": goal, "result_kind": kind, "inputs": merged, "steps": steps, "project": project,
                  "from_example": {"uri": chosen["uri"], "goal": chosen.get("goal"), "output": chosen.get("output")},
                  "adapted": adapted, "to_review": review}, owner=owner, ctx=ctx)


# ── one entry for every caller ───────────────────────────────────────────


def _learned(result: Dict[str, Any], owner: str) -> Dict[str, Any]:
    """A finished assignment is also a case the procedures learn from (src/procedures/detect.py)."""
    if result["state"] == "done":
        from src.procedures import turn
        turn.learn_assignment(owner, result["id"])
    return result


def call(arguments: Dict[str, Any], *, owner: str = "", ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    args = dict(arguments or {})
    action = str(args.get("action") or "list").strip().lower()
    wanted = str(args.get("assignment_id") or "").strip()
    if wanted.startswith(URI):
        wanted = wanted[len(URI):]
    if action == "list":
        return recent(owner=owner, state=str(args.get("state") or ""), query=str(args.get("goal") or ""), limit=args.get("limit") or 20)
    if action == "examples":
        return find_examples(str(args.get("goal") or ""), owner=owner, result_kind=str(args.get("result_kind") or ""), ctx=ctx)
    if action == "begin":
        return begin({**args, "assignment_id": wanted}, owner=owner, ctx=ctx)
    if action == "reuse":
        return reuse(str(args.get("goal") or ""), example=str(args.get("example") or ""), inputs=args.get("inputs"), owner=owner, ctx=ctx,
                     assignment_id=wanted, result_kind=str(args.get("result_kind") or ""), project=args.get("project"))
    if action not in (*READ_ACTIONS, *WRITE_ACTIONS):
        raise AssignmentError("action must be one of: " + ", ".join((*READ_ACTIONS, *WRITE_ACTIONS)))
    if not wanted:
        raise AssignmentError("assignment_id is required")
    if action == "get":
        return get(wanted, owner=owner, full=bool(args.get("full")))
    if action == "run":
        return _learned(run(wanted, owner=owner, step_id=str(args.get("step_id") or ""), confirm=bool(args.get("confirm"))), owner)
    if action == "record":
        return _learned(record(wanted, str(args.get("step_id") or ""), args.get("result"), owner=owner, note=str(args.get("note") or "")), owner)
    if action == "amend":
        return amend(wanted, owner=owner, step_id=str(args.get("step_id") or ""), inputs=args.get("inputs"), changes=args.get("changes"))
    return keep_as_example(wanted, owner=owner)


def render(result: Dict[str, Any]) -> str:
    """Short plain text for a model or a terminal."""
    if "assignments" in result:
        rows = [f"- {a['id']} [{a['state']} {a['progress']['done']}/{a['progress']['total']}] {a['goal']}" + (f" — next: {a['next_step']}" if a["next_step"] else "")
                for a in result["assignments"]]
        return "\n".join(rows) or "No assignments."
    if "examples" in result:
        rows = [f"- {e['uri']} ({e.get('result_kind')}): {e.get('goal')}" for e in result["examples"]]
        return "\n".join([*(rows or ["No checked example matches."]), *result.get("notes", [])])
    lines = [f"{result['id']} [{result['state']}] {result['goal']} — {result['progress']['done']}/{result['progress']['total']} results confirmed"]
    for s in result["steps"]:
        lines.append(f"  [{s['state']}] {s['id']} ({s['by']}): {s['expected']}" + (f" -> {_dump(s['result'])[:200]}" if s.get("result") is not None else "")
                     + (f" — {s['note']}" if s.get("note") else ""))
    for r in result.get("to_review") or []:
        lines.append(f"  review {r['what']}" + (f".{r['field']}" if r.get("field") else "") + f": {r['reason']}")
    if result.get("do"):
        lines.append(f"Do now ({result['do']['step']}): {result['do']['instruction']}\nThen record its result with step_id={result['do']['step']}.")
    elif result.get("next_step"):
        lines.append(f"Next: {result['next_step']}")
    return "\n".join(lines)


__all__ = ["begin", "get", "recent", "run", "record", "amend", "keep_as_example", "find_examples", "reuse", "call", "render", "view",
           "AssignmentError", "URI"]
