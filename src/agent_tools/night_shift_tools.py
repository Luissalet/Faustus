"""agent_tools/night_shift_tools.py -- `night_shift`: queue up unattended
work under a budget, and read back a morning report (src/night_shift.py);
and the five tools of the night turn, which chooses by itself what to finish
(src/night): `night_shift_queue`, `night_shift_pick`, `night_shift_plan`,
`night_shift_deliveries`, `night_shift_decide`.

One tool, four actions (`action` in the JSON payload):

  start   {"tasks": [...], "workspace", "budget"?: {"max_minutes","max_tasks",
          "max_tokens"?}, "model"?, "verify"?} -> the queued shift
  status  {"id"} -> the shift's current state and per-task results so far
  stop    {"id"} -> ask a running shift to stop after its current task
  report  {"id"?} -> the Markdown report for that shift, or the latest one
          for this owner when `id` is omitted
  budget  {} -> the period budget (src/period_budget.py): spend and GPU
          seconds against their day/week targets, what is paused and until
          when, the unattended-failure breaker and provider cooldowns

`start` launches real work in the background (a sequence of `dispatch`
jobs), the same class of action as `delegate_agents` -- see
`src.tool_capabilities.ToolEffect.EXECUTE_CODE`.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict

logger = logging.getLogger(__name__)


def _args(content: Any) -> Dict[str, Any]:
    raw = (content or "").strip() if isinstance(content, str) else content
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _owner(ctx: Any) -> str:
    return str((ctx or {}).get("owner") or "")


class NightShiftTool:
    async def execute(self, content: str, ctx: dict) -> dict:
        from src import night_shift
        args = _args(content)
        action = str(args.get("action") or "start").strip().lower()
        owner = _owner(ctx) or None

        if action == "start":
            spec = dict(args)
            spec.pop("action", None)
            if not spec.get("workspace"):
                from src.tool_execution import get_active_workspace
                spec["workspace"] = get_active_workspace() or ""
            try:
                shift = night_shift.start(owner, spec)
            except ValueError as exc:
                return {"error": str(exc), "exit_code": 1}
            return {
                "output": f"Night shift `{shift['id']}` queued: {len(shift['tasks'])} task(s), "
                          f"budget {shift['budget']['max_minutes']} min / {shift['budget']['max_tasks']} tasks.",
                "shift": shift,
            }

        if action == "status":
            shift_id = str(args.get("id") or "").strip()
            if not shift_id:
                shifts = night_shift.list_for(owner, limit=10)
                return {"output": f"{len(shifts)} shift(s) on record.", "shifts": shifts}
            shift = night_shift.get(owner, shift_id)
            if shift is None:
                return {"error": f"night_shift: no shift found with id {shift_id!r}", "exit_code": 1}
            done = len(shift.get("results") or [])
            return {
                "output": f"Shift `{shift_id}`: {shift.get('state')} ({done}/{len(shift.get('tasks') or [])} tasks run).",
                "shift": shift,
            }

        if action == "stop":
            shift_id = str(args.get("id") or "").strip()
            if not shift_id:
                return {"error": "night_shift: 'id' is required to stop a shift", "exit_code": 1}
            ok = night_shift.stop(owner, shift_id)
            return {
                "output": f"Shift `{shift_id}` will stop after its current task."
                          if ok else f"Shift `{shift_id}` is not running.",
                "stopped": ok,
            }

        if action == "report":
            shift_id = str(args.get("id") or "").strip()
            if not shift_id:
                latest = night_shift.latest_for(owner)
                if latest is None:
                    return {"output": "No night shift has run yet."}
                shift_id = latest["id"]
            return {"output": night_shift.report(owner, shift_id)}

        if action == "budget":
            from src import period_budget
            state = period_budget.state()
            return {"output": period_budget.render_text(state), "budget": state}

        return {"error": f"night_shift: unknown action {action!r} "
                          "(use start, status, stop, report or budget)", "exit_code": 1}


def _hour(ts: Any) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M") if ts else ""


def _into(mark: dict) -> str:
    """What a marked thing is turned into, in words; empty when it is not a conversion."""
    into = mark.get("convert") or {}
    return str((into.get("label") or {}).get("en") or into.get("to") or "")


def _refused(exc: Any) -> dict:
    return {"error": str(exc), "exit_code": 1}


async def night_shift_queue(content: str, ctx: dict) -> dict:
    """Mark something for tonight, list what is marked or take it off."""
    from src.night import shift, store
    args, owner = _args(content), _owner(ctx)
    action = str(args.get("action") or "add").strip().lower()
    if action == "list":
        rows = shift.overview(owner)["queue"]
        return {"output": "\n".join(f"- {m['title']}{' -> ' + _into(m) if _into(m) else ''} ({m['id']})" for m in rows) or "Nothing is marked for tonight.", "queue": rows}
    if action == "remove":
        gone = store.set_mark(owner, str(args.get("id") or ""), "removed")
        return {"output": f"«{gone['title']}» is off tonight's queue."} if gone else _refused("That is not in the queue")
    if action != "add":
        return _refused("action is add, list or remove")
    if not any(args.get(k) for k in shift._REFS) and (ctx or {}).get("session_id"):     # "do it tonight" is about this conversation
        args["session_id"] = ctx["session_id"]
    try:
        mark = shift.queue(owner, {**args, "source": "chat"})
    except ValueError as exc:
        return _refused(exc)
    seen = shift.overview(owner)
    when = "It starts now." if mark["when"] == "now" else f"It is made between {seen['settings']['start']} and {seen['settings']['end']} and shown in the morning to keep or discard."
    if not seen["settings"]["enabled"] and mark["when"] != "now":
        when = "The night turn is switched off in Settings, so it waits until it is on."
    return {"output": f"«{mark['title']}» is marked{' to be turned into: ' + _into(mark) if _into(mark) else ''}. {when}", "mark": mark}


async def night_shift_pick(content: str, ctx: dict) -> dict:
    """What the night would choose now, and what it leaves out and why. Reads only."""
    from src.night import choose, shift
    owner = _owner(ctx)
    plan = await choose.plan(owner, limit=shift.config()["max_pieces"], spare=0)
    chosen = [c.public() for c in plan["chosen"]]
    lines = [f"{i}. {c['title']} ({c['score']}): {c['why'].get('es')}" for i, c in enumerate(chosen, 1)]
    out = [f"- {r['title']}: {r['reason']}" for r in plan["left_out"][:10]]
    return {"output": ("Tonight it would do:\n" + "\n".join(lines) if lines else "There is nothing worth a night right now.")
                      + ("\n\nLeft out:\n" + "\n".join(out) if out else ""), "chosen": chosen, "left_out": plan["left_out"]}


async def night_shift_plan(content: str, ctx: dict) -> dict:
    """Read or change the night turn: its hours, whether it is on, skip or start one."""
    from src.night import shift
    args, owner = _args(content), _owner(ctx)
    try:
        settings = args.get("settings")
        if isinstance(settings, dict) and settings:
            shift.configure(settings)
        if args.get("action"):
            shift.tonight(owner, str(args["action"]), minutes=int(args.get("minutes") or 0), max_pieces=int(args.get("max_pieces") or 0))
    except (ValueError, TypeError) as exc:
        return _refused(exc)
    seen = shift.overview(owner)
    conf, night = seen["settings"], seen["night"] or {}
    lines = [f"The night turn is {'on' if conf['enabled'] else 'off'}, from {conf['start']} to {conf['end']}, up to {conf['max_pieces']} pieces."]
    if seen["running"]:
        lines.append(f"It is working now{': ' + seen['making']['title'] if seen['making'] else ''}." + (" It waits while you use Faustus." if night.get("waiting_for") else ""))
    elif night:
        lines.append(f"The night of {night['day']}: {night['state']}" + (f" ({night['reason']})" if night.get("reason") else "") + ".")
    lines.append(f"Next: {_hour(seen['next']['start'])}" + (" (skipped)" if seen["next"]["skipped"] else "") + f". Marked for it: {len(seen['queue'])}.")
    return {"output": "\n".join(lines), "plan": seen}


async def night_shift_deliveries(content: str, ctx: dict) -> dict:
    """The pieces waiting for a decision, or one of them whole."""
    from src.night import shift, store, targets
    args, owner = _args(content), _owner(ctx)
    if args.get("id"):
        piece = store.piece(owner, str(args["id"]))
        if piece is None:
            return _refused("There is no piece with that id")
        seen = targets.view(piece, full=True)
        return {"output": f"{seen['title']} ({seen['state']})\n{seen['summary']}\n\n{seen['text'] or seen['preview']['text']}", "piece": {k: v for k, v in seen.items() if k != "text"}}
    rows = shift.deliveries(owner, day=str(args.get("night") or ""))
    lines = [f"- {p['title']} [{p['state']}] ({p['id']}): {p['changes_text']['es'] or p['summary']}" for p in rows["pieces"]]
    lines += [f"- {q['title']} needs an answer: {q['question']}" for q in rows["questions"]]
    if rows["suggestion"]:
        lines.append(f"Suggestion ({rows['suggestion']['id']}): {rows['suggestion']['text']['es']}")
    return {"output": "\n".join(lines) or "There are no pieces from the night.", "deliveries": rows}


async def night_shift_decide(content: str, ctx: dict) -> dict:
    """Carry out what the person decided about a piece, or about the day's suggestion."""
    import asyncio
    from src.night import offers, targets
    args, owner = _args(content), _owner(ctx)
    ident, decision = str(args.get("id") or ""), str(args.get("decision") or "").strip().lower()
    if ident.startswith("o_"):
        done = offers.dismiss(owner, ident) if decision in ("dismiss", "discard") else \
            await asyncio.to_thread(offers.order, owner, ident, when="tonight" if args.get("when") == "tonight" else "now") if decision in ("order", "keep") else None
        return {"output": "Done.", "suggestion": offers.view(done.get("offer", done))} if done else _refused("There is no open suggestion with that id")
    try:
        done = await asyncio.to_thread(targets.decide, owner, ident, decision, reason=str(args.get("reason") or ""),
                                       changes=args.get("changes") if isinstance(args.get("changes"), list) else None)
    except targets.DecisionError as exc:
        return _refused(exc)
    result = done["result"] or {}
    where = result.get("url") or result.get("uri") or ""
    return {"output": f"«{done['piece']['title']}»: {done['piece']['state']}." + (f" {where}" if where else ""), "result": result}
