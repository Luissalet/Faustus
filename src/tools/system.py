"""System-domain tool implementations.

Extracted from tool_implementations.py as part of slice 1 (#4082/#4071).
Holds the skills/tasks tools plus the generic API bridges (api_call, app_api).
The admin manage_* tools (endpoints, mcp, webhooks, tokens, settings) live in
``src.agent_tools.admin_tools`` after the upstream registry migration (#3629);
``src.tool_implementations`` re-exports both sets for backward compatibility.
"""
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from src.tools._common import _parse_tool_args

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Skills management tool
# ---------------------------------------------------------------------------

def _skill_file_receipt(sm, name, owner, text, level, reference=""):
    """Version and hash of the skill file just read (levels 1 and 2), for the audit
    trail. Never raises: a receipt is never worth a skill read."""
    try:
        from src.skills_runtime.disclosure import file_receipt
        entry = next((s for s in sm.load(owner=owner) if s.get("name") == name), {"name": name})
        return file_receipt(entry, text, level, reference, getattr(sm, "skills_root", None))
    except Exception:  # noqa: BLE001
        return {"skill": name, "level": level, "stage": "read"}


async def do_manage_skills(content: str, owner: Optional[str] = None) -> Dict:
    """Handle manage_skills tool calls.

    SKILL.md-backed CRUD with progressive disclosure (Hermes-style). Actions:

      list / index               — Level 0: name + description summary.
      view {name}                — Level 1: full SKILL.md.
      view_ref {name, path}      — Level 2: a sub-file under the skill dir.
      add  {name, description, when_to_use, procedure[], pitfalls[],
            verification[], tags[], category, status}
                                 — Create a new skill (draft by default).
      patch {name, old_string, new_string}
                                 — Token-efficient surgical edit on the
                                   raw SKILL.md text. Fails on ambiguous
                                   `old_string` (multiple matches).
      edit  {name, content}      — Replace the entire SKILL.md.
      publish {name}             — Flip status: draft -> published.
      delete {name}              — Remove the skill directory.
      search {query}             — Relevance match on published skills.
    """
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    action = (args.get("action") or "").strip().lower()
    if not action:
        return {"error": "action is required (list|view|view_ref|add|edit|patch|publish|delete|search)", "exit_code": 1}
    from services.memory.skills import SkillsManager
    from services.memory.skill_format import Skill, slugify
    from src.constants import DATA_DIR
    sm = SkillsManager(DATA_DIR)

    # Accept legacy `skill_id` as an alias for `name`.
    name = (args.get("name") or args.get("skill_id") or "").strip()

    def _reader_owner() -> Optional[str]:
        """Without an owner (single-user desktop app) `list`/`search` show
        every skill; `view` must open what they listed, so read it as the
        owner the listing found. With an owner nothing changes."""
        if owner is not None or not name:
            return owner
        match = next((s for s in sm.load(owner=None) if s.get("name") == name), None)
        return (match or {}).get("owner") or None

    if action in ("list", "index"):
        all_skills = sm.load(owner=owner)
        if not all_skills:
            return {"results": "No skills yet. Create one with action='add'."}
        published = [s for s in all_skills if s.get("status") == "published"]
        drafts = [s for s in all_skills if s.get("status") == "draft"]
        lines = []
        if published:
            lines.append("## Published")
            for s in sorted(published, key=lambda x: x["name"]):
                lines.append(f"- **{s['name']}** ({s.get('category','general')}): {s.get('description','')}")
        if drafts:
            lines.append("\n## Drafts")
            for s in sorted(drafts, key=lambda x: x["name"]):
                lines.append(f"- **{s['name']}** [draft]: {s.get('description','')}")
        return {"results": "\n".join(lines) if lines else "No skills yet."}

    if action == "view":
        if not name:
            return {"error": "name is required for view", "exit_code": 1}
        md = sm.read_skill_md(name, owner=_reader_owner())
        if md is None:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        return {"results": md, "skill_receipt": _skill_file_receipt(sm, name, owner, md, 1)}

    if action == "view_ref":
        if not name:
            return {"error": "name is required for view_ref", "exit_code": 1}
        ref = (args.get("path") or "").strip()
        if not ref:
            return {"error": "path is required for view_ref", "exit_code": 1}
        text = sm.read_skill_reference(name, ref, owner=_reader_owner())
        if text is None:
            return {"error": f"Reference {ref!r} not found under {name!r}", "exit_code": 1}
        try:
            from src.skills_runtime.disclosure import log_level2_use
            log_level2_use(name, ref)
        except Exception:
            pass  # logging must never block a level-2 read
        return {"results": text, "skill_receipt": _skill_file_receipt(sm, name, owner, text, 2, ref)}

    if action == "add":
        if not name:
            return {
                "error": "name is required for add. Provide the exact slug the user should see, then report the returned name.",
                "exit_code": 1,
            }
        proc = args.get("procedure")
        if proc is None:
            proc = args.get("steps") or []
        if not proc and not args.get("body_extra") and not args.get("solution"):
            return {"error": "procedure (or solution body) is required", "exit_code": 1}
        # Same auto-publish gate as the extractor path — when the user
        # has auto_approve_skills on and the caller didn't pin an explicit
        # status, publish immediately. Audit later demotes/removes on fail.
        _status_arg = args.get("status")
        if not _status_arg:
            try:
                from routes.prefs_routes import _load_for_user as _load_prefs
                _prefs = _load_prefs(owner) or {}
                _status_arg = "published" if _prefs.get("auto_approve_skills", True) else "draft"
            except Exception:
                _status_arg = "draft"
        entry = sm.add_skill(
            name=args.get("name"),
            description=(args.get("description") or args.get("title") or "").strip(),
            category=args.get("category") or "general",
            tags=args.get("tags") or [],
            platforms=args.get("platforms") or [],
            requires_toolsets=args.get("requires_toolsets") or [],
            fallback_for_toolsets=args.get("fallback_for_toolsets") or [],
            when_to_use=(args.get("when_to_use") if args.get("when_to_use") is not None
                         else args.get("problem", "")),
            procedure=proc,
            pitfalls=args.get("pitfalls") or [],
            verification=args.get("verification") or [],
            status=_status_arg,
            version=args.get("version") or "1.0.0",
            confidence=args.get("confidence", 0.8),
            source=args.get("source", "learned"),
            teacher_model=args.get("teacher_model"),
            owner=owner,
            title=args.get("title", ""),
            problem=args.get("problem", ""),
            solution=args.get("solution", ""),
            steps=args.get("steps") or [],
        )
        if entry.get("_deduped"):
            return {"results": (
                f"A near-identical skill already exists: `{entry['name']}` — not creating "
                f"a duplicate. View or edit it with action='view', name='{entry['name']}'."
            )}
        try:
            from src.event_bus import fire_event
            fire_event("skill_added", owner)
        except Exception:
            logger.debug("skill_added event dispatch failed", exc_info=True)
        verify_hint = ""
        if entry.get("status") == "draft":
            verify_hint = (
                "\n\nThis skill is a DRAFT. Run through the procedure once to verify, "
                f"then publish with action='publish', name='{entry['name']}'."
            )
        return {"results": f"Created skill `{entry['name']}` — {entry.get('description','')}{verify_hint}"}

    if action == "edit":
        if not name:
            return {"error": "name is required for edit", "exit_code": 1}
        new_content = args.get("content")
        if not isinstance(new_content, str) or not new_content.strip():
            return {"error": "content (full SKILL.md) is required for edit", "exit_code": 1}
        try:
            sk_new = Skill.from_markdown(new_content)
        except Exception as e:
            return {"error": f"Could not parse content as SKILL.md: {e}", "exit_code": 1}
        sk_new.name = slugify(sk_new.name or name)
        existing = sm.load(owner=owner)
        match = next((s for s in existing if s.get("name") == name), None)
        if not match:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        if not sk_new.owner:
            sk_new.owner = match.get("owner") or owner
        ok = sm.update_skill(name, _skill_dump(sk_new), owner=owner)
        return {"results": f"Edited skill `{sk_new.name}`."} if ok else {"error": "Update failed", "exit_code": 1}

    if action == "patch":
        if not name:
            return {"error": "name is required for patch", "exit_code": 1}
        old = args.get("old_string")
        new_str = args.get("new_string", "")
        if not isinstance(old, str) or not old:
            return {"error": "old_string is required and must be non-empty", "exit_code": 1}
        md = sm.read_skill_md(name, owner=owner)
        if md is None:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        count = md.count(old)
        if count == 0:
            return {"error": "old_string not found in SKILL.md", "exit_code": 1}
        if count > 1:
            return {"error": f"old_string is ambiguous (appears {count} times). Make it more specific.", "exit_code": 1}
        new_md = md.replace(old, new_str, 1)
        try:
            sk_new = Skill.from_markdown(new_md)
        except Exception as e:
            return {"error": f"Patched content is not valid SKILL.md: {e}", "exit_code": 1}
        sk_new.name = slugify(sk_new.name or name)
        ok = sm.update_skill(name, _skill_dump(sk_new), owner=owner)
        return {"results": f"Patched skill `{sk_new.name}`."} if ok else {"error": "Patch update failed", "exit_code": 1}

    if action == "publish":
        if not name:
            return {"error": "name is required for publish", "exit_code": 1}
        all_skills = sm.load(owner=owner)
        match = next((s for s in all_skills if s.get("name") == name), None)
        if not match:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        updates = {"status": "published"}
        if args.get("confidence") is not None:
            updates["confidence"] = max(0.0, min(1.0, float(args["confidence"])))
        sm.update_skill(name, updates, owner=owner)
        return {"results": f"✅ Published `{name}`. It now appears in the skills index for future turns."}

    if action == "delete":
        if not name:
            return {"error": "name is required for delete", "exit_code": 1}
        ok = sm.delete_skill(name, owner=owner)
        return {"results": f"Deleted skill `{name}`."} if ok else {"error": f"Skill {name!r} not found", "exit_code": 1}

    if action == "search":
        query = (args.get("query") or "").strip()
        if not query:
            return {"error": "query is required for search", "exit_code": 1}
        results = sm.get_relevant_skills(query, sm.load(owner=owner), max_items=5)
        if not results:
            return {"results": "No matching skills found."}
        lines = []
        for sk in results:
            proc = sk.get("procedure") or sk.get("steps") or []
            steps_str = " → ".join(proc[:5])
            lines.append(f"**{sk['name']}**: {sk.get('description','')}\n  When: {sk.get('when_to_use','')}\n  Steps: {steps_str}")
        return {"results": "\n\n".join(lines)}

    return {
        "error": (
            f"Unknown action: {action!r}. "
            "Use one of: list, view, view_ref, add, edit, patch, publish, delete, search."
        ),
        "exit_code": 1,
    }


