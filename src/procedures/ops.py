"""One entry to the procedures for the chat's tools, the MCP server, the HTTP routes and the scheduler."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Mapping, Optional, Tuple

from src import procedures
from src.procedures.program import Env, ProcedureError, inputs_for, normalise, resolve
from src.procedures.schemas import PROCEDURE_TOOL_SCHEMAS, TOOLS

def _case_row(case: Mapping[str, Any]) -> Dict[str, Any]:
    return {"id": case["id"], "request": case["request"], "answer": case["answer"][:600], "inputs": case.get("inputs") or {}, "at": case["at"],
            "tokens": case.get("tokens") or 0, "seconds": case.get("seconds") or 0}


def app_name(step: Mapping[str, Any]) -> str:
    """The app a step belongs to, by the name its connection has."""
    if step.get("app") or not step["tool"].startswith("mcp__"):
        return str(step.get("app") or "")
    from src.tool_utils import get_mcp_manager
    server = step["tool"].split("__")[1]
    return str((getattr(get_mcp_manager(), "_connections", {}).get(server) or {}).get("name") or server)


def full(owner: str, ref: str, version: Optional[int] = None) -> Dict[str, Any]:
    from src.procedures import store
    proc = procedures.get(owner, ref, version=version)
    proc["steps"] = [{**s, "app_name": app_name(s)} for s in proc["steps"]]
    return {**proc, "cases": [_case_row(c) for c in store.cases(owner, procedure_id=proc["id"])], "runs": store.runs(owner, proc["id"], 20)}


def _read(tool: str, args: Mapping[str, Any], owner: str) -> Dict[str, Any]:
    from src.procedures import detect, pages, runner, store
    ref = str(args.get("id") or "").strip()
    if tool == "procedures_list":
        return {"procedures": procedures.listing(owner, status=str(args.get("status") or ""), query=str(args.get("query") or "")), "repeated": detect.repeated(owner)}
    if tool == "procedures_get":
        return {"run": runner.shown(store.get_run(owner, str(args["run_id"])))} if args.get("run_id") else full(owner, _needs(ref), args.get("version"))
    if tool == "procedures_compile":
        found = detect.scan_history(owner, days=int(args.get("days") or 60)) if args.get("scan") else None
        if not args.get("cases"):
            return {**({"scanned": found} if found else {}), **detect.compile_all(owner)}
        cases = store.cases(owner, ids=[str(c) for c in args["cases"]])
        if args.get("read_pages"):
            detect.read_pages(cases)
        return {"compiled": [detect.compile_cases(owner, cases, name=str(args.get("name") or ""))]}
    if tool == "procedures_edit":
        changes = dict(args.get("changes") or {})
        if args.get("new"):
            known = {k: changes[k] for k in procedures.FIELDS if k in changes}
            normalise(known)
            return procedures.create(owner, **known, status=str(changes.get("status") or "active"), note=str(args.get("note") or ""))
        if args.get("step"):
            changes["step"] = args["step"]
        return procedures.edit(owner, _needs(ref), changes, note=str(args.get("note") or ""))
    if tool == "procedures_disable":
        return procedures.set_status(owner, _needs(ref), "active" if args.get("on") else "disabled")
    if tool == "procedures_versions":
        if args.get("use"):
            procedures.use_version(owner, _needs(ref), int(args["use"]))
        proc = store.get(owner, _needs(ref))
        return {"id": proc["id"], "name": proc["name"], "versions": store.versions(owner, proc["id"])}
    if tool == "page_fields":
        return pages.page_fields(str(args.get("url") or ""), args.get("fields") or {}, tier=str(args.get("tier") or "auto"))
    raise ProcedureError(f"Unknown tool: {tool}")


def _needs(ref: str) -> str:
    if not ref:
        raise ProcedureError("id is required: the id or the name of the procedure")
    return ref


async def call(tool: str, args: Mapping[str, Any], *, owner: str, ctx: Optional[Mapping[str, Any]] = None, trigger: str = "tool") -> Dict[str, Any]:
    args, ctx = dict(args or {}), ctx or {}
    if tool != "procedures_run":
        return await asyncio.to_thread(_read, tool, args, owner)
    from src.procedures import runner, store
    session, workspace = str(ctx.get("session_id") or ""), str(ctx.get("workspace") or "")
    executor = runner.Dispatcher(owner, session_id=session, workspace=workspace, disabled_tools=ctx.get("disabled_tools"), tool_policy=ctx.get("tool_policy"),
                                 security=ctx.get("security_context"))
    if args.get("resume"):
        return await procedures.resume(owner, str(args["resume"]), answer=args.get("answer"), executor=executor)
    proc = store.get(owner, _needs(str(args.get("id") or "").strip()))
    return await procedures.run(owner, proc["id"], args.get("inputs") or {}, mode=str(args.get("mode") or "run"), session_id=session, workspace=workspace,
                                executor=executor, trigger=trigger)


def for_schedule(owner: str, prompt: Any) -> str:
    """The prompt of a `run_procedure` task, looked at when it is made: a wrong name or a missing input is said now, not that night."""
    if isinstance(prompt, str):
        try:
            prompt = json.loads(prompt) if prompt.strip().startswith("{") else {"procedure": prompt.strip()}
        except ValueError as exc:
            raise ProcedureError('The prompt is {"procedure": id or name, "inputs": {parameter: value}}') from exc
    ref, inputs = str((prompt or {}).get("procedure") or "").strip(), (prompt or {}).get("inputs") or {}
    if not ref or not isinstance(inputs, Mapping):
        raise ProcedureError('Say which one: {"procedure": id or name, "inputs": {parameter: value}}')
    proc = procedures.get(owner, ref)
    if proc["status"] == "disabled":
        raise ProcedureError(f"'{proc['name']}' is off")
    inputs_for(proc, resolve(inputs, Env({})))
    return json.dumps({"procedure": proc["id"], "inputs": dict(inputs)}, ensure_ascii=False)


async def scheduled_entry(owner: str, prompt: str = "", **_kwargs: Any) -> Tuple[str, bool]:
    """The `run_procedure` task action. The task's prompt is {"procedure": id or name, "inputs": {...}}. An input may be
    {"$date": 14}: that many days from the day it runs."""
    try:
        wanted = json.loads(prompt) if prompt.strip().startswith("{") else {"procedure": prompt.strip()}
        inputs = resolve(wanted.get("inputs") or {}, Env({}))
        run = await procedures.run(owner or "", str(wanted.get("procedure") or ""), inputs, trigger="task")
    except (ValueError, ProcedureError) as exc:
        return str(exc), False
    if run["state"] == "done":
        return run["answer"] or f"{run['name']}: hecho", True
    if run["state"] == "paused":
        return f"{run['name']} espera tu respuesta: {run.get('question')}", False
    return f"{run['name']} se paró en «{run['failed']['step']}»: {run['failed']['why']}", False


# ── text for a model or a terminal ───────────────────────────────────────

def _short(value: Any, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def _condition(c: Mapping[str, Any]) -> str:
    return f"{_short(c['value'], 160)} {c['op']}" + (f" {_short(c['expected'], 80)}" if c.get("expected") is not None else "")


def render(tool: str, out: Mapping[str, Any]) -> str:
    if tool == "page_fields":
        return json.dumps({k: v for k, v in out.items() if k != "document"}, ensure_ascii=False, default=str)
    if "procedures" in out:
        rows = [f"- {p['id']} [{p['status']} v{p['version']}] {p['name']} ({', '.join(p['params']) or 'no inputs'}): {p['numbers']['runs']} runs, "
                f"{p['numbers']['without_model']} without model, {p['numbers']['tokens_saved']} tokens saved" for p in out["procedures"]]
        again = [f"- {r['times']} times: {_short(r['last'], 120)} (cases {', '.join(r['cases'])})" for r in out.get("repeated") or []]
        return "\n".join([*(rows or ["No procedures yet."]), *(["Repeats, not a procedure yet:", *again] if again else [])])
    if "compiled" in out:
        rows = [f"Compiled: {p['name']} ({p['id']})" for p in out["compiled"]] + [f"Not compiled ({r['times']} times): {_short(r['last'], 100)}: {r['why']}" for r in out.get("not_compiled") or []]
        return "\n".join(rows) or "Nothing has been solved three times the same way yet."
    if "run" in out or "run_id" in out:
        run = out.get("run") or out
        lines = [f"{run['name']} v{run['version']} [{run['state']}] run {run['run_id']}"]
        for s in run["steps"]:
            lines.append(f"  [{s['state']}] {s['id']}: {s['tool']}" + (f" {_short(s['args'])}" if s["state"] in ("would", "failed", "paused") and "args" in s else "")
                         + (f" -> {_short(s['result'], 2000 if s['state'] == 'failed' else 300)}" if s.get("result") is not None else "") + (f" — {s['note']}" if s.get("note") else ""))
        if run.get("failed"):
            lines.append(f"Stopped at {run['failed']['step']}: {run['failed']['why']}. The steps marked done are done; go on from there with your tools.")
        if run.get("question"):
            lines.append(f"It asks: {run['question']} — resume with resume={run['run_id']} and answer.")
        return "\n".join([*lines, *([f"Answer: {run['answer']}"] if run.get("answer") else [])])
    if "versions" in out:
        return "\n".join([out["name"], *(f"- v{v['version']}{' (in use)' if v['current'] else ''}: {v['note'] or v['made_by']}" for v in out["versions"])])
    lines = [f"{out['name']} ({out['id']}) [{out['status']}] v{out['version']}"]
    if out.get("phrases"):
        lines.append("Asked as: " + " | ".join(out["phrases"][:6]))
    lines += [f"  input {p['name']} ({p['type']}{'' if p['required'] else ', optional'}): e.g. {_short(p['example'], 60)}" for p in out.get("params") or []]
    lines += [f"  {s['id']} [{s['effect']}] {s.get('app', '')}{'/' if s.get('app') else ''}{s['tool']} {_short(s['args'], 600)}"
              + (f" only if {_condition(s['when'])}" if s.get("when") else "") + (f" unless {_condition(s['unless'])}" if s.get("unless") else "")
              + (f" checks: {'; '.join(c['key'] for c in s['checks'])}" if s.get("checks") else "") for s in out.get("steps") or []]
    answer = out.get("answer") or {}
    while answer.get("when"):
        lines.append(f"  answer if {_condition(answer['when'])}: {_short({k: v for k, v in answer.items() if k not in ('when', 'else')}, 800)}")
        answer = answer.get("else") or {}
    lines.append(f"  answer: {_short(answer, 800)}")
    tested = out.get("tested") or {}
    if tested:
        lines.append(f"  tested: {tested.get('passed')} of {tested.get('total')} cases")
    return "\n".join(lines)


__all__ = ["call", "render", "full", "scheduled_entry", "TOOLS", "PROCEDURE_TOOL_SCHEMAS"]
