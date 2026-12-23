"""Running a procedure: its steps one after another through the normal tool dispatcher, each answer checked, no model.

`carry_out` is the only executor. A real run, a rehearsal, a resumed run and the replay of a stored case differ in the `call`
they hand it. It stops at the first step that does not hold and leaves the run exactly there: what was asked, what came back,
which check failed and with what value.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
import uuid
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from src.procedures import pages as page_rules
from src.procedures.program import Env, ProcedureError, Unresolved, answer_for, answer_text, check, holds, inputs_for, resolve
from src.procedures.trace import outcome, payload_of

Call = Callable[[Mapping[str, Any], Dict[str, Any], str], Awaitable[Any]]
MODES = ("run", "rehearse")
SHOWN_CHARS = 12_000


def new_run(proc: Mapping[str, Any], inputs: Optional[Mapping[str, Any]], *, mode: str = "run", trigger: str = "", session_id: str = "",
            request: str = "") -> Dict[str, Any]:
    if mode not in MODES:
        raise ProcedureError(f"mode is one of {', '.join(MODES)}")
    given = inputs_for(proc, inputs)
    return {"run_id": "run_" + uuid.uuid4().hex[:12], "procedure": proc.get("id") or "", "name": proc["name"], "version": proc.get("version") or 1,
            "mode": mode, "state": "running", "inputs": given, "answer": "", "trigger": trigger, "session_id": session_id, "request": request,
            "steps": [{"id": s["id"], "label": s["label"], "tool": f"{s['app']}/{s['tool']}" if s.get("app") else s["tool"], "effect": s["effect"],
                       "state": "waiting"} for s in proc["steps"]],
            "started_at": time.time(), "seconds": 0.0, "model_tokens": 0}


def _loosely(value: Any, env: Env) -> Any:
    """Arguments of a step that will not run: what cannot be known yet is said in its place."""
    if isinstance(value, Mapping) and not any(k in value for k in ("$input", "$result", "$date", "$text")):
        return {k: _loosely(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_loosely(v, env) for v in value]
    try:
        return resolve(value, env)
    except Unresolved as exc:
        return f"<{exc}>"


async def _within(work: Any, seconds: float) -> Any:
    """``work`` with a time limit (nothing to do = just wait). A stored case answers at once and has no event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None if work is None else await work
    return await (asyncio.sleep(seconds) if work is None else asyncio.wait_for(work, seconds))


async def carry_out(proc: Mapping[str, Any], run: Dict[str, Any], call: Call, *, now: Optional[dt.datetime] = None) -> AsyncIterator[Tuple[str, Dict[str, Any]]]:
    """Yields ("start" | "end", step row) while it works and leaves the outcome in ``run``."""
    began, results = time.monotonic(), {r["id"]: r["result"] for r in run["steps"] if r["state"] == "done"}
    env = Env(run["inputs"], results, now or dt.datetime.fromtimestamp(run["started_at"]))
    run["state"] = "running"
    for key in ("failed", "question", "options", "approval_id", "approval"):
        run.pop(key, None)
    try:
        for step, row in zip(proc["steps"], run["steps"]):
            if row["state"] in ("done", "skipped", "would"):
                continue
            if not holds(step.get("when"), env) or (step.get("unless") and holds(step["unless"], env)):
                row.update(state="skipped")
                continue
            rehearsing = run["mode"] == "rehearse" and (step["effect"] != "read" or bool(step.get("rehearse")))
            try:
                if rehearsing and not step.get("rehearse"):
                    row.update(state="would", args=_loosely(step["args"], env))
                    continue
                args = resolve(step["args"], env)
                if rehearsing:
                    args = {**args, **resolve(step["rehearse"]["args"], env)}
                    step = {**step, "tool": step["rehearse"].get("tool") or step["tool"]}
            except (Unresolved, ProcedureError) as exc:
                if rehearsing or (run["mode"] == "rehearse" and any(r["state"] == "would" for r in run["steps"])):
                    row.update(state="would", args=_loosely(step["args"], env), note=str(exc))
                    continue
                row.update(state="failed", note=str(exc))
                run.update(state="failed", failed={"step": step["id"], "why": str(exc), "stage": "arguments"})
                return
            if row.get("reply") is not None:
                args["answer"] = row.pop("reply")
            row.update(args=args, state="running", call_id=f"{run['run_id']}.{step['id']}.{row.get('attempts', 0) + 1}", attempts=row.get("attempts", 0) + 1)
            yield "start", row
            t0 = time.monotonic()
            for turn in range(2):
                try:
                    raw = await _within(call(step, args, row["call_id"]), step["timeout_s"])
                    state, why = outcome(step["tool"], raw)
                except asyncio.TimeoutError:
                    raw, state, why = None, "error", f"it did not answer in {step['timeout_s']} s"
                if state != "error" or step["effect"] != "read" or turn or (step["tool"] == "page_fields" and "Not found on the page" in why):
                    break
                await _within(None, 0.4)
            payload = payload_of(raw)
            row.update(ms=round((time.monotonic() - t0) * 1000), result=payload)
            if state in ("approval", "needs_user"):
                asked = raw.get("ask_user") if isinstance(raw, Mapping) and isinstance(raw.get("ask_user"), Mapping) else payload if isinstance(payload, Mapping) else {}
                row["state"] = "paused"
                run.update(state="paused", question=str(asked.get("question") or why), options=asked.get("options") or [], waiting_step=step["id"])
                if state == "approval":
                    run.update(approval_id=str(asked.get("approval_id") or ""), approval=dict(asked))
                yield "end", row
                return
            if state == "ok":
                row["checked"] = check(step["checks"], payload, env)
                wrong = [c for c in row["checked"] if not c["passed"]]
                if wrong:
                    state, why = "error", "; ".join(_said(c) for c in wrong[:4])
                    run["failed"] = {"step": step["id"], "why": why, "stage": "checks", "checks": wrong}
            if state != "ok":
                row.update(state="failed", note=why)
                run.update(state="failed", failed=run.get("failed") or {"step": step["id"], "why": why, "stage": "call"})
                yield "end", row
                return
            row["state"] = "done"
            results[step["id"]] = payload
            yield "end", row
        if any(r["state"] == "would" for r in run["steps"]) or run["mode"] == "rehearse":
            run["state"] = "rehearsed"
        answer = answer_for(proc.get("answer") or {}, env)
        run["writes"] = bool(answer.get("write"))
        if answer.get("text"):
            try:
                run["answer"] = answer_text(answer, env)
            except (Unresolved, ProcedureError) as exc:
                if run["state"] != "rehearsed":
                    run.update(state="failed", failed={"step": proc["steps"][-1]["id"], "why": str(exc), "stage": "answer"})
                    return
        if run["state"] == "running":
            run["state"] = "done"
    finally:
        run["seconds"] = round(run.get("seconds", 0.0) + time.monotonic() - began, 3)