def _skill_dump(sk) -> Dict:
    """Translate a parsed Skill back into the kwargs `update_skill` expects."""
    return {
        "name": sk.name,
        "description": sk.description,
        "version": sk.version,
        "category": sk.category,
        "tags": sk.tags,
        "platforms": sk.platforms,
        "requires_toolsets": sk.requires_toolsets,
        "fallback_for_toolsets": sk.fallback_for_toolsets,
        "status": sk.status,
        "confidence": sk.confidence,
        "source": sk.source,
        "teacher_model": sk.teacher_model,
        "owner": sk.owner,
        "when_to_use": sk.when_to_use,
        "procedure": sk.procedure,
        "pitfalls": sk.pitfalls,
        "verification": sk.verification,
        "body_extra": sk.body_extra,
    }


# ---------------------------------------------------------------------------
# Task management tool
# ---------------------------------------------------------------------------

# PENDIENTES §99 (17-09): a task created for "mañana a las 8:00" landed with
# next_run on TODAY — the model picks the right schedule shape but sometimes
# gets the day arithmetic wrong (or a "daily"/"once" schedule created before
# the target clock time has passed today naturally resolves to today, which
# is correct for "in a bit" but wrong for an explicit "tomorrow"). Checked
# longest-pattern-first so "pasado mañana" is never shadowed by the plain
# "mañana" match inside it.
_RELATIVE_DAY_PATTERNS = [
    (re.compile(r"\bpasado\s*ma[nñ]ana\b", re.IGNORECASE), 2),
    (re.compile(r"\bday\s+after\s+tomorrow\b", re.IGNORECASE), 2),
    (re.compile(r"\bma[nñ]ana\b", re.IGNORECASE), 1),
    (re.compile(r"\btomorrow\b", re.IGNORECASE), 1),
    (re.compile(r"\bhoy\b", re.IGNORECASE), 0),
    (re.compile(r"\btoday\b", re.IGNORECASE), 0),
]


def _relative_day_offset_from_text(*texts: Optional[str]) -> Optional[int]:
    """Detect hoy/mañana/pasado mañana (or today/tomorrow/day after tomorrow)
    in free text and return the day offset from "today" it names, or None
    when no relative-day word is present."""
    combined = " ".join(str(t) for t in texts if t)
    if not combined or combined.lstrip().startswith("{"):
        # A JSON blob (e.g. a built-in watcher's serialized `params`, which
        # can legitimately carry "when": "tomorrow" as CONTENT — which day's
        # weather to fetch — never as a scheduling instruction) is not prose.
        return None
    for pattern, offset in _RELATIVE_DAY_PATTERNS:
        if pattern.search(combined):
            return offset
    return None


def _local_today(tz_name: Optional[str]):
    """The current time in ``tz_name`` (a valid IANA zone) if given, else the
    request's user-local zone, else UTC — never the bare server clock in an
    unrelated zone."""
    from datetime import datetime, timezone as _tz
    tz = None
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = None
    if tz is None:
        try:
            from src.user_time import user_timezone
            tz = user_timezone()
        except Exception:
            tz = _tz.utc
    return datetime.now(tz)


