"""The agent loop's side: a request that fits a procedure is answered by it, and what the model solves is learned from.

`drive` stands around the loop's own body. It looks for a procedure before the first model call; runs it and streams its steps
as ordinary tool calls; and, when a step does not hold, hands the model the exact state so it goes on from there. When the turn
ends, the case it leaves (or the correction it implies) is worked out on one background thread.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncGenerator, Callable, Dict, List, Mapping, Optional

from src.procedures import detect, match, pages as page_rules, repair, runner, store
from src.procedures.compiler import PAGE_TOOLS
from src.procedures.program import ProcedureError, said
from src.procedures.trace import WRONG, Recorder, borrowed, case_from, leans_on_context, request_text

logger = logging.getLogger(__name__)
_WORK = ThreadPoolExecutor(max_workers=1, thread_name_prefix="procedures")
_OFF = re.compile(r"^\W*(?:cancela|cancelar|dejalo|déjalo|olvidalo|olvídalo|para|stop|cancel|never ?mind|forget it)\W*$", re.I)
_SHOWN = 10_000
GIVE_UP_AFTER = 3


def settled(timeout: float = 60) -> None:
    """Waits for the learning of the turns that already ended."""
    _WORK.submit(lambda: None).result(timeout)


def _event(data: Mapping[str, Any]) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _setting(key: str, default: Any) -> Any:
    try:
        from src.settings import get_setting
        return get_setting(key, default)
    except Exception:  # noqa: BLE001
        return default


def _applies(a: Mapping[str, Any]) -> bool:
    options = a.get("harness_options") or {}
    if not _setting("agent_procedures", True) or a.get("plan_mode") or a.get("_is_teacher_run") or a.get("approved_plan") or options.get("incognito"):
        return False
    if a.get("uploaded_files") or a.get("active_email") or a.get("active_document_pinned") or options.get("runtime_config_trial") is not None:
        return False
    try:
        from src.agent_tools.subagent_tools import _PERMS_CTX
        return _PERMS_CTX.get() is None
    except Exception:  # noqa: BLE001
        return True


def _spanish(text: str) -> bool:
    try:
        from src.reply_language import fallback_language, language_of
        return (language_of(text) or fallback_language() or "es").lower().startswith("es")
    except Exception:  # noqa: BLE001
        return True


class _Watch:
    """What the model's part of the turn said and spent."""

    def __init__(self) -> None:
        self.text, self.metrics, self.stopped, self.done = "", {}, False, False

    def see(self, chunk: str) -> None:
        if not isinstance(chunk, str):
            return
        if chunk.startswith("event: error"):
            self.stopped = True
        if not chunk.startswith("data: "):
            return
        if chunk.startswith("data: [DONE]"):
            self.done = True
            return
        try:
            data = json.loads(chunk[6:])
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if "delta" in data and not data.get("thinking"):
            self.text += str(data["delta"] or "")
        elif kind == "response_replace":
            self.text = str(data.get("text") or "")
        elif kind == "metrics":
            self.metrics = data.get("data") or {}
        elif kind in ("ask_user", "budget_exhausted", "budget_exceeded", "agent_terminal") or data.get("ask_user") or data.get("error"):
            self.stopped = True


def _tool_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """A step as the tool event the chat stores and shows."""
    result = row.get("result")
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=1, default=str) if result is not None else str(row.get("note") or "")
    command = json.dumps(row.get("args") or {}, ensure_ascii=False, default=str)
    return {"round": 1, "tool": row["tool"].split("/")[-1], "desc": row["id"], "command": command, "output": text[:_SHOWN] + (f"\n... (truncated, {len(text)} chars total)" if len(text) > _SHOWN else ""),
            "exit_code": None if row["state"] == "paused" else 0 if row["state"] == "done" else 1, "call_id": row.get("call_id") or "", "duration_ms": row.get("ms") or 0}