def _said(row: Mapping[str, Any]) -> str:
    where = row["field"] or "the answer"
    if row.get("why"):
        return f"{where}: {row['why']}"
    found = "nothing" if row.get("found") is None else json.dumps(row["found"], ensure_ascii=False, default=str)[:120]
    return f"{where}: expected {row['op']}" + (f" {json.dumps(row['expected'], ensure_ascii=False, default=str)[:120]}" if row.get("expected") is not None else "") + f", found {found}"


def at_once(steps: AsyncIterator[Any]) -> None:
    """Runs to the end a program whose calls answer immediately (a stored case), without an event loop."""
    async def drain() -> None:
        async for _event in steps:
            pass
    work = drain()
    try:
        while True:
            work.send(None)
    except StopIteration:
        return


# ── stored cases ─────────────────────────────────────────────────────────

def same_call(steps: Sequence[Mapping[str, Any]], step: Mapping[str, Any], args: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The recorded call to this step's tool with these arguments, or the one that shares most of them (some, at least)."""
    rows = [s for s in steps if s["tool"] == step["tool"] and (s.get("app") or "") == (step.get("app") or "")]
    shared = [(sum(s["args"].get(k) == v for k, v in args.items()) - 0.1 * len(set(s["args"]) - set(args)), -i) for i, s in enumerate(rows)]
    best = max(shared, default=None)
    return rows[-best[1]] if best and (best[0] > 0 or not args and not rows[-best[1]]["args"]) else None


class CasePlayer:
    """Answers each step with what the case's tool answered. A call the case does not have is an error."""

    def __init__(self, case: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]):
        self.left = [dict(s) for s in steps]
        self.others = [s for s in case["steps"] if s["ok"]]

    async def __call__(self, step: Mapping[str, Any], args: Dict[str, Any], _call_id: str) -> Any:
        from src.procedures.compiler import PAGE_TOOLS
        reads_page = step["tool"] == "page_fields"
        for i, s in enumerate(self.left):
            if s["tool"] != step["tool"] and not (reads_page and s["tool"] in PAGE_TOOLS):
                continue
            if (s.get("app") or "") != (step.get("app") or ""):
                continue
            del self.left[:i + 1]
            if reads_page and s.get("pages"):
                page = s["pages"][-1]
                got = page_rules.read(page["body"], args["fields"], page["url"])
                ok = not got["missing"]
                return {"structured_content": {"ok": ok, "url": page["url"], "title": got["title"], "fields": got["fields"],
                                               **({} if ok else {"error": "Not found on the page: " + ", ".join(got["missing"])})}}
            return {"structured_content": s["payload"]} if isinstance(s["payload"], dict) else \
                {"output": s["payload"] if isinstance(s["payload"], str) else json.dumps(s["payload"], ensure_ascii=False)}
        same = same_call(self.others, step, args)
        if same:  # a call the model made too, though its answer did not need it
            return {"structured_content": same["payload"]} if isinstance(same["payload"], dict) else {"output": same["payload"]}
        return {"error": f"the case has no call to {step['tool']}", "exit_code": 1}