def _resolve_relative_day_next_run(next_run, *, task_type: str, schedule: str,
                                    tz_name: Optional[str], texts):
    """Push ``next_run`` forward when the request explicitly named a relative
    day (mañana/tomorrow/…) that the computed run date falls short of.

    ``next_run`` is always naive UTC (``compute_next_run``'s contract). Only
    ever moves the date LATER — an already-correct-or-later next_run is
    untouched — so a request with no relative-day wording, or one that
    already resolved to the right day, is a no-op. Built-in watcher actions
    (weather_report's own `when` PARAMETER, not a scheduling instruction) are
    excluded by the caller via ``task_type``; cron is excluded by ``schedule``
    since its expression is exact and not up for reinterpretation.
    """
    if next_run is None or task_type == "action" or schedule == "cron":
        return next_run
    day_offset = _relative_day_offset_from_text(*texts)
    if day_offset is None:
        return next_run
    from datetime import timedelta as _timedelta, timezone as _tz
    local_now = _local_today(tz_name)
    expected_local_date = (local_now + _timedelta(days=day_offset)).date()
    next_run_local_date = next_run.replace(tzinfo=_tz.utc).astimezone(local_now.tzinfo).date()
    if next_run_local_date < expected_local_date:
        shift_days = (expected_local_date - next_run_local_date).days
        next_run = next_run + _timedelta(days=shift_days)
    return next_run


