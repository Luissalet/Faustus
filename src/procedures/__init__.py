"""Procedures: what Faustus has solved the same way three times, kept as a program that runs without a model.

* `program`   the document: parameters, steps with checks, answer; and how its values are read
* `trace`     what the tools of a turn were asked and answered, and which calls mattered
* `compiler`, `answer`   from solved cases to a program
* `runner`    the only executor: real runs, rehearsals, resumed runs and the replay of stored cases
* `repair`    a step that no longer holds: the model takes over from it, and what it does becomes the next version
* `pages`     reading a page with rules, and learning them
* `detect`    noticing repetition; `match` recognising a request; `turn` the agent loop's side of it
* `store`     versions, cases and runs

This module is what the rest of Faustus and the other programs call. The document is described in docs/api/procedures.md.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

from src.procedures.program import ProcedureError

FIELDS = ("name", "intent", "phrases", "params", "steps", "answer")


def create(owner: str, *, name: str, steps: Iterable[Mapping[str, Any]], params: Iterable[Mapping[str, Any]] = (), intent: str = "",
           phrases: Iterable[str] = (), answer: Any = None, origin: str = "manual", source_ref: str = "", status: str = "draft",
           cases: Iterable[Mapping[str, Any]] = (), note: str = "") -> Dict[str, Any]:
    """A procedure written by somebody or taken from a demonstration."""
    from src.procedures import store
    proc = store.create(owner, {"name": name, "steps": list(steps), "params": list(params), "intent": intent, "phrases": list(phrases), "answer": answer},
                        origin=origin, source_ref=source_ref, status=status, note=note, made_by=origin)
    for case in cases:
        store.keep_case(owner, proc["id"], case)
    return proc


def get(owner: str, ref: str, *, version: Optional[int] = None) -> Dict[str, Any]:
    from src.procedures import store
    proc = store.get(owner, ref, version)
    return {**proc, "numbers": store.numbers(owner, proc["id"])}


def listing(owner: str, *, status: str = "", query: str = "") -> List[Dict[str, Any]]:
    from src.procedures import store
    from src.procedures.program import fold
    wanted = fold(query).split()
    out = []
    for proc in store.every(owner, status=status):
        text = fold(" ".join([proc["name"], proc["intent"], *proc["phrases"]]))
        if all(w in text for w in wanted):
            out.append({k: proc[k] for k in ("id", "name", "intent", "phrases", "status", "origin", "source_ref", "version", "updated_at")}
                       | {"params": [p["name"] for p in proc["params"]], "steps": len(proc["steps"]), "writes_with_model": bool(proc["answer"].get("write")),
                          "numbers": store.numbers(owner, proc["id"]), "notice": proc["meta"].get("notice")})
    return out


def edit(owner: str, ref: str, changes: Mapping[str, Any], *, note: str = "", made_by: str = "person", activate: bool = True) -> Dict[str, Any]:
    """A new version with these fields changed. ``step`` changes one step: ``{"step": {"id": "find", "args": {...}}}``."""
    from src.procedures import repair, store
    proc = store.get(owner, ref)
    doc = {k: proc[k] for k in FIELDS}
    changes = dict(changes or {})
    one = changes.pop("step", None)
    unknown = set(changes) - set(FIELDS)
    if unknown:
        raise ProcedureError(f"What can change: {', '.join(FIELDS)} and step (not {', '.join(sorted(unknown))})")
    if not changes and not one:
        raise ProcedureError("Say what changes")
    doc.update(changes)
    if one:
        rows = [dict(s) for s in doc["steps"]]
        row = next((r for r in rows if r["id"] == one.get("id")), None)
        if row is None:
            raise ProcedureError(f"There is no step '{one.get('id')}'")
        row.update({k: v for k, v in one.items() if k != "id"})
        doc["steps"] = rows
    from src.procedures.program import normalise
    doc = normalise(doc)
    if doc == normalise({k: proc[k] for k in FIELDS}):
        return get(owner, proc["id"])
    report = repair.test(doc, store.cases(owner, procedure_id=proc["id"]))
    store.add_version(owner, proc["id"], doc, note=note, made_by=made_by, tested=report, activate=activate)
    store.set_meta(owner, proc["id"], notice=None, corrections=None)
    return get(owner, proc["id"])


def set_status(owner: str, ref: str, status: str) -> Dict[str, Any]:
    from src.procedures import store
    return store.set_status(owner, ref, status)


def use_version(owner: str, ref: str, version: int) -> Dict[str, Any]:
    from src.procedures import store
    return store.use_version(owner, ref, version)


def versions(owner: str, ref: str) -> List[Dict[str, Any]]:
    from src.procedures import store
    return store.versions(owner, ref)


def delete(owner: str, ref: str) -> Dict[str, Any]:
    from src.procedures import store
    return store.delete(owner, ref)


async def _work(owner: str, proc: Mapping[str, Any], run_: Dict[str, Any], *, workspace: Optional[str], executor: Any, session_id: Optional[str],
                granted: Any = None) -> Dict[str, Any]:
    from src.procedures import runner, store
    call = executor or runner.Dispatcher(owner, session_id=session_id or "", workspace=workspace or "", request=run_.get("request") or "")
    if granted is not None:
        if granted.allow_remaining_actions:
            call.security.approval_gate_bypassed = True         # what is always asked for one by one still is
        else:
            call.approved = granted
        call.security.external_untrusted_context_seen = granted.pending.external_untrusted_context_seen        # what the run had read by then
    async for _event in runner.carry_out(proc, run_, call):
        pass
    store.save_run(owner, run_)
    return runner.shown(run_)


async def run(owner: str, ref: str, inputs: Optional[Mapping[str, Any]] = None, *, mode: str = "run", version: Optional[int] = None,
              session_id: Optional[str] = None, workspace: Optional[str] = None, executor: Any = None, trigger: str = "") -> Dict[str, Any]:
    """Runs a procedure and gives its report. ``mode="rehearse"`` reads for real and says what it would write."""
    from src.procedures import runner, store
    proc = store.get(owner, ref, version)
    if proc["status"] == "disabled":
        raise ProcedureError(f"'{proc['name']}' is off")
    run_ = runner.new_run(proc, inputs, mode=mode, trigger=trigger, session_id=session_id or "")
    return await _work(owner, proc, run_, workspace=workspace, executor=executor, session_id=session_id)


async def resume(owner: str, run_id: str, *, answer: Any = None, allow: Any = None, workspace: Optional[str] = None, executor: Any = None) -> Dict[str, Any]:
    """Goes on from the step that was waiting (or failed). ``answer`` reaches that step's tool as ``args.answer``.

    ``allow`` is what a person says to a step that stopped for a permission: that one call goes through once (``True``), what is left of this
    run too (``"task"``, as in the chat), or the run ends there (``False``).
    A permission that expired meanwhile is asked for again.
    """
    from src.procedures import runner, store
    run_ = store.get_run(owner, run_id)
    if run_["state"] not in ("paused", "failed"):
        raise ProcedureError(f"That run is {run_['state']}; there is nothing to resume")
    proc = store.get(owner, run_["procedure"], run_["version"])
    row = next(r for r in run_["steps"] if r["state"] in ("paused", "failed", "waiting"))
    row["state"] = "waiting"
    granted = None
    if allow is not None and run_.get("approval_id"):
        from src.tool_approval_scopes import DENY_APPROVAL_DECISION, SINGLE_ACTION_APPROVAL_DECISION, TASK_APPROVAL_DECISION
        from src.tool_approvals import tool_approval_store
        granted = tool_approval_store.consume(run_["approval_id"], decision=TASK_APPROVAL_DECISION if allow == "task" else SINGLE_ACTION_APPROVAL_DECISION if allow else DENY_APPROVAL_DECISION,
                                              owner=owner, session_id=run_.get("session_id") or "", allow_continuation=allow == "task")
        if not allow:
            run_["state"] = "cancelled"
            for key in ("question", "options", "approval_id", "approval"):
                run_.pop(key, None)
            store.save_run(owner, run_)
            return runner.shown(run_)
    elif answer is not None and not run_.get("approval_id"):          # a permission is not given in words
        row["reply"] = answer
    return await _work(owner, proc, run_, workspace=workspace, executor=executor, session_id=run_.get("session_id"), granted=granted)


__all__ = ["ProcedureError", "create", "get", "listing", "edit", "set_status", "use_version", "versions", "delete", "run", "resume"]