def replay(proc: Mapping[str, Any], case: Mapping[str, Any], inputs: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The run a stored case gives with this program."""
    run = new_run(proc, inputs)
    at_once(carry_out(proc, run, CasePlayer(case, steps), now=dt.datetime.fromtimestamp(float(case["at"]))))
    return run


# ── the real tools ───────────────────────────────────────────────────────

class Dispatcher:
    """One step as a normal tool call, with the owner, the folder and the gate of whoever asked for the run."""

    def __init__(self, owner: str, *, session_id: str = "", workspace: str = "", workspace_roots: Optional[List[str]] = None,
                 disabled_tools: Any = None, tool_policy: Any = None, security: Any = None, request: str = ""):
        from src.tool_capabilities import ToolRunSecurityContext
        self.owner, self.session_id, self.workspace, self.roots = owner, session_id, workspace, workspace_roots
        self.disabled, self.policy, self.request = set(disabled_tools or ()), tool_policy, request
        self.security = security if security is not None else ToolRunSecurityContext(owner=owner, workspace=workspace, user_request=request)
        self.approved: Any = None
        self.pages: List[Mapping[str, Any]] = []     # what document steps left, for the page open beside the chat

    async def __call__(self, step: Mapping[str, Any], args: Dict[str, Any], call_id: str) -> Any:
        if step.get("app"):
            return await self._app(step, args)
        from src.tool_execution import execute_tool_block
        block = block_for(step["tool"], args)
        exact, self.approved = self.approved, None
        if step.get("confirm") and not self.security.approval_gate_bypassed and self.security.decision_for(block.tool_type, block.content).allowed:
            # Nothing but the procedure asked here, so the yes is for exactly this call, which then passes the gate like any other.
            given = exact is not None and exact.claim(owner=self.owner, session_id=self.session_id, tool_name=block.tool_type, content=block.content,
                                                      workspace=self.workspace or None)
            exact = None
            if not given:
                return self._ask(block, call_id, "The runs this procedure was learned from asked for your approval here.")
        _desc, raw = await execute_tool_block(
            block, session_id=self.session_id or None, disabled_tools=self.disabled, owner=self.owner, workspace=self.workspace or None,
            workspace_roots=self.roots, tool_policy=self.policy, security_context=self.security, call_id=call_id, **({"exact_approval": exact} if exact is not None else {}))
        if isinstance(raw, Mapping) and outcome(step["tool"], raw)[0] == "approval" and not raw.get("ask_user"):
            return self._ask(block, call_id, str(raw.get("error") or ""))
        if isinstance(raw, Mapping) and raw.get("doc_id") and not raw.get("error"):
            self.pages.append(raw)
        return raw

    def _ask(self, block: Any, call_id: str, reason: str) -> Dict[str, Any]:
        """The same sealed card the agent leaves for a call that needs a person."""
        from src.tool_approvals import tool_approval_store
        from src.tool_capabilities import capabilities_for_action
        pending = tool_approval_store.create(
            owner=self.owner, session_id=self.session_id, origin_run_id=self.security.run_id, tool_name=block.tool_type, content=block.content,
            workspace=self.workspace or None, external_untrusted_context_seen=self.security.external_untrusted_context_seen,
            selected_tools=[block.tool_type], continuation_query=self.request, capabilities=capabilities_for_action(block.tool_type, block.content), call_id=call_id)
        return {"output": "Waiting for an exact user approval.", "exit_code": None, "approval_required": True, "ask_user": pending.public_payload(reason=reason)}

    async def _app(self, step: Mapping[str, Any], args: Dict[str, Any]) -> Any:
        from src import assignments
        said, answer, why = await asyncio.to_thread(assignments._call, step["app"], step["tool"], args, int(step["timeout_s"]))
        if said != "ok":
            return {"error": why or "the app refused it", "exit_code": 1}
        return {"structured_content": answer} if isinstance(answer, dict) else {"output": answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)}


def block_for(tool: str, args: Mapping[str, Any]) -> Any:
    """The tool call the agent would have made with these arguments."""
    from src.tool_schemas import ToolBlock, function_call_to_tool_block
    if set(args) == {"content"} and isinstance(args["content"], str):
        return ToolBlock(tool, args["content"])
    body = json.dumps(dict(args), ensure_ascii=False)
    return function_call_to_tool_block(tool, body) or ToolBlock(tool, body)


def shown(run: Mapping[str, Any]) -> Dict[str, Any]:
    """A run for a person or a model: long results cut, nothing else changed."""
    steps = []
    for row in run["steps"]:
        body = json.dumps(row.get("result"), ensure_ascii=False, default=str)
        steps.append({**row, **({"result": body[:SHOWN_CHARS] + "…", "shortened": len(body)} if len(body) > SHOWN_CHARS else {})})
    return {**run, "steps": steps}