async def do_manage_tasks(content: str, owner: Optional[str] = None) -> Dict:
    """Handle manage_tasks tool calls: CRUD on scheduled tasks."""
    import uuid as _uuid
    from core.database import SessionLocal, ScheduledTask, TaskRun
    from src.task_scheduler import compute_next_run, _resolve_task_timezone

    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    if not args.get("action") and any(args.get(k) is not None for k in ("task", "description", "schedule", "time", "day_of_week")):
        args["action"] = "create"
    if args.get("task") and not args.get("name"):
        args["name"] = args["task"]
    if args.get("task") and not args.get("prompt"):
        args["prompt"] = args["task"]
    action = args.get("action", "list")
    if action in ("event", "events", "retry_delivery"):
        from src.external_events import decode_input, ingest, list_events, retry_delivery, deliver_pending
        try:
            if action == "events":
                return {"events": list_events(owner, args.get("task_id")), "exit_code": 0}
            if action == "retry_delivery":
                retry_delivery(args.get("job_id"), owner)
                await deliver_pending()
                return {"ok": True, "exit_code": 0}
            source, event_type, key, payload = decode_input(args)
            value = ingest(owner=owner, source=source, event_type=event_type, event_key=key,
                           payload=payload, task_id=args.get("task_id"), delivery=args.get("delivery"))
            return {**value, "exit_code": 0}
        except (ValueError, TypeError) as exc:
            return {"error": str(exc), "exit_code": 1}
    # Watcher actions take their parameters as an object (`params`, or the
    # bare keys) and store them as JSON in `prompt`; a model that has to
    # nest JSON inside a tool-call string gets the quoting wrong.
    _WATCH_KEYS = ("place", "when", "topic", "hours", "url", "mode", "text", "unread_only", "language", "items", "chat")
    if args.get("action_name") in ("weather_report", "news_brief", "watch_page", "mail_digest", "whatsapp_digest"):
        params = dict(args.get("params") or {}) if isinstance(args.get("params"), dict) else {}
        for k in _WATCH_KEYS:
            if args.get(k) is not None and k not in params:
                params[k] = args[k]
        raw_prompt = str(args.get("prompt") or "").strip()
        if params:
            if raw_prompt.startswith("{"):
                try:
                    params = {**json.loads(raw_prompt), **params}
                except ValueError:
                    pass
            elif raw_prompt and "place" not in params and args.get("action_name") == "weather_report":
                params["place"] = raw_prompt
            elif raw_prompt and "topic" not in params and args.get("action_name") == "news_brief":
                params["topic"] = raw_prompt
            args["prompt"] = json.dumps(params, ensure_ascii=False)
    if args.get("action_name") == "run_procedure" and action in ("create", "edit"):
        from src.procedures import ProcedureError
        from src.procedures.ops import for_schedule
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        params = {k: params.get(k, args.get(k)) for k in ("procedure", "inputs") if params.get(k, args.get(k)) is not None}
        if action == "create" or params or args.get("prompt"):
            try:
                args["prompt"] = for_schedule(owner or "", params or args.get("prompt") or "")
            except ProcedureError as exc:
                return {"error": str(exc), "exit_code": 1}
        args["task_type"] = "action"
        if action == "create" and not args.get("name"):
            from src import procedures
            args["name"] = procedures.get(owner or "", json.loads(args["prompt"])["procedure"])["name"]
    if args.get("description") and not args.get("prompt"):
        args["prompt"] = args["description"]
    if args.get("time") and not args.get("scheduled_time"):
        args["scheduled_time"] = args["time"]
    if args.get("day_of_week") is not None and args.get("scheduled_day") is None:
        day = str(args.get("day_of_week")).strip().lower()
        days = {
            "monday": 0, "mon": 0,
            "tuesday": 1, "tue": 1, "tues": 1,
            "wednesday": 2, "wed": 2,
            "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
            "friday": 4, "fri": 4,
            "saturday": 5, "sat": 5,
            "sunday": 6, "sun": 6,
            "lunes": 0, "martes": 1, "miércoles": 2, "miercoles": 2,
            "jueves": 3, "viernes": 4, "sábado": 5, "sabado": 5, "domingo": 6,
        }
        if day in days:
            args["scheduled_day"] = days[day]
    if args.get("timezone"):
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(args["timezone"])
        except (TypeError, ValueError, KeyError):
            return {"error": "Use a valid IANA timezone, such as Europe/Madrid", "exit_code": 1}
    if args.get("scheduled_date") is not None:
        try:
            from datetime import datetime, timezone
            from zoneinfo import ZoneInfo
            parsed_date = datetime.fromisoformat(args["scheduled_date"].replace("Z", "+00:00"))
            if parsed_date.tzinfo is None:
                parsed_date = parsed_date.replace(tzinfo=ZoneInfo(args.get("timezone") or "UTC"))
            args["scheduled_date"] = parsed_date.astimezone(timezone.utc).replace(tzinfo=None)
        except (AttributeError, TypeError, ValueError, KeyError):
            return {"error": "Use an ISO date and time for scheduled_date", "exit_code": 1}
    # #263: the optional run window and period key. Validated up front so a
    # bad value never half-applies; `null` clears one on an edit.
    from src.task_scheduler import get_task_schedule_guard, set_task_schedule_guard
    from src.task_windows import closed_status_for, normalize_period_key, normalize_window_minutes
    guard_changes: Dict[str, Any] = {}
    try:
        if "window_minutes" in args:
            guard_changes["window_minutes"] = normalize_window_minutes(args.get("window_minutes"))
        if "period_key" in args:
            guard_changes["period_key"] = normalize_period_key(args.get("period_key"))
    except ValueError as exc:
        return {"error": str(exc), "exit_code": 1}
    if any(guard_changes.values()) and action in ("create", "edit") and args.get("trigger_type", "schedule") != "schedule":
        return {"error": "window_minutes and period_key apply to schedule-triggered tasks only", "exit_code": 1}
    db = SessionLocal()
    try:
        if action == "list":
            from core.database import ExternalEventJob
            q = db.query(ScheduledTask)
            q = q.filter(ScheduledTask.id.notin_(db.query(ExternalEventJob.task_id)))
            if owner:
                q = q.filter(ScheduledTask.owner == owner)
            tasks = q.order_by(ScheduledTask.created_at.desc()).all()
            if not tasks:
                return {"response": "No scheduled tasks found.", "exit_code": 0}

            lines = [f"Found {len(tasks)} tasks:"]
            for idx, t in enumerate(tasks, 1):
                bits = [t.status or "unknown"]
                if t.schedule:
                    bits.append(str(t.schedule))
                if t.scheduled_time:
                    bits.append(str(t.scheduled_time))
                if t.next_run:
                    bits.append(f"next {t.next_run.isoformat()}Z")
                try:
                    g = get_task_schedule_guard(t.id)
                    if g["window_minutes"]:
                        bits.append(f"window {g['window_minutes']} min")
                    if g["period_key"]:
                        bits.append(f"once per {g['period_key']}")
                except Exception:
                    pass
                last = (db.query(TaskRun).filter(TaskRun.task_id == t.id)
                        .order_by(TaskRun.started_at.desc()).first())
                if last is not None:
                    closed, why = closed_status_for(last.status, last.result, last.error)
                    if closed:
                        bits.append(f"last run {closed}" + (f" ({why})" if why and closed != "ok" else ""))
                detail = ", ".join(bits)
                lines.append(f"{idx}. {t.name} ({t.id}) — {detail}")
            return {"response": "\n".join(lines), "exit_code": 0}

        elif action == "history":
            task_id = args.get("task_id")
            if not task_id:
                return {"error": "task_id is required for history", "exit_code": 1}
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task:
                return {"error": f"Task {task_id} not found", "exit_code": 1}
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}
            try:
                limit = max(1, min(int(args.get("limit") or 10), 50))
            except (TypeError, ValueError):
                limit = 10
            from src.external_events import related_runs
            runs = (related_runs(db, task_id)
                    .order_by(TaskRun.started_at.desc()).limit(limit).all())
            rows = []
            lines = [f"Last {len(runs)} runs of '{task.name}':"] if runs else [f"'{task.name}' has no runs yet."]
            for r in runs:
                closed, why = closed_status_for(r.status, r.result, r.error)
                when = (r.started_at.isoformat() + "Z") if r.started_at else ""
                rows.append({"run_id": r.id, "started_at": when, "status": r.status,
                             "closed_status": closed, "reason": why})
                lines.append(f"- {when} {closed or r.status}" + (f": {why}" if why else ""))
            return {"response": "\n".join(lines), "runs": rows, "exit_code": 0}

        elif action == "create":
            task_type = args.get("task_type", "llm")
            trigger_type = args.get("trigger_type", "schedule")

            if task_type in ("llm", "research") and not args.get("prompt"):
                return {"error": "Prompt is required for llm/research tasks", "exit_code": 1}
            if task_type == "action" and not args.get("action_name"):
                return {"error": "action_name is required for action tasks", "exit_code": 1}

            # Compute next_run for schedule triggers
            next_run = None
            if trigger_type == "schedule":
                schedule = args.get("schedule", "daily")
                next_run = compute_next_run(
                    schedule, args.get("scheduled_time", "09:00"),
                    args.get("scheduled_day"),
                    tz_name=args.get("timezone"),
                    scheduled_date=args.get("scheduled_date"),
                    cron_expression=args.get("cron_expression"),
                )
                if next_run is None:
                    return {"error": "The schedule is invalid or has no future occurrence. Supply a valid time and weekday/date.", "exit_code": 1}
                next_run = _resolve_relative_day_next_run(
                    next_run, task_type=task_type, schedule=schedule,
                    tz_name=args.get("timezone"),
                    texts=(args.get("prompt"), args.get("name")),
                )
                if schedule == "once":
                    # Keep the stored scheduled_date consistent with next_run
                    # for "once" tasks, which persist scheduled_date verbatim.
                    args["scheduled_date"] = next_run

            task_id = str(_uuid.uuid4())
            # Guard each fallback with `or`: args.get("prompt", default) returns
            # None when the key is present but null, and None[:50] raises.
            name = args.get("name") or (args.get("prompt") or args.get("action_name") or "Task")[:50]

            task = ScheduledTask(
                id=task_id,
                owner=owner,
                name=name,
                prompt=args.get("prompt"),
                task_type=task_type,
                action=args.get("action_name"),
                schedule=args.get("schedule", "daily") if trigger_type == "schedule" else None,
                timezone=args.get("timezone") or None,
                scheduled_time=args.get("scheduled_time", "09:00") if trigger_type == "schedule" else None,
                scheduled_day=args.get("scheduled_day"),
                scheduled_date=args.get("scheduled_date"),
                cron_expression=args.get("cron_expression"),
                trigger_type=trigger_type,
                trigger_event=args.get("trigger_event"),
                trigger_count=args.get("trigger_count"),
                trigger_counter=0,
                next_run=next_run,
                status="active",
                output_target=args.get("output_target", "session"),
            )
            db.add(task)
            db.commit()
            if guard_changes.get("window_minutes") or guard_changes.get("period_key"):
                set_task_schedule_guard(task_id, **guard_changes)
            pinned = False
            if args.get("pin_to_home"):
                try:
                    from src import home_cards
                    home_cards.pin(owner, task_id)
                    pinned = True
                except Exception as _exc:  # noqa: BLE001
                    logger.warning("pin_to_home failed: %s", _exc)
                # A card without content is a card the user has to poke:
                # run the task once right away (forced — the user is here).
                try:
                    from src.event_bus import get_task_scheduler
                    _sched = get_task_scheduler()
                    if _sched:
                        await _sched.run_task_now(task_id, force=True)
                except Exception as _exc:  # noqa: BLE001
                    logger.warning("first run of pinned task failed to start: %s", _exc)
            return {"response": f"Created task '{name}' (id: {task_id})." + (" Pinned to Home and running now; the card fills in a moment." if pinned else "") + " See /automations. Faustus must be running.",
                    "task_id": task_id, "next_run": next_run.isoformat()+"Z" if next_run else None, "timezone": task.timezone or "UTC",
                    "pinned_to_home": pinned, "exit_code": 0}

        elif action == "edit":
            task_id = args.get("task_id")
            if not task_id:
                return {"error": "task_id is required for edit", "exit_code": 1}
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task:
                return {"error": f"Task {task_id} not found", "exit_code": 1}
            # Strict ownership: the old `task.owner and task.owner != owner`
            # skipped the check on an owner-less task (created in no-login mode
            # or before the legacy-owner sweep), letting any authenticated user
            # reach it. `list` already scopes to an exact owner match.
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}

            changed = []
            for field in ("name", "prompt", "output_target"):
                if args.get(field) is not None:
                    setattr(task, field, args[field])
                    changed.append(field)
            if args.get("pin_to_home") is not None:
                from src import home_cards
                (home_cards.pin if args["pin_to_home"] else home_cards.unpin)(owner, task.id)
                changed.append("pin_to_home")
            if args.get("task_type") is not None:
                task.task_type = args["task_type"]
                changed.append("task_type")
            if args.get("action_name") is not None:
                task.action = args["action_name"]
                changed.append("action")
            if args.get("trigger_type") is not None:
                task.trigger_type = args["trigger_type"]
                changed.append("trigger_type")
            if args.get("trigger_event") is not None:
                task.trigger_event = args["trigger_event"]
                changed.append("trigger_event")
            if args.get("trigger_count") is not None:
                task.trigger_count = args["trigger_count"]
                changed.append("trigger_count")

            schedule_changed = False
            for field in ("schedule", "scheduled_time", "scheduled_day", "timezone", "scheduled_date", "cron_expression"):
                if args.get(field) is not None:
                    setattr(task, field, args[field])
                    changed.append(field)
                    schedule_changed = True

            if schedule_changed and (task.trigger_type or "schedule") == "schedule":
                task.next_run = compute_next_run(
                    task.schedule, task.scheduled_time, task.scheduled_day,
                    tz_name=_resolve_task_timezone(db, task),
                    scheduled_date=task.scheduled_date,
                    cron_expression=task.cron_expression,
                )
                if task.next_run is None:
                    db.rollback()
                    return {"error": "The updated schedule has no valid future occurrence", "exit_code": 1}

            if guard_changes:
                set_task_schedule_guard(task.id, **guard_changes)
                changed.extend(guard_changes.keys())

            db.commit()
            return {"response": f"Updated task '{task.name}': {', '.join(changed)}", "exit_code": 0}

        elif action == "delete":
            task_id = args.get("task_id")
            if not task_id:
                return {"error": "task_id is required for delete", "exit_code": 1}
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task:
                return {"error": f"Task {task_id} not found", "exit_code": 1}
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}
            name = task.name
            db.delete(task)
            db.commit()
            return {"response": f"Deleted task '{name}'", "exit_code": 0}

        elif action in ("pause", "resume"):
            task_id = args.get("task_id")
            if not task_id:
                return {"error": f"task_id is required for {action}", "exit_code": 1}
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task:
                return {"error": f"Task {task_id} not found", "exit_code": 1}
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}

            if action == "pause":
                task.status = "paused"
            else:
                task.status = "active"
                if (task.trigger_type or "schedule") == "schedule":
                    task.next_run = compute_next_run(
                        task.schedule, task.scheduled_time, task.scheduled_day,
                        tz_name=_resolve_task_timezone(db, task),
                        scheduled_date=task.scheduled_date,
                        cron_expression=task.cron_expression,
                    )
                    if task.next_run is None:
                        db.rollback()
                        return {"error": "This task has no future occurrence; edit its schedule before resuming", "exit_code": 1}
            db.commit()
            return {"response": f"Task '{task.name}' {action}d", "exit_code": 0}

        elif action == "run":
            task_id = args.get("task_id")
            if not task_id:
                return {"error": "task_id is required for run", "exit_code": 1}
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task:
                return {"error": f"Task {task_id} not found", "exit_code": 1}
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}

            from src.event_bus import get_task_scheduler
            scheduler = get_task_scheduler()
            if scheduler:
                # A run the user asked for in chat is not background work to
                # be paused for foreground activity: force it.
                started = await scheduler.run_task_now(task_id, force=True)
                if started:
                    return {"response": f"Task '{task.name}' triggered", "exit_code": 0}
                else:
                    return {"error": "Task is already running", "exit_code": 1}
            return {"error": "Task scheduler not available", "exit_code": 1}

        else:
            return {"error": f"Unknown action: {action}", "exit_code": 1}

    except Exception as e:
        logger.error(f"manage_tasks error: {e}")
        return {"error": str(e), "exit_code": 1}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# API call tool