def _page_event(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """What a document step did, as the agent loop tells the page: suggestions to look at, or the text as it is now."""
    if raw.get("action") == "suggest":
        return {"type": "doc_suggestions", "doc_id": raw["doc_id"], "suggestions": raw.get("suggestions") or []}
    return {"type": "doc_update", "doc_id": raw["doc_id"], "content": raw.get("content") or "", "version": raw.get("version") or 1,
            "title": raw.get("title") or "", "language": raw.get("language")}


async def _program(proc: Mapping[str, Any], run: Dict[str, Any], call: Any, events: List[Dict[str, Any]]) -> AsyncGenerator[str, None]:
    """The steps as they happen, in the shape of the loop's own tool events."""
    async for kind, row in runner.carry_out(proc, run, call):
        shown = _tool_row(row)
        if kind == "start":
            yield _event({"type": "tool_start", "tool": shown["tool"], "command": shown["command"][:240], "full_command": shown["command"], "round": 1, "call_id": shown["call_id"]})
            continue
        if row["state"] == "paused" and run.get("approval"):
            shown.update(ask_user=run["approval"], output="Waiting for an exact user approval.")
        events.append(shown)
        yield _event({"type": "tool_output", **shown})
        pages = getattr(call, "pages", None)
        while pages:
            yield _event(_page_event(pages.pop(0)))
        if shown.get("ask_user"):
            yield _event({"type": "ask_user", "data": shown["ask_user"]})


def _choice(option: Any) -> str:
    return str(option.get("label") or option.get("value") or "") if isinstance(option, Mapping) else str(option)


def _line(proc: Mapping[str, Any], spanish: bool) -> str:
    return f"_Procedimiento «{proc['name']}», sin modelo._" if spanish else f"_Procedure “{proc['name']}”, no model used._"


def _metrics(proc: Mapping[str, Any], run: Mapping[str, Any], events: List[Dict[str, Any]], model: str) -> Dict[str, Any]:
    return {"model": model, "requested_model": model, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "usage_source": "real", "usage_buckets": [],
            "total_time": run["seconds"], "response_time": run["seconds"], "agent_rounds": 0, "tool_calls": len(events), "tool_events": events,
            "procedure": {"id": proc["id"], "name": proc["name"], "version": proc["version"], "run_id": run["run_id"], "state": run["state"]}}


def _security(a: Mapping[str, Any], request: str) -> Any:
    from src.agent_loop import _workspace_gate_granted
    from src.context_tool_gate import ContextAwareSecurityContext
    from src.tool_capabilities import messages_contain_external_untrusted_context
    exact, workspace, options = a.get("exact_approval"), a.get("workspace"), a.get("harness_options") or {}
    explicit = bool(exact and exact.allow_remaining_actions) or bool(a.get("security_gate_bypass"))
    granted = not explicit and _workspace_gate_granted(a.get("owner"), workspace)
    return ContextAwareSecurityContext(
        external_untrusted_context_seen=bool(a.get("external_untrusted_context_seen")) or bool(exact and exact.pending.external_untrusted_context_seen)
        or messages_contain_external_untrusted_context(a.get("messages") or []),
        approval_gate_bypassed=explicit or granted, workspace_grant_bypass=granted, trusted_workspace=str(options.get("trusted_workspace") or ""),
        trusted_agents=bool(options.get("trusted_agents")), user_request=request, workspace=str(workspace or ""), owner=str(a.get("owner") or ""))


def _waiting(owner: str, a: Mapping[str, Any], request: str) -> Optional[Dict[str, Any]]:
    """The paused run this turn answers: an approval of its card, or the reply to its question."""
    exact, session = a.get("exact_approval"), str(a.get("session_id") or "")
    if exact is not None:
        return store.waiting_run(owner, approval_id=exact.pending.approval_id)
    run = store.waiting_run(owner, session_id=session) if session else None
    if run and (_OFF.match(request) or time.time() - run["started_at"] > 86_400):
        run["state"] = "cancelled"
        store.save_run(owner, run)
        return None
    return run


async def _close(gen: Any) -> None:
    """Closes the loop's body; a failure while closing never hides the error that ended it."""
    ending = sys.exc_info()[1]
    try:
        await gen.aclose()
    except Exception:
        if ending is None:
            raise
        logger.debug("[procedures] the turn also failed to close", exc_info=True)


async def drive(body: Callable[..., AsyncGenerator[str, None]], bound: Any) -> AsyncGenerator[str, None]:
    """The turn, with a procedure in front when one fits and learning behind."""
    a = bound.arguments
    try:
        from src.agent_loop import _extract_last_user_message
        on = _applies(a)
        owner = str(a.get("owner") or "")
        request = request_text(_extract_last_user_message(a.get("messages") or [])) if on else ""
    except Exception:  # noqa: BLE001 - a turn never depends on this
        logger.debug("[procedures] not consulted", exc_info=True)
        on, owner, request = False, "", ""
    if not on or not request:
        gen = body(*bound.args, **bound.kwargs)
        try:
            async for chunk in gen:
                yield chunk
        finally:
            await _close(gen)
        return

    recorder, watch, events, run, proc, began = Recorder(), _Watch(), [], None, None, time.monotonic()
    session, trigger = str(a.get("session_id") or ""), "task" if a.get("workload") == "background" else "chat"
    review: Optional[match.Match] = None
    if WRONG.match(request) and session:
        _WORK.submit(_quiet, _disputed, owner, session, _last_reply(a.get("messages") or []))
    with recorder:
        try:
            run = _waiting(owner, a, request)
            offers: List[match.Match] = []
            if run is not None:
                proc = store.get(owner, run["procedure"], run["version"])
                row = next(r for r in run["steps"] if r["state"] == "paused")
                row["state"] = "waiting"
                if a.get("exact_approval") is None:
                    row["reply"] = request
            elif a.get("exact_approval") is None:
                offers = match.find(owner, request)
                if offers and offers[0].sure and (not leans_on_context(request) or offers[0].score == 2.0):
                    if (offers[0].proc["meta"].get("notice") or {}).get("kind") == "disputed" and offers[0].score != 2.0:
                        review = offers[0]           # its last answer was called wrong: the model solves this one and the two are compared
                    else:
                        proc = offers[0].proc
                        run = runner.new_run(proc, offers[0].inputs, trigger=trigger, session_id=session, request=request)
                    offers = []
            if run is not None:
                call = runner.Dispatcher(owner, session_id=session, workspace=str(a.get("workspace") or ""), workspace_roots=a.get("workspace_roots"),
                                         disabled_tools=a.get("disabled_tools"), tool_policy=a.get("tool_policy"), security=_security(a, request), request=request)
                call.approved = a.get("exact_approval")
        except Exception:  # noqa: BLE001 - without a procedure there is still a model
            logger.warning("[procedures] could not start one", exc_info=True)
            run, proc, offers = None, None, []
        if run is not None and proc is not None:
            async for chunk in _program(proc, run, call, events):
                yield chunk
            writes = run["state"] == "done" and run.get("writes")
            if run["state"] != "failed" and not writes:
                text = run["answer"] or "\n- ".join([run["question"], *map(_choice, run.get("options") or ())] if run.get("question") else []) or ("Hecho." if _spanish(request) else "Done.")
                if run["state"] == "done":
                    text += "\n\n" + _line(proc, _spanish(request))
                store.save_run(owner, run)
                if run["state"] == "done" and (proc["meta"].get("notice") or {}).get("kind") != "disputed":
                    store.set_meta(owner, proc["id"], notice=None, corrections=None)
                if run["state"] == "paused" and run.get("approval_id"):
                    text = ""
                if text:
                    yield _event({"delta": text})
                yield _event({"type": "metrics", "data": _metrics(proc, run, events, str(a.get("model") or ""))})
                yield "data: [DONE]\n\n"
                return
            outside = bool(getattr(call.security, "external_untrusted_context_seen", True))
            told = repair.for_writing(proc, run, outside=outside) if writes else repair.handover(proc, run, _page_read(recorder.calls), outside=outside)
            a["messages"] = _around_request(a["messages"], *told)
            if a.get("exact_approval") is not None:
                a["exact_approval"] = None          # it was used by the step it was given for
            logger.info("[procedures] '%s' %s; the model goes on", proc["name"], "needs words" if writes else f"stopped at {run['failed']['step']}: {run['failed']['why']}")
        elif offers:
            a["messages"] = [*a["messages"], {"role": "system", "content": _offer(offers)}]
            a["forced_tools"] = set(a.get("forced_tools") or ()) | {"procedures_run"}
        before = len(recorder.calls)
        gen = body(*bound.args, **bound.kwargs)
        try:
            async for chunk in gen:
                watch.see(chunk)
                yield _with_steps(chunk, events, proc, run) if events else chunk
        finally:
            await _close(gen)
    if watch.stopped or not watch.done or not watch.metrics:
        if run is not None:
            store.save_run(owner, run)
        return
    tokens = int(watch.metrics.get("total_tokens") or (watch.metrics.get("input_tokens") or 0) + (watch.metrics.get("output_tokens") or 0))
    took, model = time.monotonic() - began, str(watch.metrics.get("model") or "")
    if run is not None and proc is not None:
        run.update(model_tokens=tokens, answer=watch.text, handed_over=run["state"] == "failed", seconds=round(took, 3))
        store.save_run(owner, run)
        if run["state"] == "failed":
            _WORK.submit(_quiet, _correct, owner, proc, run, list(recorder.calls), before, watch.text)
        return
    if review is not None:
        _WORK.submit(_quiet, _review, owner, review, request, list(recorder.calls), watch.text, session)
        return
    calls = _read_before(a["messages"], request, recorder.calls)
    if leans_on_context(request) or (owed := borrowed(request, calls, _talk(a["messages"]))):
        logger.debug("[procedures] '%s' is not a case: it leans on the conversation (%s)", request[:80], owed if not leans_on_context(request) else "")
        return
    if not any(c["tool"] == "procedures_run" for c in recorder.calls):
        case = case_from(request, calls, watch.text, tokens=tokens, seconds=took, model=model, trigger=trigger, session_id=session)
        if case:
            _WORK.submit(_quiet, detect.note, owner, case, compile_now=bool(_setting("agent_procedures_learn", True)))


def _quiet(work: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return work(*args, **kwargs)
    except Exception:  # noqa: BLE001 - learning never costs a turn
        logger.warning("[procedures] %s failed", getattr(work, "__name__", "learning"), exc_info=True)
        return None


def learn_assignment(owner: str, assignment_id: str) -> None:
    if _setting("agent_procedures_learn", True):
        _WORK.submit(_quiet, detect.note_assignment, owner, assignment_id)


def _offer(offers: List[match.Match]) -> str:
    lines = ["Saved procedures that may already do this without further work. If one is what the user asks for, call procedures_run with its id and inputs "
             "and answer with its result; otherwise ignore them."]
    for o in offers:
        p = o.proc
        asked = ", ".join(f"{x['name']} ({x['type']}, e.g. {json.dumps(x['example'], ensure_ascii=False)})" for x in p["params"]) or "no inputs"
        lines.append(f"- {p['id']}: {p['name']}. Inputs: {asked}." + (f" Read from the request: {json.dumps(o.inputs, ensure_ascii=False)}." if o.inputs else ""))
    return "\n".join(lines)


def _with_steps(chunk: str, events: List[Dict[str, Any]], proc: Optional[Mapping[str, Any]], run: Optional[Mapping[str, Any]]) -> str:
    """The model's metrics also carry the steps the program had already done, so the chat keeps them."""
    if not chunk.startswith("data: ") or '"metrics"' not in chunk[:60] or proc is None or run is None:
        return chunk
    try:
        data = json.loads(chunk[6:])
    except ValueError:
        return chunk
    if data.get("type") != "metrics" or not isinstance(data.get("data"), dict):
        return chunk
    inner = data["data"]
    inner["tool_events"] = [*events, *(inner.get("tool_events") or [])]
    inner["tool_calls"] = len(inner["tool_events"])
    inner["procedure"] = {"id": proc["id"], "name": proc["name"], "version": proc["version"], "run_id": run["run_id"], "state": run["state"]}
    return _event(data)


def _correct(owner: str, proc: Mapping[str, Any], run: Mapping[str, Any], calls: List[Dict[str, Any]], before: int, answer: str) -> Optional[Dict[str, Any]]:
    """The next version, from what the model did after the step that failed."""
    current = store.get(owner, proc["id"])
    if current["version"] != proc["version"]:
        return None                                  # somebody (perhaps the model itself) already changed it
    stage = run["failed"]["stage"]
    calls = [dict(c) for c in calls]
    page = _page_read(calls[:before])
    if page:                                        # the page was read; what failed is finding the data in it
        calls[before - 1].update(state="ok", tool=PAGE_TOOLS[0], args={"url": page["url"]}, payload=page_rules.Page(page["body"], page["url"]).text)
    elif before and stage in ("checks", "answer") and calls[before - 1].get("state") == "error":
        calls[before - 1]["state"] = "ok"
    case = case_from(run["request"] or proc["name"], calls, answer, trigger="correction", session_id=run.get("session_id") or "")
    if case is not None:
        case.update(id="case_" + run["run_id"][4:], inputs=dict(run["inputs"]))
    return _next_version(owner, current, case, f"«{run['failed']['step']}»: {run['failed']['why'][:200]}", run["failed"]["step"])


def _talk(messages: List[Mapping[str, Any]]) -> str:
    """What was said before this request, and what the app it came from has open."""
    from services.hoard_copilot import _CONTEXT_HEADER
    last = max((i for i, m in enumerate(messages) if _asked(m)), default=0)
    texts = [request_text(m.get("content")) for i, m in enumerate(messages)
             if (i < last and (_asked(m) or m.get("role") == "assistant")) or (m.get("role") == "system" and str(m.get("content") or "").startswith(_CONTEXT_HEADER))]
    return " ".join(texts)[-200_000:]


def _asked(m: Mapping[str, Any]) -> bool:
    meta = m.get("metadata")
    return m.get("role") == "user" and not m.get("_harness_note") and not m.get("_agent_injected") and not (isinstance(meta, Mapping) and meta.get("trusted") is False)


def _read_before(messages: List[Mapping[str, Any]], request: str, calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The calls of the turn, with the pages of the request that were read for the model before it was asked."""
    done, first = {str((c.get("args") or {}).get("url") or "") for c in calls}, []
    for m in messages:
        source = str((m.get("metadata") or {}).get("source") or "") if isinstance(m.get("metadata"), Mapping) else ""
        url = source[len("web page: "):] if source.startswith("web page: ") else ""
        if url and url in request and url not in done:
            done.add(url)
            first.append({"tool": PAGE_TOOLS[0], "args": {"url": url}, "state": "ok", "payload": str(m.get("content") or ""), "ms": 1000})
    return [*first, *calls]


def _around_request(messages: List[Dict[str, Any]], data: Dict[str, Any], note: Dict[str, Any]) -> List[Dict[str, Any]]:
    last = max((i for i, m in enumerate(messages) if _asked(m)), default=len(messages))
    return [*messages[:last], data, *messages[last:], note]


def in_hand(messages: List[Mapping[str, Any]]) -> bool:
    """Whether a procedure has already brought what this turn is about, so nobody has to be told to go and look for it."""
    return any(isinstance(m.get("metadata"), Mapping) and m["metadata"].get("source") == repair.GATHERED for m in messages)


def _page_read(calls: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The page of the last call, when it was read with rules that did not find everything."""
    return calls[-1]["pages"][-1] if calls and calls[-1].get("tool") == "page_fields" and calls[-1].get("state") == "error" and calls[-1].get("pages") else None


def _last_reply(messages: List[Mapping[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant":
            content = m.get("content")
            return content if isinstance(content, str) else " ".join(str(p.get("text") or "") for p in content or [] if isinstance(p, Mapping))
    return ""


def _disputed(owner: str, session: str, said: str) -> None:
    """The person called the last answer wrong: a procedure's is put in doubt, a model's stops being a case."""
    run = store.last_run(owner, session)
    if run is None or run["state"] != "done" or run["model_tokens"] or not run["answer"] or run["answer"].strip()[:80] not in said:
        return store.drop_last_case(owner, session)
    times = int(store.get(owner, run["procedure"])["meta"].get("disputes") or 0) + 1
    store.set_meta(owner, run["procedure"], disputes=times, notice={"at": time.time(), "kind": "disputed", "where": str(run.get("request") or "")[:200], "why": ""})
    if times >= GIVE_UP_AFTER:
        store.set_status(owner, run["procedure"], "draft")
    return None


def _review(owner: str, found: match.Match, request: str, calls: List[Dict[str, Any]], answer: str, session: str) -> Optional[Dict[str, Any]]:
    """After an answer that was called wrong: what the model does with the next request either agrees with the program or corrects it."""
    current = store.get(owner, found.proc["id"])
    case = case_from(request, calls, answer, trigger="review", session_id=session)
    if case is None or current["version"] != found.proc["version"]:
        return None
    case["inputs"] = dict(found.inputs)
    return _next_version(owner, current, case, request[:200])


def _next_version(owner: str, proc: Mapping[str, Any], case: Optional[Dict[str, Any]], where: str, step: str = "") -> Optional[Dict[str, Any]]:
    failures = int(proc["meta"].get("corrections") or 0) + 1
    try:
        if case is None:
            raise ProcedureError("the model finished without a call to learn from")
        earlier = store.cases(owner, procedure_id=proc["id"])
        doc, report, note = repair.correct(proc, case, earlier)
    except ProcedureError as exc:
        if exc.code == "procedures.passing":
            logger.info("[procedures] '%s' solves it as it is and needs no change", proc["name"])
            store.set_meta(owner, proc["id"], notice=None)
            return None
        store.set_meta(owner, proc["id"], corrections=failures, notice={"at": time.time(), "kind": "stuck", "where": where, "step": step, "why": str(exc)[:300], "said": [said(exc)]})
        if failures >= GIVE_UP_AFTER:
            store.set_status(owner, proc["id"], "draft")
        logger.info("[procedures] '%s' was not corrected: %s", proc["name"], exc)
        return None
    made = store.add_version(owner, proc["id"], doc, note=note[:500], made_by="faustus", tested=report)
    store.keep_case(owner, proc["id"], case)
    store.set_meta(owner, proc["id"], corrections=failures, notice={"at": time.time(), "kind": "corrected", "where": where, "step": step, "version": made["version"], "why": note[:300], "said": report["changes"]})
    logger.info("[procedures] '%s' is now version %s: %s", proc["name"], made["version"], note)
    return made