# ---------------------------------------------------------------------------

async def do_api_call(content: str) -> Dict:
    """Execute an API call to a registered integration."""
    from src.integrations import execute_api_call, load_integrations
    try:
        args = json.loads(content)
    except json.JSONDecodeError:
        # Try line-based format: integration\nmethod path\nbody
        lines = content.strip().split("\n")
        args = {"integration": lines[0].strip() if lines else ""}
        if len(lines) > 1:
            parts = lines[1].strip().split(" ", 1)
            args["method"] = parts[0] if parts else "GET"
            args["path"] = parts[1] if len(parts) > 1 else "/"
        if len(lines) > 2:
            try:
                args["body"] = json.loads("\n".join(lines[2:]))
            except json.JSONDecodeError:
                pass

    integration_name = args.get("integration", "")
    integrations = load_integrations()
    intg = next((i for i in integrations if i["id"] == integration_name
                 or i["name"].lower() == integration_name.lower()), None)
    if not intg:
        available = ", ".join(i["name"] for i in integrations if i.get("enabled", True))
        return {"error": f"No integration matching '{integration_name}'. Available: {available or 'none configured'}", "exit_code": 1}

    return await execute_api_call(
        intg["id"],
        args.get("method", "GET"),
        args.get("path", "/"),
        params=args.get("params"),
        body=args.get("body"),
        extra_headers=args.get("headers"),
    )


# Paths the generic `app_api` tool will refuse to call. Auth/token/user
# administration and host shell execution are too risky to route through an
# agent surface even when the agent is admin-context; accidental account or
# command mistakes have permanent blast radius.
_APP_API_BLOCKLIST_PREFIXES = (
    "/api/auth",           # login/logout/password
    "/api/users",          # user CRUD (bare /api/users list+create+delete must also block)
    "/api/tokens",         # api token mgmt (bare /api/tokens list+create must also block)
    "/api/admin",          # admin one-shots (wipe etc.)
    "/api/shell",          # host shell execution must stay behind named command tooling
    "/api/backup/restore", # destructive restore
    # ── /api/context/maintenance: irreversible, and never urgent ──────────
    # The context engine's background pass prunes the packet ledger, drops code
    # index rows, expires blackboard findings and VACUUMs the store. Every one
    # of those is irreversible and none of them is urgent, so the route is
    # `require_human` — the one gate the internal-tool token does not open. This
    # prefix is the second lock: `app_api` loops back with that token, and a
    # model that "tidied up" the audit trail of its own turns would have erased
    # exactly the evidence the ledger exists to keep. The rest of /api/context
    # (compiling a packet, reading the ledger, blocks, findings) stays reachable
    # — that is the read the model needs in order to explain what it knew.
    "/api/context/maintenance",
    # ── /api/workspace: the whole tree, on purpose ────────────────────────
    # WHY THE WHOLE PREFIX, not just the destructive verbs:
    #
    # 1. THE APPROVAL GATE. `app_api` loops back with the internal-tool token,
    #    which skips BOTH auth and the per-tool approval gate the user sees for
    #    write_file/bash. /api/workspace is the UI's file-mutation surface:
    #    POST /revert, /checkpoint/restore, /checkpoint/reset, /commit,
    #    /instructions/{remember,draft} and /review/{id}/decide delete files,
    #    roll the workspace back, throw away every checkpoint baseline, commit
    #    to the user's own repo and write AGENTS.md — the file that steers
    #    every future turn. Reaching them through app_api hands a hallucinating
    #    or prompt-injected model exactly the destructive power the gate exists
    #    to hold back. POST /open_editor and /reveal launch host GUI processes,
    #    which is host control, like /api/shell.
    #
    # 2. THE READ ROUTES ARE A CONFINEMENT BYPASS, so there is no useful line
    #    to draw below the prefix. GET /browse, /files, /file, /file_diff,
    #    /vet, /checkpoint/* all take the workspace/path as a *client*
    #    parameter and only vet it with vet_workspace() (any directory that is
    #    not a filesystem root or a sensitive dir). The agent's own read_file /
    #    list_files are confined to the ACTIVE project roots by
    #    _resolve_tool_path_in_roots; hitting these endpoints instead lets the
    #    model name any folder on the host and read/enumerate it — the same
    #    exfiltration primitive the workspace confinement exists to prevent.
    #    /browse does not even go through vet_workspace: it walks any path.
    #
    # Nothing the model legitimately needs lives here: the workspace endpoints
    # are the browser UI's (static/js/workspace.js, fileViewer.js,
    # fileMentions.js), and the agent has named, gated, confined tools for
    # reading and writing files. Documented tool surfaces (agent_loop.py) never
    # point at /api/workspace either.
    "/api/workspace",
)

# (method, prefix) pairs to refuse specifically. Used for endpoints
# where GET is fine but writes are destructive or host-control shaped.
# Saw the agent wipe cookbook_state.json (presets + tasks) by POSTing
# {"tasks": []} to /api/cookbook/state, which overwrote the whole file.
# Use dedicated tools or UI flows instead.
_APP_API_BLOCKLIST_METHOD_PATH = (
    # The human editor must not bypass the agent's write approval gate.
    ("PUT",    "/api/workspace/file"),
    ("GET",    "/api/email/accounts"),  # owner-filtered in tool context; use list_email_accounts MCP tool
    # Restoring a backup merges arbitrary settings, memories and presets in one call. The route itself refuses the settings only a
    # person may change when the model sends it; the generic bridge has no business doing a bulk restore at all.
    ("POST",   "/api/import"),
    ("POST",   "/api/cookbook/state"),   # whole-file overwrite — agent must use serve_preset/serve_model instead
    ("DELETE", "/api/cookbook/state"),
    # Host-control routes: package install, engine rebuild, and process
    # signalling should not be reachable through the generic API bridge.
    ("POST",   "/api/cookbook/packages/install"),
    ("POST",   "/api/cookbook/rebuild-engine"),
    ("POST",   "/api/cookbook/kill-pid"),
    # Use the named tools (download_model / serve_model) — they handle
    # host-name resolution, per-host env_prefix, AND register the task
    # in cookbook state so it shows in the UI + list_downloads. Hitting
    # the raw endpoint via app_api skips all of that → orphan task.
    ("POST",   "/api/model/download"),
    ("POST",   "/api/model/serve"),
    # Use trigger_research — it returns a UI hint so the Deep Research
    # sidebar surfaces the session. Raw start works but the agent
    # fumbles the payload + the session doesn't reliably show up.
    ("POST",   "/api/research/start"),
    # Use web_search — the HTTP search route is UI-shaped and generic
    # app_api calls can return empty/poorly formatted results compared with the
    # named tool's source-aware output.
    ("GET",    "/api/search"),
    ("POST",   "/api/search"),
    # Use the named tools — they handle owner attribution, natural-
    # language due_date parsing, timezone, dedup, and tag/category
    # normalization. Hitting the raw endpoint via app_api saves a
    # note/event with the wrong fields, no reminder, or the wrong tz.
    ("POST",   "/api/notes"),
    ("PUT",    "/api/notes"),
    ("DELETE", "/api/notes"),
    ("POST",   "/api/calendar/events"),
    ("PUT",    "/api/calendar/events"),
    ("DELETE", "/api/calendar/events"),
    # Settings → Local models (routes/local_models_routes.py) is admin-only,
    # but `require_admin` accepts the internal-tool token this loopback
    # sends, with no admin cookie and no approval card. Its writes delete a
    # model from the Ollama server (DELETE /{name}), cancel a pull (DELETE
    # /pulls/{id}), start a multi-GB download (POST /pull), load/unload a
    # model in VRAM (POST /load, /unload) and rewrite the per-model load
    # options every request inherits (PUT /{name}/options). GET (the list,
    # /discover, /pulls, /{name}/options) stays open.
    # Killing an orphaned model runner frees VRAM on the operator's machine —
    # a process kill, admin-only, never from the model.
    ("POST",   "/api/system/gpu/orphans"),
    # Dispatching workers is the OUTSIDE coordinator's door; inside a chat the
    # model has delegate_agents, which goes through the chat's own gate.
    ("POST",   "/api/dispatch"),
    # `ollama launch` INSTALLS a third-party coding agent on the operator's
    # machine and configures it — a host-control action, the same kind as the
    # package install and the engine rebuild above. The model must not reach it
    # through the internal token. GET /api/agent-runners (what is installed,
    # what each one costs in licence terms, what the launch command would be)
    # stays open: that is the read the model needs to TELL the user.
    ("POST",   "/api/agent-runners"),
    # The per-run gate an external agent's tool calls are judged by
    # (src/agent_gate.py, routes/agent_gate_routes.py). A model reaching its
    # own guard through this loopback would be asking what it will be allowed
    # to do — and, with a run token, answering for itself. The route already
    # refuses the internal-tool header and is out of the OpenAPI surface; this
    # is the third lock, because the cost of it is one line.
    ("POST",   "/api/agent-gate"),
    ("DELETE", "/api/local-models"),
    ("POST",   "/api/local-models/pull"),
    ("POST",   "/api/local-models/load"),
    ("POST",   "/api/local-models/unload"),
    ("PUT",    "/api/local-models"),
    # Storage: the same hole as Local models above, and worse in kind. These
    # writes allocate gigabytes of ballast, free it again, and MOVE the
    # operator's files into quarantine — on a machine whose disk pressure is
    # the very thing the feature exists to manage. A model that read a web page
    # asking it to "free up space" must not be able to reach them through the
    # internal token. GET /api/storage/status (free space, urgency, the scored
    # candidates and why each was vetoed) stays open: it is the read the model
    # needs in order to TELL the user what it found.
    ("POST",   "/api/storage/ballast"),
    ("POST",   "/api/storage/release"),
    ("POST",   "/api/storage/quarantine"),
    ("POST",   "/api/storage/undo"),
    # Workspace instruction trust (src/workspace_trust.py). Approving a folder
    # puts its AGENTS.md into the SYSTEM prompt of every future turn — it is the
    # single most authority-granting POST in the app, and the model asking for it
    # is by construction the one that would benefit from an unvetted file. A
    # model that just read an AGENTS.md must not be able to approve it.
    #
    # Redundant today: `/api/workspace-trust` already starts with the
    # `/api/workspace` PREFIX above, so the whole surface is out of reach and
    # the read is out of reach with it (the model is told the state in prose
    # instead — see the dedicated message in do_app_api). Listed anyway, because
    # the prefix rule blocking it is an accident of spelling and this one is a
    # decision: if `/api/workspace` is ever narrowed to an exact segment match,
    # the write must stay blocked.
    ("POST",   "/api/workspace-trust"),
    # Capability probes (src/openai_probes.py) make the SERVER send requests to a
    # model server, with the endpoint's credentials or an address taken from the
    # body. Reading what was probed (GET) stays open; running a probe is the
    # admin's, from Settings or the MCP tool.
    ("POST",   "/api/model-probes"),
    # Context engine deletes. A block, a capsule and an experience are the three
    # things the compiler will hand the NEXT turn: the standing rule, the
    # checkpoint a worker resumes from, and the record of what was already
    # tried. None of them can be restored, and a model that deleted the
    # experience recording its own failed approach would be free to repeat it
    # with nothing to say otherwise. The named routes are admin and reachable
    # from the UI; the generic bridge is not the door for them.
    ("DELETE", "/api/context"),
    # Importing project notes for real (`dry_run: false`) turns every Markdown
    # file under .faustus/ into standing context that is pasted into prompts
    # from then on. The route is already `require_human`, which this token does
    # not open; listed anyway, because the reason is a decision and not an
    # accident of which gate happens to be on the handler today.
    ("POST",   "/api/context/blocks/import-project-memory"),
)


async def do_app_api(content: str, owner: Optional[str] = None) -> Dict:
    """Generic loopback to allowed internal Faustus API endpoints. Lets the
    agent reach the full UI-button surface (cookbook, email, notes,
    calendar, skills, sessions, gallery, research, etc.) without us
    landing a named tool wrapper for every one.

    Args (JSON):
      action: "call" (default) | "endpoints"
      path:   "/api/cookbook/gpus"     # required for call
      method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE" (default GET)
      body:   <object>                 # JSON body for POST/PUT/PATCH
      query:  <object>                 # querystring params

    The `endpoints` action returns the OpenAPI surface (method + path +
    summary) so the agent can discover what's reachable. A blocklist
    refuses sensitive auth/user/admin/shell paths and method-specific
    host-control routes to keep blast radius bounded.
    """
    # `_internal_headers` and `_INTERNAL_BASE` still live in
    # tool_implementations.py (shared by many domain tools). Function-local
    # import avoids a top-level circular dependency until a later task
    # relocates them.
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE

    import httpx
    try:
        args = _parse_tool_args(content) if content.strip() else {}
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    action = (args.get("action") or "call").lower()
    base = _INTERNAL_BASE

    if action == "endpoints":
        # Fetch FastAPI's OpenAPI schema so the agent can discover any
        # endpoint without us pre-listing them. Filter by an optional
        # `filter` keyword (substring match on path or summary).
        kw = (args.get("filter") or "").lower()
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(f"{base}/openapi.json",
                                        headers=_internal_headers())
                data = resp.json()
        except Exception as e:
            return {"error": f"OpenAPI fetch failed: {e}", "exit_code": 1}
        rows: List[Dict[str, Any]] = []
        for path, methods in (data.get("paths") or {}).items():
            if not isinstance(methods, dict):
                continue
            if any(path.startswith(p) for p in _APP_API_BLOCKLIST_PREFIXES):
                continue
            for method, op in methods.items():
                if method.lower() not in ("get", "post", "put", "patch", "delete"):
                    continue
                if any(method.upper() == m and path.startswith(p) for m, p in _APP_API_BLOCKLIST_METHOD_PATH):
                    continue
                summary = (op or {}).get("summary") or (op or {}).get("description") or ""
                if isinstance(summary, str):
                    summary = summary.strip().split("\n")[0][:140]
                if kw and kw not in path.lower() and kw not in (summary or "").lower():
                    continue
                rows.append({"method": method.upper(), "path": path, "summary": summary})
        rows.sort(key=lambda r: (r["path"], r["method"]))
        if not rows:
            return {"output": f"No endpoints match filter {kw!r}." if kw else "No endpoints found.", "exit_code": 0}
        lines = [f"{len(rows)} endpoint(s)" + (f" matching {kw!r}" if kw else "") + ":"]
        for r in rows[:200]:
            line = f"  {r['method']:6s} {r['path']}"
            if r["summary"]:
                line += f"  — {r['summary']}"
            lines.append(line)
        if len(rows) > 200:
            lines.append(f"  ...({len(rows) - 200} more — filter to narrow)")
        return {"output": "\n".join(lines), "endpoints": rows, "exit_code": 0}

    # action == "call"
    path = args.get("path") or ""
    if not path:
        return {"error": "path is required (e.g. '/api/cookbook/gpus')", "exit_code": 1}
    if not path.startswith("/"):
        path = "/" + path
    if any(path.startswith(p) for p in _APP_API_BLOCKLIST_PREFIXES):
        if path.startswith("/api/workspace-trust"):
            # Caught by the /api/workspace prefix above, but it is a different
            # surface and deserves its own reason: approving a folder's
            # AGENTS.md puts it in the system prompt of every future turn, and
            # the model asking is by construction the one that would benefit
            # from an unvetted file.
            return {"error": f"Path blocked for safety: {path}. Approving (or revoking) a folder's "
                             "instruction files is the user's consent to give, not yours — an "
                             "AGENTS.md that travels with a cloned repo reaches the system prompt "
                             "of every turn. Tell the user their folder's instruction files are "
                             "waiting for approval and let them do it in Faustus.",
                    "exit_code": 1}
        if path.startswith("/api/workspace"):
            return {"error": f"Path blocked for safety: {path}. /api/workspace is the browser UI's own surface: "
                             "its POSTs (revert, checkpoint restore/reset, commit, instructions, open_editor, reveal) "
                             "skip the tool-approval gate, and its GETs take an arbitrary client-supplied folder, "
                             "which bypasses workspace confinement. Use the named file tools (read_file, list_files, "
                             "write_file, edit_file) — they are confined to the project roots and go through the gate.",
                    "exit_code": 1}
        return {"error": f"Path blocked for safety: {path}. Sensitive endpoints are off-limits via app_api.", "exit_code": 1}

    method = (args.get("method") or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return {"error": f"Unsupported method: {method}", "exit_code": 1}
    if any(method == m and path.startswith(p) for m, p in _APP_API_BLOCKLIST_METHOD_PATH):
        if "/api/email/accounts" in path:
            return {"error": "Don't use /api/email/accounts via app_api — it is owner-filtered in tool context and may return empty. Use the `list_email_accounts` email tool, then pass `account` to list_emails/read_email.", "exit_code": 1}
        if "/api/cookbook/packages/install" in path:
            return {"error": "Don't POST /api/cookbook/packages/install via app_api — package installation is host code execution. Use the dedicated Cookbook dependency UI/flow instead.", "exit_code": 1}
        if "/api/cookbook/rebuild-engine" in path:
            return {"error": "Don't POST /api/cookbook/rebuild-engine via app_api — engine rebuild mutates local or remote host state. Use the dedicated Cookbook UI/flow instead.", "exit_code": 1}
        if "/api/cookbook/kill-pid" in path:
            return {"error": "Don't POST /api/cookbook/kill-pid via app_api — process signalling is host control. Use the dedicated Cookbook stop/diagnostic flow instead.", "exit_code": 1}
        if "/api/model/download" in path:
            return {"error": "Don't POST /api/model/download directly — use the `download_model` tool (it resolves the server name, sets the venv env_prefix, and registers the task so it shows in the UI).", "exit_code": 1}
        if "/api/model/serve" in path:
            return {"error": "Don't POST /api/model/serve directly — use the `serve_model` or `serve_preset` tool (handles host resolution, env_prefix, and cookbook tracking).", "exit_code": 1}
        if "/api/research/start" in path:
            return {"error": "Don't POST /api/research/start directly — use the `trigger_research` tool (it surfaces the session in the Deep Research sidebar).", "exit_code": 1}
        if "/api/search" in path:
            return {"error": "Don't hit /api/search via app_api — use the `web_search` tool for online lookups, or `web_fetch` for a specific URL.", "exit_code": 1}
        if "/api/notes" in path:
            return {"error": "Don't hit /api/notes via app_api — use the `manage_notes` tool. It accepts natural-language due_date ('11pm today', 'tomorrow at 9am'), fires reminders from the due_date itself (no separate calendar event), and uses the caller's timezone. The raw endpoint requires ISO-UTC + a separate calendar event, both of which the agent tends to get wrong.", "exit_code": 1}
        if "/api/calendar/events" in path:
            return {"error": "Don't hit /api/calendar/events via app_api — use the `manage_calendar` tool. It handles tz-aware natural-language datetimes and reminder_minutes correctly. If the user wants a note + reminder, prefer `manage_notes` with due_date — it bundles both.", "exit_code": 1}
        if path.startswith("/api/dispatch"):
            return {"error": f"{method} {path} is blocked — /api/dispatch is the door for an outside coordinator. "
                             "Inside a chat use the `delegate_agents` tool to run workers.", "exit_code": 1}
        if path.startswith("/api/agent-runners"):
            return {"error": f"{method} {path} is blocked for safety — `ollama launch` INSTALLS a third-party "
                             "coding agent on this machine and configures it. That is the admin's Agent runners "
                             "page. GET /api/agent-runners is open: read it and tell the user which agents are "
                             "installed and what the launch command would be.", "exit_code": 1}
        if path.startswith("/api/agent-gate"):
            return {"error": f"{method} {path} is blocked for safety — that is the per-run gate an "
                             "external agent's tool calls are judged by. Reaching it from here would "
                             "be asking your own guard what you will be allowed to do, and answering "
                             "for yourself. It is only ever called by the hook of a run Faustus "
                             "started, with that run's own token.", "exit_code": 1}
        if path.startswith("/api/system/gpu/orphans"):
            return {"error": f"{method} {path} is blocked for safety — releasing an orphaned model runner kills a "
                             "process on this machine; that is the admin's usage panel / Settings → Local models "
                             "surface. Tell the user a runner is orphaned instead.", "exit_code": 1}
        if path.startswith("/api/storage/"):
            return {"error": f"{method} {path} is blocked for safety — allocating or releasing ballast and moving "
                             "the operator's files into quarantine are the admin's Storage surface, and a page the "
                             "model just read must not be able to reach them. GET /api/storage/status is allowed: "
                             "read it and TELL the user what is filling the disk and what could be freed.",
                    "exit_code": 1}
        if path.startswith("/api/workspace-trust"):
            return {"error": f"{method} {path} is blocked for safety — approving a folder's "
                             "AGENTS.md / CLAUDE.md puts it in the system prompt of every future "
                             "turn, and that consent is the user's to give, not yours. "
                             "GET /api/workspace-trust?workspace=… is allowed: read it and TELL "
                             "the user which files are waiting for their approval.",
                    "exit_code": 1}
        if path.startswith("/api/model-probes"):
            return {"error": f"{method} {path} is blocked for safety — a capability probe makes the server send "
                             "requests to a model server with the endpoint's credentials or an address from the "
                             "body. Ask the user to run it from Settings. GET /api/model-probes/openai is allowed: "
                             "read what was already probed and TELL the user.",
                    "exit_code": 1}
        if path.startswith("/api/local-models"):
            return {"error": f"{method} {path} is blocked for safety — deleting, pulling, loading/unloading local models "
                             "and their load options are the admin's Settings → Local models surface; app_api reaches "
                             "it without the admin session or an approval card. Ask the user to do it there. "
                             "GET /api/local-models (the list, /pulls, /{name}/options) is still allowed.",
                    "exit_code": 1}
        return {"error": f"{method} {path} is blocked — it overwrites the whole cookbook state file. Use list_serve_presets / serve_preset / serve_model instead.", "exit_code": 1}

    body = args.get("body")
    query = args.get("query") or None
    # Pass owner so the backend impersonates the user — without this,
    # POSTs (notes, calendar, todos, ...) get owner="internal-tool"
    # and the user that asked for them can't see the result.
    headers = {**_internal_headers(owner=owner), "Content-Type": "application/json"}

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.request(
                method, f"{base}{path}",
                json=body if body is not None and method in ("POST", "PUT", "PATCH") else None,
                params=query,
                headers=headers,
            )
        # Try to parse JSON; fall back to raw text.
        try:
            payload = resp.json()
            preview = json.dumps(payload, indent=2, default=str)
            if len(preview) > 4000:
                preview = preview[:4000] + "\n... (truncated)"
        except Exception:
            payload = None
            preview = (resp.text or "")[:4000]
        if resp.status_code >= 400:
            return {
                "error": f"{method} {path} -> HTTP {resp.status_code}",
                "status_code": resp.status_code,
                "body": preview,
                "exit_code": 1,
                "untrusted_content": True,
            }
        return {
            "output": f"{method} {path} -> {resp.status_code}\n{preview}",
            "status_code": resp.status_code,
            "json": payload,
            "exit_code": 0,
        }
    except Exception as e:
        return {"error": f"{method} {path} failed: {e}", "exit_code": 1}
