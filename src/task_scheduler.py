"""Background scheduler for ScheduledTask execution."""

import asyncio
import contextvars

#: True inside an execution a person started ("Run now"). Such a run is not
#: a scheduled occurrence: it neither consumes a period nor may it take away
#: the guard entry of a scheduled run that is executing at the same time
#: (#263 review). Tasks copy the context they are created in.
_MANUAL_RUN: contextvars.ContextVar = contextvars.ContextVar("scheduler_manual_run", default=False)
import json
import logging
import os
import re
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Tuple

from core.auth import RESERVED_USERNAMES
from src import stalled_requests
from src.owner_identity import REQUEST_SENTINEL_OWNERS
from src.task_action_policy import (
    is_admin_only_task_action,
    owner_has_admin_task_privileges,
)

logger = logging.getLogger(__name__)


#: Housekeeping whose success is not news (it still notifies on failure).
QUIET_WHEN_DONE_ACTIONS = frozenset({
    "tidy_sessions", "tidy_documents", "tidy_research", "consolidate_memory",
    "test_skills", "audit_skills", "learn_sender_signatures", "panel_action",
})

#: Actions that only read a route or a tool and write a few rows (a user panel's
#: scheduled sample, src/panel_actions.py). They use no model and take a moment,
#: so they also run while a chat turn is going instead of waiting for Faustus to
#: be idle: a GPU history with a hole every time the user chats is no history.
LIGHT_BACKGROUND_ACTIONS = frozenset({"panel_action"})


def _plain_line(text: str) -> str:
    """One notification line without Markdown marks (a phone shows them)."""
    import re as _re
    t = _re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")
    t = _re.sub(r"(^|\s)#{1,6}\s+", r"\1", t)
    t = t.replace("**", "").replace("__", "").replace("`", "")
    return _re.sub(r"\s+", " ", t).strip()


def notify_task_finished(
    *, task_name: str, owner: str, task_id: str, status: str,
    result: str = None, error: str = None, action: str = "",
) -> None:
    """Mobile lot M-A: push a `task_finished` event for a just-finalised
    TaskRun. `body` is the result's (or, failing that, the error's) first
    line, so a phone notification reads like "Weather report: 18°C, light
    rain" rather than a bare status word. A free function (not inlined at
    the one call site in `run`) so it can be unit-tested without driving the
    full scheduler/DB machinery. Best-effort: never raises.
    """
    if (action or "") in QUIET_WHEN_DONE_ACTIONS and status not in ("error", "failed"):
        return
    try:
        from src import notifications as _notifications
        text = (result or error or "").strip()
        first_line = _plain_line(text.splitlines()[0]) if text else status
        _notifications.emit(
            "task_finished",
            owner=owner,
            title=task_name,
            body=first_line,
            data={"task_id": task_id, "status": status},
        )
    except Exception:
        logger.debug("notifications.emit(task_finished) failed", exc_info=True)


def _utcnow() -> datetime:
    """Return naive UTC for task DB fields without using deprecated APIs."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── Durable dispatch claims ────────────────────────────────────────────────
# `_executing` is a set in one interpreter. It is a fine guard for two
# coroutines of this scheduler and no guard at all against a second worker, a
# second server window, or a restart that lands on a row whose next_run is
# still in the past -- all of which can select the same overdue task. The
# duplicate is not a duplicated log line: it is a second email, a second
# publication, a second twenty-minute render. So the claim lives in the
# database, and the set survives only as a fast local short-circuit on top.

#: How long a claim stands with nobody touching it. Long enough that a slow
#: LLM task is not stolen out from under itself, short enough that a killed
#: worker's tasks come back the same afternoon. The heartbeat is what actually
#: keeps a long run's lease alive, so this is really the ceiling on how stale a
#: claim held by a process that no longer exists can get.
LEASE_SECONDS = 900

#: How often a running task pushes its own lease forward.
LEASE_HEARTBEAT_SECONDS = 60


# ── AUTO-01/QA-43: explicit DST ambiguity and misfire policy ───────────────
#
# `compute_next_run` converts a local wall-clock time to a UTC instant via
# `zoneinfo`. Two moments a year, that mapping is not one-to-one, and doing
# the conversion without saying what happens THEN is exactly the gap QA-43's
# scenario names: a recurrence at 02:30 Europe/Madrid on the spring-forward
# day (2026-03-29) is a wall-clock time that never happens; on the
# fall-back day (2026-10-25) it happens twice, one hour apart, at two
# different UTC instants. Silently picking one is a choice already, just an
# undeclared one.
#
#   skip        — do not fire for this occurrence; advance to the next one.
#   run_once    — fire exactly once (the earlier UTC instant, `fold=0`, for
#                 an ambiguous time; the instant right after the jump for a
#                 nonexistent one). The default: it is what a plain "run at
#                 02:30 every day" reasonably means when 02:30 is unclear
#                 once a year, and it changes nothing for the other 364 days.
#   run_all     — fire for EVERY valid UTC instant the wall-clock names: one
#                 for a nonexistent time (there is only one to pick), two
#                 for an ambiguous one (`fold=0` then `fold=1`, an hour
#                 apart) — see `_dst_resolve`'s docstring for how the second
#                 occurrence of a `run_all` pair gets scheduled.
DST_AMBIGUITY_POLICIES = ("skip", "run_once", "run_all")
DEFAULT_DST_AMBIGUITY_POLICY = "run_once"

#: What a recurrence that was due while nothing was watching (the machine
#: was off, the scheduler was down) does once it comes back:
#:   fire_immediately  — the historical name for `fire_once` (kept as an
#:                        accepted alias so every task/test written before
#:                        A24 keeps meaning exactly what it always meant):
#:                        an overdue task is pushed to fire shortly after
#:                        startup, once, no matter how many occurrences it
#:                        missed.
#:   fire_once          — A24's name for the same policy (docs/spec/paridad/
#:                         SCHEDULER_POLITICA.md's contract vocabulary). The
#:                         two are interchangeable in every stored/returned
#:                         value; `get_task_policy` never normalizes one into
#:                         the other, so a task that declared "fire_immediately"
#:                         keeps reading back exactly that string.
#:   skip                — the missed occurrence(s) are abandoned; `next_run`
#:                         moves straight to the next FUTURE occurrence
#:                         instead, so a task that was due three times while
#:                         the team was offline for three hours runs zero
#:                         times for that gap, not three (and not once late,
#:                         either).
#:   catch_up_max:k      — up to `k` of the missed occurrences are actually
#:                         run, each carrying ITS OWN original scheduled
#:                         instant (and so its own `fire_key` — see
#:                         `occurrence_key`/`claim_fire_key`), oldest first;
#:                         anything beyond the k-th missed occurrence is
#:                         abandoned exactly like `skip`. `k` is a positive
#:                         integer; `_parse_misfire_policy` is the one place
#:                         that parses/validates the suffix.
#:
#: The stored/returned default is still the literal `"fire_immediately"` —
#: unchanged on purpose: `tests/test_auto_02_task_dst_misfire.py` and other
#: pre-A24 code compare `get_task_policy(...)["misfire_policy"]` against
#: this exact string, and `fire_once` is defined above to mean precisely
#: the same thing, so nothing observable changes for a task that never
#: declares a policy. A24 tasks that want the contract's own vocabulary can
#: declare `misfire_policy="fire_once"` explicitly and get it back
#: unchanged (see `_parse_misfire_policy`, which treats both identically).
MISFIRE_POLICIES = ("fire_immediately", "fire_once", "skip")
DEFAULT_MISFIRE_POLICY = "fire_immediately"

#: `catch_up_max:<k>` — a positive integer suffix. Compiled once at import
#: time rather than per validation call.
_CATCH_UP_MAX_RE = re.compile(r"^catch_up_max:([1-9]\d*)$")


def _parse_misfire_policy(policy: str | None) -> tuple[str, int | None]:
    """Normalize a stored/declared `misfire_policy` string to `(kind, k)`.

    `kind` is one of `"fire_once"` (covers both `fire_once` and the
    `fire_immediately` alias), `"skip"`, or `"catch_up_max"` (with `k` the
    parsed cap); an unrecognized or `None` value falls back to the default
    the same way an unrecognized `dst_ambiguity_policy` does in
    `compute_next_run`, rather than raising deep inside the startup sweep.
    """
    if policy in ("fire_immediately", "fire_once"):
        return "fire_once", None
    if policy == "skip":
        return "skip", None
    if policy:
        m = _CATCH_UP_MAX_RE.match(policy)
        if m:
            return "catch_up_max", int(m.group(1))
    return _parse_misfire_policy(DEFAULT_MISFIRE_POLICY)


def _valid_misfire_policy(policy: str) -> bool:
    return policy in MISFIRE_POLICIES or bool(_CATCH_UP_MAX_RE.match(policy or ""))


def _dst_resolve(local_naive: datetime, tz, policy: str):
    """One wall-clock reading in `tz`, resolved under `policy` (PEP 495).

    Returns `(status, resolved)`: `status` is `"normal"`, `"nonexistent"`
    (a spring-forward gap) or `"ambiguous"` (a fall-back repeat); `resolved`
    is the tz-aware instant to use, or `None` when `policy` says this
    occurrence should not fire at all (`"skip"`) — the caller advances to
    the next cycle and resolves again.

    `run_all`'s SECOND occurrence is not returned here: this function answers
    for one wall-clock reading, and the pair is exactly one Python
    `timedelta` apart in UTC (`off0 - off1`, i.e. the DST jump size) — the
    caller (`compute_next_run`'s `dst_ambiguity_policy="run_all"` path)
    schedules it by re-resolving `local_naive` with `fold=1` once the
    `fold=0` occurrence has been consumed; `_task_scheduler_run_all_pending`
    in the task-policy store is where a live `ScheduledTask` remembers that a
    second occurrence is still owed after the first one fires.
    """
    # Whether `off0 != off1` alone does NOT distinguish a gap from a repeat
    # (both have two different offsets to choose from) — only the round-trip
    # does: converting the fold=0 reading through UTC and back to `tz` gives
    # back the SAME wall clock for a normal or an ambiguous time (the
    # instant is real either way), and a DIFFERENT one for a gap (fold=0
    # extrapolates the pre-transition offset onto a moment that, examined by
    # its real UTC instant, actually falls after the transition).
    dt0 = local_naive.replace(tzinfo=tz, fold=0)
    dt1 = local_naive.replace(tzinfo=tz, fold=1)
    back0 = dt0.astimezone(timezone.utc).astimezone(tz)
    is_gap = (back0.year, back0.month, back0.day, back0.hour, back0.minute) != \
             (local_naive.year, local_naive.month, local_naive.day,
              local_naive.hour, local_naive.minute)
    if is_gap:
        if policy == "skip":
            return "nonexistent", None
        # No valid local reading exists. `dt0` is still a well-defined
        # absolute instant, and — because it extrapolates the offset from
        # BEFORE the jump — it lands exactly the gap's width past the jump
        # once displayed back in real local time (02:30 CET *is* 03:30
        # CEST): the earliest honest answer to "when did 02:30 arrive".
        return "nonexistent", dt0
    if dt0.utcoffset() == dt1.utcoffset():
        return "normal", dt0
    if policy == "skip":
        return "ambiguous", None
    # run_once and run_all both start at fold=0, the earlier of the two —
    # `_maybe_queue_run_all_followup` is what asks for fold=1 afterwards.
    return "ambiguous", dt0


def _advance_past_dst(candidate: datetime, tz, policy: str, step) -> datetime:
    """`candidate`, or the next `step(candidate)` that resolves under
    `policy`. Bounded at 4 tries — real DST transitions are one hour wide, so
    even a schedule finer than that resolves within a couple of cycles; a
    definition that somehow never resolves gets its raw (unresolved)
    candidate back rather than an infinite loop."""
    for _ in range(4):
        _status, resolved = _dst_resolve(candidate.replace(tzinfo=None), tz, policy)
        if resolved is not None:
            return resolved
        candidate = step(candidate)
    return candidate


# ── AUTO-02: per-task budget + permissions, declared at creation ───────────
#
# `ScheduledTask` (core/database.py) has no column for these — adding one is
# a migration outside this batch's file list. A dedicated SQLite table is the
# same pattern `routes/email_helpers.py` already uses for `scheduled_emails`:
# this module owns its schema and does not require a change to
# `core/database.py` to exist. `routes/task_routes.py` (ajeno) is where a
# person would eventually set these at creation time through the API — see
# the batch report's "Cambios necesarios en ficheros ajenos" for the exact
# two-line wiring; `set_task_policy`/`get_task_policy` below are the whole
# public surface such a route would call.
import sqlite3 as _sqlite3
from src.autonomy_budget import DEFAULT_PRESET as _DEFAULT_BUDGET_PRESET, PRESETS as _BUDGET_PRESETS
from src.constants import DATA_DIR as _TASK_POLICY_DATA_DIR

_TASK_POLICY_DB = os.path.join(_TASK_POLICY_DATA_DIR, "task_policies.db")


def _policy_connect():
    conn = _sqlite3.connect(_TASK_POLICY_DB, timeout=30)
    conn.row_factory = _sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_policies (
            task_id TEXT PRIMARY KEY,
            dst_ambiguity_policy TEXT,
            misfire_policy TEXT,
            budget_preset TEXT,
            permissions_json TEXT,
            run_all_pending_at TEXT,
            updated_at TEXT
        )
    """)
    conn.commit()
    # CONTRATO_CONECTORES F2.2: `connector_ids TEXT NULL`, added the same
    # idempotent way `core.database._migrate_add_session_behavior_mode`
    # adds a column to a table `CREATE TABLE IF NOT EXISTS` alone cannot
    # reach once the table already exists on disk from before this column
    # did. NULL (the default for every pre-existing row and every task that
    # never declares one) means "no task-level override" — unchanged
    # behavior, exactly like every other undeclared policy field here.
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(task_policies)")]
        if "connector_ids" not in cols:
            conn.execute("ALTER TABLE task_policies ADD COLUMN connector_ids TEXT")
            conn.commit()
    except Exception:
        logger.warning("task_policies.connector_ids migration failed", exc_info=True)
    # A24: queue of still-owed catch-up instants for a `catch_up_max:k` task
    # (see `_set_catchup_pending`/`_pop_catchup_pending`). Same idempotent
    # ALTER pattern as `connector_ids` just above.
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(task_policies)")]
        if "catchup_pending_json" not in cols:
            conn.execute("ALTER TABLE task_policies ADD COLUMN catchup_pending_json TEXT")
            conn.commit()
    except Exception:
        logger.warning("task_policies.catchup_pending_json migration failed", exc_info=True)
    # A24: the deduplication table. `fire_key` is the PRIMARY KEY, so the
    # database itself — not a Python `if` — is what rejects a second insert
    # for the same occurrence; see `claim_fire_key`.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scheduler_fire_log (
            fire_key TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            scheduled_at TEXT,
            claimed_at TEXT NOT NULL,
            worker_id TEXT NOT NULL
        )
    """)
    # #263: the optional run window / period key of a task, and the log of
    # periods that already ran. Their own tables, not columns of
    # `task_policies`: `get_task_policy` keeps returning exactly the keys it
    # always did, and a task that declares neither is not in them at all.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_schedule_guard (
            task_id TEXT PRIMARY KEY,
            window_minutes INTEGER,
            period_key TEXT,
            due_origin TEXT,
            origin_applies_to TEXT,
            updated_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_period_log (
            task_id TEXT NOT NULL,
            period_value TEXT NOT NULL,
            closed_status TEXT,
            run_id TEXT,
            claimed_at TEXT NOT NULL,
            PRIMARY KEY (task_id, period_value)
        )
    """)
    conn.commit()
    return conn


def set_task_policy(task_id: str, *, dst_ambiguity_policy: str | None = None,
                    misfire_policy: str | None = None, budget_preset: str | None = None,
                    permissions: list[str] | None = None,
                    connector_ids: list[str] | None = None,
                    _clear_connector_ids: bool = False) -> dict:
    """Declare (or update) one task's budget, permission set and connector
    allowlist.

    Every execution of this task is bound to what is declared HERE — the
    agent loop's tool offer is clamped to `permissions` (never widened) and
    checked against `budget_preset`'s `autonomy_budget.Budget` every pass
    (never exceeded); see `TaskScheduler._execute_llm_task`. `connector_ids`
    (CONTRATO_CONECTORES F2.2) is read by
    `src.connector_policy.resolve_allowed_servers_for_session` — `None`
    here (the default, same as every other field) means "keep whatever this
    task already had", not "clear it"; pass `_clear_connector_ids=True`
    (routes only — see `routes/task/task_routes.py`) to explicitly reset it
    to "no task-level override" without touching any other field, since a
    plain `None` cannot distinguish "the caller didn't mention connectors"
    from "the caller wants them cleared" — same ambiguity every other
    Optional field here has, resolved by every one of them meaning "leave
    it alone" when omitted.
    """
    if dst_ambiguity_policy is not None and dst_ambiguity_policy not in DST_AMBIGUITY_POLICIES:
        raise ValueError(f"dst_ambiguity_policy must be one of {DST_AMBIGUITY_POLICIES}")
    if misfire_policy is not None and not _valid_misfire_policy(misfire_policy):
        raise ValueError(
            f"misfire_policy must be one of {MISFIRE_POLICIES} or 'catch_up_max:<k>'")
    if budget_preset is not None and budget_preset not in _BUDGET_PRESETS:
        raise ValueError(f"budget_preset must be one of {_BUDGET_PRESETS}")
    current = get_task_policy(task_id)
    if _clear_connector_ids:
        _connector_ids = None
    elif connector_ids is not None:
        _connector_ids = [str(x) for x in connector_ids]
    else:
        _connector_ids = current["connector_ids"]
    merged = {
        "dst_ambiguity_policy": dst_ambiguity_policy if dst_ambiguity_policy is not None else current["dst_ambiguity_policy"],
        "misfire_policy": misfire_policy if misfire_policy is not None else current["misfire_policy"],
        "budget_preset": budget_preset if budget_preset is not None else current["budget_preset"],
        "permissions": list(permissions) if permissions is not None else current["permissions"],
        "connector_ids": _connector_ids,
    }
    conn = _policy_connect()
    try:
        conn.execute(
            "INSERT INTO task_policies (task_id, dst_ambiguity_policy, misfire_policy, "
            "budget_preset, permissions_json, connector_ids, updated_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(task_id) DO UPDATE SET dst_ambiguity_policy=excluded.dst_ambiguity_policy, "
            "misfire_policy=excluded.misfire_policy, budget_preset=excluded.budget_preset, "
            "permissions_json=excluded.permissions_json, connector_ids=excluded.connector_ids, "
            "updated_at=excluded.updated_at",
            (task_id, merged["dst_ambiguity_policy"], merged["misfire_policy"],
             merged["budget_preset"], json.dumps(merged["permissions"]),
             json.dumps(merged["connector_ids"]) if merged["connector_ids"] is not None else None,
             _utcnow().isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    return merged


def get_task_policy(task_id: str) -> dict:
    """A task's declared policy, defaulted so an undeclared task behaves
    exactly as it always did (`fire_immediately`, `run_once`, no permission
    restriction beyond what admin/global settings already impose, no
    connector restriction beyond the session/project it runs in, and the
    `supervised` budget preset — see `src/autonomy_budget.py`)."""
    conn = _policy_connect()
    try:
        row = conn.execute("SELECT * FROM task_policies WHERE task_id = ?", (task_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"dst_ambiguity_policy": DEFAULT_DST_AMBIGUITY_POLICY,
                "misfire_policy": DEFAULT_MISFIRE_POLICY,
                "budget_preset": _DEFAULT_BUDGET_PRESET, "permissions": None,
                "connector_ids": None}
    _raw_connector_ids = row["connector_ids"] if "connector_ids" in row.keys() else None
    return {
        "dst_ambiguity_policy": row["dst_ambiguity_policy"] or DEFAULT_DST_AMBIGUITY_POLICY,
        "misfire_policy": row["misfire_policy"] or DEFAULT_MISFIRE_POLICY,
        "budget_preset": row["budget_preset"] or _DEFAULT_BUDGET_PRESET,
        "permissions": json.loads(row["permissions_json"]) if row["permissions_json"] else None,
        "connector_ids": json.loads(_raw_connector_ids) if _raw_connector_ids else None,
    }


def _set_run_all_pending(task_id: str, when_iso: str | None) -> None:
    """Remember (or clear) that a `run_all` task still owes its second,
    `fold=1` occurrence of one ambiguous wall-clock. Read by
    `TaskScheduler._next_moment_after`."""
    conn = _policy_connect()
    try:
        conn.execute(
            "INSERT INTO task_policies (task_id, run_all_pending_at, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(task_id) DO UPDATE SET run_all_pending_at=excluded.run_all_pending_at, "
            "updated_at=excluded.updated_at",
            (task_id, when_iso, _utcnow().isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def _get_run_all_pending(task_id: str) -> str | None:
    conn = _policy_connect()
    try:
        row = conn.execute("SELECT run_all_pending_at FROM task_policies WHERE task_id = ?",
                           (task_id,)).fetchone()
    finally:
        conn.close()
    return row["run_all_pending_at"] if row and row["run_all_pending_at"] else None


def _set_catchup_pending(task_id: str, when_isos: list[str]) -> None:
    """Remember the still-owed catch-up instants for a `catch_up_max:k`
    task, oldest first. `[]`/`None` clears it. Read by
    `TaskScheduler._next_moment_after`, which drains one entry per call —
    the same one-pending-slot-at-a-time shape `_set_run_all_pending` uses
    for its own (unrelated) follow-up occurrence."""
    conn = _policy_connect()
    try:
        payload = json.dumps(list(when_isos)) if when_isos else None
        conn.execute(
            "INSERT INTO task_policies (task_id, catchup_pending_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(task_id) DO UPDATE SET catchup_pending_json=excluded.catchup_pending_json, "
            "updated_at=excluded.updated_at",
            (task_id, payload, _utcnow().isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def _pop_catchup_pending(task_id: str) -> str | None:
    """Take the next still-owed catch-up instant (ISO string) for `task_id`,
    or `None` when nothing is owed. Persists the remainder immediately, so a
    crash between pops loses at most the one instant already handed out —
    never re-hands out an instant already consumed, and never loses the rest
    of the queue."""
    conn = _policy_connect()
    try:
        row = conn.execute(
            "SELECT catchup_pending_json FROM task_policies WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    finally:
        conn.close()
    raw = row["catchup_pending_json"] if row else None
    if not raw:
        return None
    try:
        pending = json.loads(raw)
    except Exception:
        logger.debug("bad catchup_pending_json for %s: %r", task_id, raw)
        return None
    if not pending:
        return None
    head, rest = pending[0], pending[1:]
    _set_catchup_pending(task_id, rest)
    return head


# ── #263: run window, period key, closed statuses ──────────────────────────
#
# See `src/task_windows.py` for the semantics. This is the storage: one row per
# task that declared a window and/or a period key, and one row per (task,
# period) that already ran.
from src.task_windows import (  # noqa: E402
    BLOCKED_LOGIN as _CS_BLOCKED_LOGIN,
    PERIOD_CONSUMING as _PERIOD_CONSUMING,
    SKIPPED_PAUSED as _CS_SKIPPED_PAUSED,
    SKIPPED_PERIOD as _CS_SKIPPED_PERIOD,
    SKIPPED_WINDOW as _CS_SKIPPED_WINDOW,
    closed_status_for,
    guard_anchor as _guard_anchor,
    normalize_period_key,
    normalize_window_minutes,
    period_value as _period_value,
    window_violation as _window_violation,
)

_UNSET = object()

#: The startup sweep pushes an overdue task to fire 60 s later; the window is
#: judged against the moment it will really run, not the moment of the sweep.
SWEEP_GRACE = timedelta(seconds=120)


def _parse_dt(raw):
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except Exception:
        return None


def set_task_schedule_guard(task_id: str, *, window_minutes=_UNSET, period_key=_UNSET) -> dict:
    """Declare (or clear) a task's run window and period key.

    A field left at `_UNSET` keeps what the task had; `None` (or `0` for the
    window) clears it. Raises ValueError on an invalid value, before anything
    is written."""
    current = get_task_schedule_guard(task_id)
    window = current["window_minutes"] if window_minutes is _UNSET else normalize_window_minutes(window_minutes)
    period = current["period_key"] if period_key is _UNSET else normalize_period_key(period_key)
    conn = _policy_connect()
    try:
        conn.execute(
            "INSERT INTO task_schedule_guard (task_id, window_minutes, period_key, updated_at) "
            "VALUES (?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
            "window_minutes=excluded.window_minutes, period_key=excluded.period_key, "
            "updated_at=excluded.updated_at",
            (task_id, window, period, _utcnow().isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    return {"window_minutes": window, "period_key": period}


def get_task_schedule_guard(task_id: str) -> dict:
    """`{window_minutes, period_key, due_origin, origin_applies_to}`; every
    value `None` for a task that never declared a guard."""
    conn = _policy_connect()
    try:
        row = conn.execute("SELECT * FROM task_schedule_guard WHERE task_id = ?", (task_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"window_minutes": None, "period_key": None, "due_origin": None, "origin_applies_to": None}
    return {
        "window_minutes": row["window_minutes"] or None,
        "period_key": row["period_key"] or None,
        "due_origin": _parse_dt(row["due_origin"]),
        "origin_applies_to": _parse_dt(row["origin_applies_to"]),
    }


def guarded_task_ids() -> set:
    """Ids of the tasks that declared a window and/or a period key."""
    conn = _policy_connect()
    try:
        rows = conn.execute(
            "SELECT task_id FROM task_schedule_guard "
            "WHERE window_minutes IS NOT NULL OR period_key IS NOT NULL").fetchall()
    finally:
        conn.close()
    return {r["task_id"] for r in rows}


def postpone_due(task_id: str, old_due, new_due) -> None:
    """The scheduler is about to move a guarded task's `next_run` from
    `old_due` to `new_due` WITHOUT running it (the foreground is busy, a quiet
    window, the startup sweep). Remember the instant it was first due, valid
    only for `new_due`: any other change of `next_run` (a resume, an edit, the
    normal advance after a run) silently invalidates it."""
    if old_due is None or new_due is None:
        return
    conn = _policy_connect()
    try:
        row = conn.execute(
            "SELECT window_minutes, period_key, due_origin, origin_applies_to "
            "FROM task_schedule_guard WHERE task_id = ?", (task_id,)).fetchone()
        if row is None or not (row["window_minutes"] or row["period_key"]):
            return
        carried = None
        if _parse_dt(row["origin_applies_to"]) == old_due and row["due_origin"]:
            carried = row["due_origin"]
        conn.execute(
            "UPDATE task_schedule_guard SET due_origin=?, origin_applies_to=?, updated_at=? WHERE task_id=?",
            (carried or old_due.isoformat(), new_due.isoformat(), _utcnow().isoformat(), task_id),
        )
        conn.commit()
    finally:
        conn.close()


def period_taken(task_id: str, period_val: str) -> bool:
    conn = _policy_connect()
    try:
        row = conn.execute(
            "SELECT 1 FROM task_period_log WHERE task_id = ? AND period_value = ?",
            (task_id, period_val)).fetchone()
    finally:
        conn.close()
    return row is not None


def consume_period(task_id: str, period_val: str, closed: str, run_id: str | None = None) -> bool:
    """Mark a period as run. `True` the first time, `False` if it already was
    (the PRIMARY KEY decides, so two workers cannot both win)."""
    conn = _policy_connect()
    try:
        try:
            conn.execute(
                "INSERT INTO task_period_log (task_id, period_value, closed_status, run_id, claimed_at) "
                "VALUES (?,?,?,?,?)",
                (task_id, period_val, closed, run_id, _utcnow().isoformat()),
            )
            conn.commit()
            return True
        except _sqlite3.IntegrityError:
            conn.rollback()
            return False
    finally:
        conn.close()


#: The three honest answers to "what if this occurrence runs twice?".
#:
#: at_most_once      -- repeating it is worse than skipping it, so a lease that
#:                      expired under a dead worker is abandoned, not re-taken.
#: at_least_once     -- repeating it costs a row somebody can delete, so a
#:                      recovered lease is simply claimed again.
#: effectively_once  -- the destination itself refuses a key it has seen, so a
#:                      repeat is absorbed at the far end.
AT_MOST_ONCE = "at_most_once"
AT_LEAST_ONCE = "at_least_once"
EFFECTIVELY_ONCE = "effectively_once"
DELIVERY_SEMANTICS = (AT_MOST_ONCE, AT_LEAST_ONCE, EFFECTIVELY_ONCE)

#: Output targets that never leave Faustus. Repeating one of these costs a
#: duplicate row in the user's own database, which is why they are the only
#: targets allowed to be at_least_once.
IN_HOUSE_TARGETS = frozenset({"", "session", "notification", "activity"})

#: Destinations that honour the occurrence key we hand them -- i.e. where the
#: far end genuinely refuses a key it has already seen. Deliberately empty: no
#: delivery path in Faustus does this yet, and effectively_once promised
#: without the destination's cooperation is just exactly-once folklore with a
#: constant in front of it. Name a sink here only when its adapter really
#: deduplicates, and `delivery_semantics` will start promising it.
IDEMPOTENT_SINKS: frozenset = frozenset()

#: This process, as a lease holder. Host and pid say which machine and which
#: interpreter; the random tail stops a recycled pid from inheriting the
#: claims of the process that had it before.
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class TaskStalled(Exception):
    """This task keeps failing the same way and is waiting (src/stalled_requests.py): it did not run."""


def _stalled_caller(task) -> stalled_requests.Caller:
    return stalled_requests.Caller("schedule", str(task.name or "task"), str(task.id or ""))


def _asked_text(task) -> str:
    return "\n".join(str(part) for part in (task.task_type, task.action, task.prompt) if part)


class TaskFenced(Exception):
    """A06: raised when `TaskScheduler._still_owner_or_fenced` finds this
    attempt's lease generation no longer current — a takeover happened (the
    lease expired and someone, possibly this same process on a later claim,
    re-claimed the task) between this attempt starting and it reaching an
    external effect or its result write. Caught in `_execute_task_locked`
    the same way `TaskDeferred`/`TaskNoop` already are: as a distinct,
    expected outcome, recorded as `run.status = "fenced"` — never the
    generic `error` an unhandled exception there would produce, because
    this is not a bug, it is the fencing working."""


def occurrence_key(task_id: str, due_at: datetime | None) -> str:
    """The stable name of one *occurrence* of a task.

    Derived from the task and the moment it was due -- never from the clock at
    dispatch time and never from the attempt number. That is the entire point:
    a retry after a recovered lease has to carry the SAME string as the attempt
    that died, or a destination that deduplicates has nothing to match against.
    """
    stamp = due_at.replace(microsecond=0).isoformat() if due_at else "unscheduled"
    return f"task:{task_id}:{stamp}"


# A24's own vocabulary for the same string: "each occurrence has a
# fire_key = task_id + scheduled_at, unique". `occurrence_key` already
# computes exactly that (and existing callers keep using that name) — `fire_key`
# is an alias so code/tests written against the contract's naming and code
# written against the pre-existing lease/dedup naming both call the same
# function and can never disagree about what one occurrence's key is.
fire_key = occurrence_key


def claim_fire_key(task_id: str, due_at: datetime | None) -> bool:
    """Claim the `fire_key` for one occurrence. `True` the first time it is
    called for a given `(task_id, due_at)` pair, `False` every time after.

    This is the second, independent line of defense the contract asks for
    on top of `_claim_due_task`'s row-level lease CAS: that UPDATE...WHERE
    already stops two schedulers from both winning the SAME row at the SQL
    level, but it says nothing about a *retry* that computes the same
    `due_at` again after the lease was released (a crash right after
    dispatch, a caller that re-derives `due_at` instead of reusing the
    lease's `lease_key`) — or about a second delivery attempt that reaches
    this function from outside the claim path entirely (a queued retry, a
    manual re-trigger of "the 09:00 run"). A `PRIMARY KEY` constraint on
    `scheduler_fire_log.fire_key` is what actually enforces "once": the
    `INSERT` either lands or raises `IntegrityError`, and SQLite serializes
    writers, so two threads/processes racing this on the same key cannot
    both come away with `True` — see
    `tests/acceptance/test_a24_scheduler_dst_misfire.py::test_two_concurrent_claims_dedupe_by_fire_key`.
    """
    return _claim_fire_key_literal(fire_key(task_id, due_at), task_id,
                                   due_at.isoformat() if due_at else None)


def _claim_fire_key_literal(key: str, task_id: str, scheduled_at_iso: str | None) -> bool:
    """The actual `INSERT`; shared by `claim_fire_key` (formats a `due_at`
    into a key) and callers that already hold a precomputed key string —
    `task.lease_key` in `_execute_task_locked` IS the occurrence's fire_key
    (see `_claim_due_task`'s COALESCE), so claiming it does not need to
    re-derive it from a datetime."""
    conn = _policy_connect()
    try:
        try:
            conn.execute(
                "INSERT INTO scheduler_fire_log (fire_key, task_id, scheduled_at, "
                "claimed_at, worker_id) VALUES (?,?,?,?,?)",
                (key, task_id, scheduled_at_iso, _utcnow().isoformat(), WORKER_ID),
            )
            conn.commit()
            return True
        except _sqlite3.IntegrityError:
            conn.rollback()
            return False
    finally:
        conn.close()


def delivery_semantics(task) -> str:
    """What this task's occurrence may honestly be promised.

    Read off the destination rather than off the task's importance: what
    decides whether a repeat is survivable is who receives it. Anything that
    leaves Faustus is at_most_once unless its adapter deduplicates on the key
    we send, because the alternative is a scheduler quietly promising
    exactly-once to an SMTP server that has never heard of an idempotency key.
    """
    target = str(getattr(task, "output_target", "") or "").strip().lower()
    if target in IDEMPOTENT_SINKS:
        return EFFECTIVELY_ONCE
    if target in IN_HOUSE_TARGETS:
        return AT_LEAST_ONCE
    return AT_MOST_ONCE


# Shell/file tools a scheduled task's agent should be offered by default,
# mirroring the chat agent (where these are on unless a privilege or global
# setting turns them off). The RAG tool selector + ASSISTANT_ALWAYS_AVAILABLE
# never include bash/python, so on a host with an empty/degraded tool-embedding
# index a task could not run shell or Python even for an admin owner. Offering
# them here is safe: stream_agent_loop's blocked_tools_for_owner() still strips
# this whole group for non-admin multi-user owners, and only admits it for
# admins and single-user (AUTH_ENABLED=false) deployments.
TASK_DEFAULT_SHELL_TOOLS = frozenset({
    "bash", "python", "read_file", "write_file", "edit_file",
    "grep", "glob", "ls", "get_workspace",
})


def compose_task_relevant_tools(rag_tools, assistant_always, disabled_tools):
    """Compose the relevant-tools set offered to a scheduled task's agent.

    Unions the RAG-retrieved tools, the assistant's always-available set, and
    the default shell/file group, then removes anything the task's crew
    explicitly disabled via its `enabled_tools` allowlist. Per-owner admin
    gating is applied later by stream_agent_loop (blocked_tools_for_owner).
    """
    tools = set(rag_tools) | set(assistant_always) | set(TASK_DEFAULT_SHELL_TOOLS)
    if disabled_tools:
        tools -= set(disabled_tools)
    return tools


# ── Shared TTL cache (singleflight) ────────────────────────────────────────
# Multiple scheduled tasks firing in the same minute often need the same
# external data (Miniflux unreads, MCP tool snapshots, etc.). This cache
# deduplicates those fetches — in-flight requests for the same key await the
# same underlying coroutine, and completed results are reused until TTL expiry.
_shared_cache: Dict[Tuple, Tuple[float, Any]] = {}
_shared_cache_pending: Dict[Tuple, asyncio.Future] = {}
_shared_cache_lock = asyncio.Lock()


async def _cached(key: Tuple, ttl: float, fetch: Callable[[], Awaitable[Any]]) -> Any:
    """Return a cached result for `key` if fresh, else call `fetch()` and store.

    Concurrent callers for the same missing key share one `fetch()` call.
    Exceptions propagate to every waiter and do not poison the cache.
    """
    now = time.monotonic()
    async with _shared_cache_lock:
        entry = _shared_cache.get(key)
        if entry and entry[0] > now:
            return entry[1]
        fut = _shared_cache_pending.get(key)
        if fut is not None:
            pending = fut
            owner = False
        else:
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            _shared_cache_pending[key] = fut
            pending = fut
            owner = True
    if not owner:
        # A cancelled consumer must not cancel the shared operation.
        return await asyncio.shield(pending)
    try:
        val = await fetch()
        async with _shared_cache_lock:
            _shared_cache[key] = (time.monotonic() + ttl, val)
        pending.set_result(val)
        return val
    except asyncio.CancelledError:
        pending.cancel()
        raise
    except Exception as e:
        pending.set_exception(e)
        pending.exception()  # Also consume when there were no waiting consumers.
        raise
    finally:
        # Same event-loop thread; cleanup must survive repeated cancellation.
        if _shared_cache_pending.get(key) is pending:
            _shared_cache_pending.pop(key, None)


def compute_next_run(schedule: str, scheduled_time: str,
                     scheduled_day: int = None,
                     scheduled_date: datetime = None,
                     after: datetime = None,
                     cron_expression: str = None,
                     tz_name: str = None,
                     dst_ambiguity_policy: str = DEFAULT_DST_AMBIGUITY_POLICY) -> datetime | None:
    """Compute the next run datetime (stored as naive UTC) based on schedule type.

    If `tz_name` is provided (IANA zone, e.g. "America/New_York"), `scheduled_time` /
    `scheduled_day` are interpreted as local wall-clock time in that zone and
    the result is converted to naive UTC for DB storage. If `tz_name` is None,
    the legacy behavior (`scheduled_time` interpreted as naive-UTC wall clock)
    is preserved so existing tasks don't shift.

    `dst_ambiguity_policy` (QA-43, one of `DST_AMBIGUITY_POLICIES`) says what
    to do when the computed wall-clock instant falls in a DST gap or repeat:
    see the constant's docstring. Defaults to `run_once`, which changes
    nothing on the 363 days a year this never applies and gives an explicit,
    tested answer on the two it does — this function no longer resolves that
    silently through whatever `zoneinfo` does by default. `run_all`'s SECOND
    occurrence is not returned by this call; see
    `TaskScheduler._next_moment_after` for how a task configured `run_all`
    gets the follow-up scheduled.
    """
    if dst_ambiguity_policy not in DST_AMBIGUITY_POLICIES:
        dst_ambiguity_policy = DEFAULT_DST_AMBIGUITY_POLICY
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        ZoneInfo = None

    tz = None
    if tz_name and ZoneInfo is not None:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = None

    # "now" used for comparisons. When tz is set we work entirely in local tz
    # and convert to UTC at the end. Otherwise we use naive UTC (legacy).
    if tz is not None:
        now_utc = after or _utcnow()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now = now_utc.astimezone(tz)
    else:
        now = after or _utcnow()

    def _to_utc_naive(dt: datetime) -> datetime:
        """Convert a tz-aware datetime to naive UTC for DB storage."""
        if dt.tzinfo is None:
            return dt
        return dt.astimezone(timezone.utc).replace(tzinfo=None)

    if schedule == "cron" and cron_expression:
        try:
            from croniter import croniter
            cron = croniter(cron_expression, now)
            nxt = cron.get_next(datetime)
            if tz is not None and nxt.tzinfo is None:
                nxt = nxt.replace(tzinfo=tz)
            if tz is not None:
                def _cron_step(_prev):
                    stepped = cron.get_next(datetime)
                    if stepped.tzinfo is None:
                        stepped = stepped.replace(tzinfo=tz)
                    return stepped
                nxt = _advance_past_dst(nxt, tz, dst_ambiguity_policy, _cron_step)
            return _to_utc_naive(nxt) if tz is not None else nxt
        except Exception as e:
            logger.warning(f"Invalid cron expression '{cron_expression}': {e}")
            return None

    if schedule == "once":
        if scheduled_date and scheduled_date > (_to_utc_naive(now) if tz is not None else now):
            return scheduled_date
        return None

    if not scheduled_time:
        return None

    # Parse HH:MM — fail closed on malformed input (no colon, non-numeric,
    # out-of-range) the same way an invalid cron expression does above, so a
    # bad value like "9" or "9am" returns None instead of raising IndexError/
    # ValueError out of the create route (a 500) or the scheduler loop.
    parts = scheduled_time.split(":")
    try:
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("hour/minute out of range")
    except (ValueError, IndexError):
        logger.warning(f"Invalid scheduled_time '{scheduled_time}'")
        return None

    if schedule == "daily":
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        if tz is not None:
            candidate = _advance_past_dst(candidate, tz, dst_ambiguity_policy,
                                          lambda d: d + timedelta(days=1))
        return _to_utc_naive(candidate) if tz is not None else candidate

    if schedule == "weekly":
        day = scheduled_day if scheduled_day is not None else 0  # 0=Monday
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        days_ahead = day - candidate.weekday()
        if days_ahead < 0 or (days_ahead == 0 and candidate <= now):
            days_ahead += 7
        candidate += timedelta(days=days_ahead)
        if tz is not None:
            candidate = _advance_past_dst(candidate, tz, dst_ambiguity_policy,
                                          lambda d: d + timedelta(days=7))
        return _to_utc_naive(candidate) if tz is not None else candidate

    if schedule == "monthly":
        day = scheduled_day if scheduled_day is not None else 1
        try:
            candidate = now.replace(day=day, hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            # Short month: clamp to its last day (mirrors the next-month
            # clamp below) instead of silently skipping the whole month.
            if now.month == 12:
                last = now.replace(year=now.year + 1, month=1, day=1) - timedelta(days=1)
            else:
                last = now.replace(month=now.month + 1, day=1) - timedelta(days=1)
            candidate = last.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            if now.month == 12:
                next_month = now.replace(year=now.year + 1, month=1, day=1)
            else:
                next_month = now.replace(month=now.month + 1, day=1)
            try:
                candidate = next_month.replace(day=day, hour=hour, minute=minute, second=0, microsecond=0)
            except ValueError:
                if next_month.month == 12:
                    last = next_month.replace(year=next_month.year + 1, month=1, day=1) - timedelta(days=1)
                else:
                    last = next_month.replace(month=next_month.month + 1, day=1) - timedelta(days=1)
                candidate = last.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if tz is not None:
            def _monthly_step(d: datetime) -> datetime:
                base = d.replace(day=1) + timedelta(days=32)
                nm = base.replace(day=1)
                try:
                    return nm.replace(day=day, hour=hour, minute=minute, second=0, microsecond=0)
                except ValueError:
                    if nm.month == 12:
                        last2 = nm.replace(year=nm.year + 1, month=1, day=1) - timedelta(days=1)
                    else:
                        last2 = nm.replace(month=nm.month + 1, day=1) - timedelta(days=1)
                    return last2.replace(hour=hour, minute=minute, second=0, microsecond=0)
            candidate = _advance_past_dst(candidate, tz, dst_ambiguity_policy, _monthly_step)
        return _to_utc_naive(candidate) if tz is not None else candidate

    return None


def _resolve_task_timezone(db, task) -> str | None:
    """Look up the IANA timezone name for a task via its linked CrewMember, if any."""
    if isinstance(getattr(task, "timezone", None), str) and task.timezone:
        return task.timezone
    if not getattr(task, "crew_member_id", None):
        return None
    try:
        from core.database import CrewMember
        cm = db.query(CrewMember).filter(CrewMember.id == task.crew_member_id).first()
        if cm and cm.timezone:
            return cm.timezone
    except Exception:
        pass
    return None


# Built-in "housekeeping" tasks seeded for every owner, keyed by action.
# These are the canonical defaults — used both to seed and to revert a
# built-in task the user has altered. schedule "daily" uses scheduled_time;
# "cron" uses cron_expression.
HOUSEKEEPING_DEFAULTS = {
    "tidy_sessions":        {"name": "Chat Sessions Tidy",       "trigger_type": "event", "trigger_event": "session_created", "trigger_count": 5, "schedule": None, "scheduled_time": None, "cron_expression": None, "legacy_names": ["Tidy Chat Sessions"]},
    "tidy_documents":       {"name": "Documents Tidy",           "trigger_type": "event", "trigger_event": "document_created", "trigger_count": 5, "schedule": None, "scheduled_time": None, "cron_expression": None, "legacy_names": ["Tidy Documents"]},
    "consolidate_memory":   {"name": "Memory Tidy",              "trigger_type": "event", "trigger_event": "memory_added", "trigger_count": 5, "schedule": None, "scheduled_time": None, "cron_expression": None, "legacy_names": ["Tidy Memory"]},
    "tidy_research":        {"name": "Research Tidy",            "trigger_type": "event", "trigger_event": "research_completed", "trigger_count": 5, "schedule": None, "scheduled_time": None, "cron_expression": None, "legacy_names": ["Tidy Research"]},
    "summarize_emails":     {"name": "Email (Summary)",          "schedule": "cron",  "scheduled_time": None,    "cron_expression": "0 */2 * * *", "ship_paused": True, "legacy_names": ["Tidy Email (Summary)"]},
    "draft_email_replies":  {"name": "Email AI Auto Reply",      "schedule": "cron",  "scheduled_time": None,    "cron_expression": "0 */2 * * *", "ship_paused": True, "legacy_names": ["Tidy Email (Replies)", "AI Auto Reply"]},
    "email_auto_translate": {"name": "Email Auto Translate",     "schedule": "cron",  "scheduled_time": None,    "cron_expression": "0 */2 * * *", "ship_paused": True, "legacy_names": ["Auto-translate Emails", "Auto Translate Email"]},
    "extract_email_events": {"name": "Email Calendar Events",    "schedule": "cron",  "scheduled_time": None,    "cron_expression": "0 */1 * * *", "ship_paused": True, "legacy_names": ["Email → Calendar Events"]},
    "classify_events":      {"name": "Calendar Classify Events", "schedule": "cron",  "scheduled_time": None,    "cron_expression": "0 6,18 * * *", "ship_paused": True, "legacy_names": ["Classify Calendar Events"]},
    "check_email_urgency":   {"name": "Email Tags",               "schedule": "cron",  "scheduled_time": None,    "cron_expression": "0 * * * *", "ship_paused": True, "old_cron_expressions": ["*/15 * * * *"], "legacy_names": ["Email Triage", "Urgent Email"]},
    "audit_skills":          {"name": "Skills Audit",             "trigger_type": "event", "trigger_event": "skill_added", "trigger_count": 5, "schedule": None, "scheduled_time": None, "cron_expression": None, "legacy_names": ["Audit Skills"]},
}

RETIRED_HOUSEKEEPING_ACTIONS = frozenset({
    "tidy_calendar",
    "tidy_email_inbox",
    "mark_email_boundaries",
})


def _digest_windows(now):
    """(label, start, end) buckets for the calendar check-in digest.

    The windows are contiguous so no event is dropped between buckets — an
    earlier version started the 30-day window at now+8d while the week window
    ended at now+7d, so events ~7-8 days out fell into no bucket.
    """
    return [
        ("today_tomorrow", now, now + timedelta(days=2)),
        ("this_week", now + timedelta(days=2), now + timedelta(days=7)),
        ("next_30_days", now + timedelta(days=7), now + timedelta(days=30)),
    ]


def _checkin_calendar_events(db, owner, start, end):
    """Calendar events in [start, end] for ONE owner, for the check-in digest.

    Ownership lives on CalendarCal.owner; events inherit it via calendar_id.
    The digest query had no owner scope, so it pulled EVERY user's events into
    one user's check-in (a cross-tenant leak of summaries/locations). Scope it
    by joining CalendarCal, mirroring routes/calendar_routes.list_events.
    """
    from core.database import CalendarEvent as _CE, CalendarCal as _CC
    return (
        db.query(_CE)
        .join(_CC, _CE.calendar_id == _CC.id)
        .filter(
            _CC.owner == owner,
            _CE.dtstart >= start,
            _CE.dtstart <= end,
            _CE.status != "cancelled",
        )
        .order_by(_CE.dtstart)
        .all()
    )


def _normalize_chat_endpoint(url: str) -> str:
    """Repair a resolved task endpoint to a full chat-completions URL.

    Unlike the chat path — which stores ``build_chat_url(normalize_base(base))``
    on the session — the task executor passes ``task.endpoint_url`` verbatim to
    the model HTTP call. A bare OpenAI-compatible base such as
    ``http://host:11434/v1`` therefore POSTs to a 404 ("page not found") and the
    model silently appears to "return an empty response".

    Repair only bare OpenAI-compatible bases. Native-Ollama URLs (``/api...``)
    and URLs that already point at a concrete endpoint are returned untouched, so
    their own downstream normalizers keep working. Idempotent: a URL already
    ending in ``/chat/completions`` is left as-is.
    """
    if not url:
        return url
    # Imports kept function-local (endpoint_resolver pulls in heavy deps) but
    # OUTSIDE the try: an import failure is a real bug that should surface, not
    # be silently swallowed into the un-normalized URL this function exists to
    # repair.
    from urllib.parse import urlparse
    from src.endpoint_resolver import normalize_base, build_chat_url
    path = (urlparse(url).path or "").rstrip("/")
    if path == "/api" or path.startswith("/api/"):
        return url  # native Ollama — handled by the native path downstream
    if path.endswith(("/chat/completions", "/messages", "/responses", "/completions")):
        return url  # already a concrete endpoint
    try:
        return build_chat_url(normalize_base(url))
    except Exception:
        # Guard only the actual normalization. Returning the URL un-normalized
        # reverts to the 404 this fixes, so make the silent revert visible.
        logger.debug("task endpoint normalization failed for %r; using as-is", url, exc_info=True)
        return url


class TaskScheduler:
    #: Task id -> how its last model turn went (one scheduler per process).
    _useless_turns: Dict[str, Any] = {}

    def __init__(self, session_manager):
        self._session_manager = session_manager
        self._running = False
        self._task = None
        self._executing = set()  # task IDs currently running OR queued behind the semaphore
        # Guards mutations of _executing. _check_due_tasks runs in the loop
        # coroutine; trigger_task() can be called from request handlers; the
        # event bus fires from background tasks. Without this lock long-running
        # tasks could be double-dispatched.
        self._executing_lock = asyncio.Lock()
        self._pending_notifications = []  # completed task notifications
        self._task_defer_counts = {}
        # Strict serial execution — exactly one task runs at a time. Anything
        # else (manual trigger, scheduled dispatch, task chain) waits behind
        # the semaphore as "queued" and starts when the current run finishes.
        # This is a hard guarantee, not configurable.
        self._run_semaphore = asyncio.Semaphore(1)
        self._concurrency_cap = 1
        self._task_handles = {}
        # Set once, the first time a claim finds no lease columns, so a
        # degraded deployment says so exactly once instead of every tick.
        self._lease_warned = False
        # A06: task_id -> the lease_generation this process was handed the
        # LAST time it claimed that task (_claim_due_task). Read by
        # `still_owner`/`_still_owner_or_fenced` right before an attempt
        # produces an external effect or writes its result, so a zombie
        # attempt whose lease was taken over by another worker (expired,
        # then re-claimed) can tell and abort instead of racing the new
        # owner. Popped on release; a stale entry left by a crash is
        # harmless — the next claim on that task_id overwrites it before
        # anything reads it.
        self._lease_generation: Dict[str, int] = {}

    # ── the claim, and what holds it ──────────────────────────────────────

    def _lease_capable(self) -> bool:
        """Whether the ScheduledTask mapping in front of us carries the lease
        columns.

        An install whose init_db migration has not run yet -- and the cut-down
        models a couple of tests bind in place of the real one -- would raise
        on every claim. Falling back leaves such a scheduler with exactly the
        guarantee it had before this change and nothing worse, and says so
        once so the weaker guarantee is not a silent one.
        """
        from core.database import ScheduledTask
        ok = all(hasattr(ScheduledTask, column) for column in
                 ("lease_owner", "lease_expires_at", "lease_heartbeat_at",
                  "lease_attempt", "lease_key", "lease_generation"))
        if not ok and not getattr(self, "_lease_warned", False):
            self._lease_warned = True
            logger.warning(
                "scheduled_tasks has no lease columns; falling back to the "
                "in-process dispatch guard, which does not protect against a "
                "second worker, a second window or a restart")
        return ok

    def _claim_due_task(self, task_id: str, due_at, now: datetime) -> bool:
        """Take the dispatch lease on one due task, in a single statement.

        The WHERE clause is the whole mechanism: the row is claimed only while
        it is still active, still due, and either unleased or holding a lease
        that has run out. Two schedulers pointed at the same database cannot
        both come away with a rowcount of 1, so the loser skips the task
        instead of sending the same email a second time.

        `lease_key` is COALESCEd rather than overwritten so that an attempt
        picking up a lease recovered from a dead worker inherits that
        occurrence's key; `lease_attempt` counts the attempts at it. A clean
        release clears both, which is what makes the next occurrence a new one
        rather than a continuation of this one.

        Its own session on purpose: the caller's read transaction holds a
        shared lock on the same SQLite file, and a write issued underneath it
        comes back as `database is locked` rather than as a clean lost race.
        """
        if not self._lease_capable():
            return True
        from sqlalchemy import case, func, or_
        from sqlalchemy.exc import OperationalError
        from core.database import ScheduledTask, SessionLocal

        key = occurrence_key(task_id, due_at)
        db = SessionLocal()
        try:
            claimed = (
                db.query(ScheduledTask)
                .filter(
                    ScheduledTask.id == task_id,
                    ScheduledTask.status == "active",
                    ScheduledTask.next_run <= now,
                    or_(ScheduledTask.lease_owner.is_(None),
                        ScheduledTask.lease_expires_at.is_(None),
                        ScheduledTask.lease_expires_at <= now),
                )
                .update(
                    {
                        "lease_owner": WORKER_ID,
                        "lease_expires_at": now + timedelta(seconds=LEASE_SECONDS),
                        "lease_heartbeat_at": now,
                        "lease_key": func.coalesce(ScheduledTask.lease_key, key),
                        "lease_attempt": func.coalesce(ScheduledTask.lease_attempt, 0) + 1,
                        # A06: bumped on EVERY successful claim, fresh or
                        # taken over from an expired lease — never reset by
                        # `_release_lease`, so it only ever grows across the
                        # task's whole lifetime. `still_owner` compares the
                        # generation an attempt was handed here against
                        # whatever this column holds right before an effect;
                        # a takeover always changes it, a heartbeat never does.
                        "lease_generation": func.coalesce(ScheduledTask.lease_generation, 0) + 1,
                    },
                    synchronize_session=False,
                )
            )
            db.commit()
            if claimed:
                row = (
                    db.query(ScheduledTask.lease_generation)
                    .filter(ScheduledTask.id == task_id)
                    .first()
                )
                if not hasattr(self, "_lease_generation"):
                    # A test (or any caller) that built this scheduler via
                    # TaskScheduler.__new__ and set only the attributes it
                    # needed predates this store. Create it lazily rather
                    # than require every such fixture to know about it.
                    self._lease_generation = {}
                self._lease_generation[task_id] = int(row[0]) if row and row[0] is not None else 0
            claimed = bool(claimed)
        except OperationalError as e:
            # Somebody else is mid-write on the same row. Treating that as a
            # lost race costs at most one tick of delay; treating it as an
            # error would stall the whole sweep behind one busy row.
            db.rollback()
            logger.debug("lease claim for %s lost to a concurrent writer: %s", task_id, e)
            return False
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
        return claimed
        # NOTE (A24): `fire_key`/`claim_fire_key` are deliberately NOT wired
        # in here. This method's CAS already gives exactly one caller the
        # row per claim, and a LEGITIMATE retry after lease recovery
        # (`_recover_expired_leases`) claims the very same `due_at` again on
        # purpose — rejecting that here would turn every recovered lease
        # into a permanently stuck occurrence (see
        # `tests/test_scheduler_lease_claim.py::
        # test_a_recovered_lease_keeps_the_occurrence_key_and_counts_the_attempt`,
        # which failed exactly this way while this WAS wired in here). The
        # fire_key gate belongs at the point that actually produces (or is
        # about to produce) the effect/result — see
        # `_execute_task_locked`'s `claim_fire_key` call — where "attempt 2
        # of the same claim" and "the SAME occurrence already delivered" are
        # actually distinguishable.

    def _release_lease(self, task_id: str) -> bool:
        """Hand the claim back once the occurrence has been attempted.

        Conditional on still owning it: a lease this process let expire and
        somebody else recovered belongs to them now, and clearing it blindly
        would put the task in front of a third worker while the second is
        inside it. Clearing `lease_key` here is what ends the occurrence --
        the next one computes a fresh key and starts again at attempt 1.
        """
        if not self._lease_capable():
            return False
        from core.database import ScheduledTask, SessionLocal
        db = SessionLocal()
        try:
            released = (
                db.query(ScheduledTask)
                .filter(ScheduledTask.id == task_id,
                        ScheduledTask.lease_owner == WORKER_ID)
                .update({"lease_owner": None, "lease_expires_at": None,
                         "lease_heartbeat_at": None, "lease_key": None,
                         "lease_attempt": 0},
                        synchronize_session=False)
            )
            db.commit()
            return bool(released)
        except Exception:
            db.rollback()
            logger.debug("lease release for %s failed", task_id, exc_info=True)
            return False
        finally:
            db.close()
            # A06: this attempt is over one way or another — drop its
            # tracked generation so a leftover entry from THIS task_id's
            # previous occurrence can never be read by a later, unrelated
            # attempt. `_claim_due_task` repopulates it on the next claim.
            getattr(self, "_lease_generation", {}).pop(task_id, None)

    def _heartbeat_lease(self, task_id: str) -> bool:
        """Push our lease forward. Returns False once it is no longer ours.

        A task that legitimately runs for an hour must not look abandoned at
        minute sixteen; and a process that lost its claim while wedged must
        find that out from the row rather than keep believing it holds one.
        """
        if not self._lease_capable():
            return False
        from core.database import ScheduledTask, SessionLocal
        now = _utcnow()
        db = SessionLocal()
        try:
            kept = (
                db.query(ScheduledTask)
                .filter(ScheduledTask.id == task_id,
                        ScheduledTask.lease_owner == WORKER_ID)
                .update({"lease_heartbeat_at": now,
                         "lease_expires_at": now + timedelta(seconds=LEASE_SECONDS)},
                        synchronize_session=False)
            )
            db.commit()
            return bool(kept)
        except Exception:
            db.rollback()
            logger.debug("lease heartbeat for %s failed", task_id, exc_info=True)
            return False
        finally:
            db.close()

    def still_owner(self, task_id: str, generation: int) -> bool:
        """A06: whether `generation` — the `lease_generation` value
        `_claim_due_task` handed this attempt when it claimed `task_id` — is
        still the row's current generation AND this worker still holds the
        lease.

        False means a takeover happened after this attempt claimed the task:
        the lease expired (this process fell behind on heartbeats, was
        starved, or is simply slower than the timeout) and a different
        worker (this process or another one, after a restart) re-claimed it,
        which always bumps `lease_generation`. A caller about to produce an
        external effect or write a result calls this FIRST and aborts
        (`fenced`, not `failed`) rather than race the new owner — see
        `_still_owner_or_fenced`, the call sites in `_execute_task_locked`/
        `_execute_action`/`_execute_llm_task`, and the parallel
        `src.workflows.store.claim_active` for the workflow-node case.

        Fails OPEN (True) when `_lease_capable()` is False (columns absent —
        an un-migrated install, or a test's cut-down model): the same
        degraded-but-working posture every other lease method here already
        takes, not a new failure mode this method introduces.
        """
        if not self._lease_capable():
            return True
        from core.database import ScheduledTask, SessionLocal
        db = SessionLocal()
        try:
            row = (
                db.query(ScheduledTask.lease_owner, ScheduledTask.lease_generation)
                .filter(ScheduledTask.id == task_id)
                .first()
            )
            if row is None:
                return False
            owner, current_generation = row
            return owner == WORKER_ID and int(current_generation or 0) == int(generation)
        finally:
            db.close()

    def _still_owner_or_fenced(self, task_id: str) -> bool:
        """`still_owner`, using the generation THIS process's `_claim_due_task`
        recorded for `task_id` (`self._lease_generation`). True when there is
        no recorded generation at all (an un-migrated install, or a manual/
        test call that never went through `_claim_due_task`) — nothing to
        fence against in that case, matching `still_owner`'s own fail-open
        when lease columns are absent."""
        generation = getattr(self, "_lease_generation", {}).get(task_id)
        if generation is None:
            return True
        return self.still_owner(task_id, generation)

    async def _heartbeat_loop(self, task_id: str):
        """Keep one task's lease alive for as long as this coroutine lives."""
        while True:
            await asyncio.sleep(LEASE_HEARTBEAT_SECONDS)
            if not self._heartbeat_lease(task_id):
                return

    def current_occurrence(self, task_id: str) -> Dict[str, Any]:
        """What an adapter with an external effect would need to deduplicate:
        the occurrence's stable key, which attempt this is, and what the
        scheduler is willing to promise about repeats.

        This is the seam, not the plumbing. Nothing downstream consumes it yet
        -- the delivery adapters live in other modules -- and saying so is
        better than a key that is passed around and honoured nowhere.
        """
        from core.database import ScheduledTask, SessionLocal
        db = SessionLocal()
        try:
            row = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if row is None:
                return {}
            key = getattr(row, "lease_key", None) or occurrence_key(task_id, row.next_run)
            return {"task_id": task_id, "idempotency_key": key,
                    "attempt": int(getattr(row, "lease_attempt", 0) or 0),
                    "semantics": delivery_semantics(row),
                    "lease_owner": getattr(row, "lease_owner", None),
                    "lease_expires_at": getattr(row, "lease_expires_at", None)}
        finally:
            db.close()

    def _recover_expired_leases(self) -> list:
        """Deal with claims held by processes that are no longer there.

        Run at startup, when the population of dead lease holders is at its
        largest, and on every tick, because a heartbeat can die without the
        server doing so. What happens next is decided by the destination
        rather than by hope: an at_most_once occurrence is abandoned and the
        task moved on to its next scheduled moment, because sending the email
        a second time is the exact failure this mechanism exists to prevent;
        anything else has its lease cleared while KEEPING the occurrence key,
        so the ordinary claim picks it up again as attempt two of the same
        piece of work.
        """
        if not self._lease_capable():
            return []
        from core.database import ScheduledTask, SessionLocal, TaskRun
        now = _utcnow()
        recovered = []
        db = SessionLocal()
        try:
            stale = db.query(ScheduledTask).filter(
                ScheduledTask.status == "active",
                ScheduledTask.lease_owner.isnot(None),
                ScheduledTask.lease_expires_at.isnot(None),
                ScheduledTask.lease_expires_at <= now,
            ).all()
            for row in stale:
                semantics = delivery_semantics(row)
                key = row.lease_key or occurrence_key(row.id, row.next_run)
                attempt = int(row.lease_attempt or 0)
                row.lease_owner = None
                row.lease_expires_at = None
                row.lease_heartbeat_at = None
                if semantics == AT_MOST_ONCE:
                    # The occurrence is dropped, not retried, and the drop is
                    # written down: a person looking at Activity has to be
                    # able to see that this run never happened rather than
                    # find a silent gap between two successes.
                    row.lease_key = None
                    row.lease_attempt = 0
                    row.next_run = self._next_moment_after(db, row, now)
                    if row.next_run is None and (row.schedule or "") == "once":
                        row.status = "completed"
                    elif row.next_run is None:
                        row.next_run = now + timedelta(minutes=15)
                    try:
                        db.add(TaskRun(
                            id=str(uuid.uuid4()), task_id=row.id, started_at=now,
                            finished_at=now, status="aborted",
                            error=(f"occurrence {key} was claimed by a worker that "
                                   f"stopped answering; {semantics} means it is "
                                   f"abandoned rather than repeated"),
                        ))
                    except Exception:
                        logger.debug("could not record abandoned occurrence %s", key,
                                     exc_info=True)
                    action = "abandoned"
                else:
                    action = "released"
                recovered.append({"task_id": row.id, "semantics": semantics,
                                  "action": action, "idempotency_key": key,
                                  "attempt": attempt})
            if recovered:
                db.commit()
                logger.warning("Recovered %d expired scheduler lease(s): %s",
                               len(recovered),
                               ", ".join(f"{r['task_id']}={r['action']}" for r in recovered))
            return recovered
        except Exception:
            db.rollback()
            logger.debug("lease recovery sweep failed", exc_info=True)
            return []
        finally:
            db.close()

    def _next_moment_after(self, db, task, after: datetime):
        """The task's next scheduled moment, or None when it has no more.

        AUTO-01/QA-43: reads the task's own `dst_ambiguity_policy` (default
        `run_once`, back-compatible with every task that never declared one)
        instead of the module default, and — for `run_all` — first checks
        whether a second, `fold=1` occurrence of an ambiguous wall-clock is
        still owed from the LAST call before computing a fresh cycle.

        A24: a task whose `misfire_policy` is `catch_up_max:k` may also owe
        one or more still-unfired catch-up instants queued by the startup
        sweep (`start()`'s misfire block) — those are drained FIRST, ahead of
        even a pending `run_all` follow-up, because they are older debt: the
        misfire happened before this call, the DST ambiguity (if any) is
        just how each individual catch-up instant itself resolves.
        """
        catchup = _pop_catchup_pending(task.id)
        if catchup:
            try:
                return datetime.fromisoformat(catchup)
            except Exception:
                logger.debug("bad catchup_pending entry for %s: %r", task.id, catchup)
        policy = get_task_policy(task.id)
        pending = _get_run_all_pending(task.id)
        if pending:
            _set_run_all_pending(task.id, None)
            try:
                return datetime.fromisoformat(pending)
            except Exception:
                logger.debug("bad run_all_pending_at for %s: %r", task.id, pending)
        try:
            tz_name = _resolve_task_timezone(db, task)
            next_run = compute_next_run(
                task.schedule, task.scheduled_time, task.scheduled_day,
                task.scheduled_date, after=after,
                cron_expression=task.cron_expression,
                tz_name=tz_name, dst_ambiguity_policy=policy["dst_ambiguity_policy"],
            )
            if next_run is not None and policy["dst_ambiguity_policy"] == "run_all" and tz_name:
                self._maybe_queue_run_all_followup(task.id, next_run, tz_name)
            return next_run
        except Exception:
            logger.debug("could not compute the next moment for %s", task.id, exc_info=True)
            return None

    def _maybe_queue_run_all_followup(self, task_id: str, next_run_utc_naive: datetime,
                                      tz_name: str) -> None:
        """If `next_run` landed on an ambiguous wall clock under `run_all`,
        remember the SECOND (`fold=1`) UTC instant so the very next call to
        `_next_moment_after` returns the repeat instead of jumping straight
        to the following cycle."""
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tz_name)
            local = next_run_utc_naive.replace(tzinfo=timezone.utc).astimezone(tz)
            status, _resolved = _dst_resolve(local.replace(tzinfo=None), tz, "run_once")
            if status != "ambiguous":
                return
            dt1 = local.replace(tzinfo=tz, fold=1)
            followup_utc = dt1.astimezone(timezone.utc).replace(tzinfo=None)
            if followup_utc > next_run_utc_naive:
                _set_run_all_pending(task_id, followup_utc.isoformat())
        except Exception:
            logger.debug("could not evaluate run_all follow-up for %s", task_id, exc_info=True)

    def _enumerate_missed_occurrences(self, db, task, missed_at: datetime,
                                      now: datetime, cap: int) -> list:
        """Up to `cap` occurrences from `missed_at` (inclusive) that fell
        before `now`, oldest first — the debt a `catch_up_max:k` task owes.

        Walks `compute_next_run` forward one cycle at a time rather than
        computing a closed form, so it honors the SAME per-occurrence DST
        policy `_next_moment_after` uses for the live schedule. Capped at
        `cap` results (never more, so a task offline for a year under
        `catch_up_max:3` enumerates 3 calls, not one per missed cycle) with
        one extra probe purely to decide whether more were abandoned than
        `cap` (informational — callers that only need the list ignore it).
        """
        tz_name = _resolve_task_timezone(db, task)
        policy = get_task_policy(task.id)
        dst_policy = policy["dst_ambiguity_policy"]
        out = [missed_at]
        cursor = missed_at
        while len(out) < cap:
            nxt = compute_next_run(
                task.schedule, task.scheduled_time, task.scheduled_day,
                task.scheduled_date, after=cursor, cron_expression=task.cron_expression,
                tz_name=tz_name, dst_ambiguity_policy=dst_policy,
            )
            if nxt is None or nxt >= now:
                break
            out.append(nxt)
            cursor = nxt
        return out

    # ── #263: run window, period key, closed skips ─────────────────────────

    def _guard_anchor_map(self) -> dict:
        """task_id -> (anchor, period value) of the occurrence being run, so
        the period can be closed when the run ends. Created lazily: a test
        that built this scheduler through `__new__` predates it."""
        m = getattr(self, "_guard_anchors", None)
        if m is None:
            m = self._guard_anchors = {}
        return m

    def _note_postponed(self, task_id: str, old_due, new_due) -> None:
        try:
            postpone_due(task_id, old_due, new_due)
        except Exception:
            logger.debug("could not remember the original due time of %s", task_id, exc_info=True)

    def _sweep_window_reason(self, task_id: str, old_due, now: datetime):
        """Startup sweep: the reason a run now would be outside the window, or
        None (inside it, or no window)."""
        try:
            guard = get_task_schedule_guard(task_id)
            if not guard["window_minutes"]:
                return None
            origin = guard["due_origin"] if guard["origin_applies_to"] == old_due else None
            return _window_violation(_guard_anchor(origin, old_due), now + SWEEP_GRACE,
                                     guard["window_minutes"])
        except Exception:
            logger.debug("window check failed for %s", task_id, exc_info=True)
            return None

    def _record_closed_skip(self, db, task, status: str, reason: str, due_at, now: datetime,
                            *, close_once: bool = True) -> None:
        """Write the run row of an occurrence that did not run, and move the
        schedule on. The fire-key claim keeps two workers from both writing it."""
        from core.database import TaskRun
        key = f"skip:{status}:{task.id}:{due_at.replace(microsecond=0).isoformat()}"
        first = _claim_fire_key_literal(key, task.id, due_at.isoformat())
        if first:
            db.add(TaskRun(
                id=str(uuid.uuid4()), task_id=task.id, started_at=now, finished_at=now,
                status=status, result=reason,
            ))
        # The schedule moves on whether or not this worker wrote the row:
        # leaving `next_run` in the past would re-dispatch the same slot on
        # every tick.
        if (task.trigger_type or "schedule") == "schedule":
            task.next_run = self._next_moment_after(db, task, after=now)
            if task.next_run is None and task.schedule == "once" and close_once:
                task.status = "completed"
        db.commit()
        if first:
            logger.info("Task %s (%s): %s -- %s", task.id, task.name, status, reason)

    def _guard_gate(self, task_id: str, due_at, now: datetime) -> bool:
        """True when a due task may run. False when it was closed as
        `skipped-window` / `skipped-period` (the row is written and the
        schedule has moved on). Never raises: a failure here lets the run
        through, which is what happened before the guards existed."""
        try:
            self._guard_anchor_map().pop(task_id, None)
            guard = get_task_schedule_guard(task_id)
            if not guard["window_minutes"] and not guard["period_key"]:
                return True
            from core.database import SessionLocal, ScheduledTask
            db = SessionLocal()
            try:
                task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                if not task or task.status != "active" or (task.trigger_type or "schedule") != "schedule":
                    return True
                origin = guard["due_origin"] if guard["origin_applies_to"] == due_at else None
                anchor = _guard_anchor(origin, due_at)
                reason = _window_violation(anchor, now, guard["window_minutes"])
                if reason:
                    self._record_closed_skip(db, task, _CS_SKIPPED_WINDOW, reason, due_at, now)
                    return False
                if guard["period_key"]:
                    pv = _period_value(anchor, _resolve_task_timezone(db, task), guard["period_key"])
                    if period_taken(task_id, pv):
                        self._record_closed_skip(
                            db, task, _CS_SKIPPED_PERIOD,
                            f"Period {pv} ({guard['period_key']}) already ran", due_at, now)
                        return False
                    self._guard_anchor_map()[task_id] = (anchor, pv)
                return True
            finally:
                db.close()
        except Exception:
            logger.warning("run-window check failed for %s; letting it run", task_id, exc_info=True)
            return True

    def _close_period(self, task_id: str, status, result, error, run_id) -> None:
        """A guarded occurrence finished: if it counts as having run, its
        period is used up. Blocked-at-login runs leave the period open."""
        if _MANUAL_RUN.get():
            return  # a manual run never touches the scheduled occurrence's entry
        entry = self._guard_anchor_map().pop(task_id, None)
        if not entry:
            return
        try:
            closed, _reason = closed_status_for(status, result, error)
            if closed in _PERIOD_CONSUMING:
                consume_period(task_id, entry[1], closed, run_id)
        except Exception:
            logger.debug("could not close the period of %s", task_id, exc_info=True)

    def _record_paused_skips(self, now: datetime) -> None:
        """A paused task that opted into the guards and whose slot has come
        gets a `skipped-paused` row for that slot (once; the schedule then
        moves to the next one). Tasks without a guard are not touched, so an
        existing install writes nothing new."""
        try:
            ids = guarded_task_ids()
            if not ids:
                return
            from core.database import SessionLocal, ScheduledTask
            db = SessionLocal()
            try:
                rows = db.query(ScheduledTask).filter(
                    ScheduledTask.id.in_(list(ids)),
                    ScheduledTask.status == "paused",
                    ScheduledTask.next_run.isnot(None),
                    ScheduledTask.next_run <= now,
                ).all()
                for task in rows:
                    if (task.trigger_type or "schedule") != "schedule":
                        continue
                    due = task.next_run
                    self._record_closed_skip(
                        db, task, _CS_SKIPPED_PAUSED,
                        f"Paused; the {due.replace(microsecond=0).isoformat(sep=' ')} UTC slot did not run",
                        due, now, close_once=False)
            finally:
                db.close()
        except Exception:
            logger.debug("paused-skip sweep failed", exc_info=True)

    def _set_run_progress(self, run_id: str, message: str):
        """Persist short live progress text for Activity while a run is active."""
        if not run_id:
            return
        try:
            from core.database import SessionLocal, TaskRun
            db = SessionLocal()
            try:
                run = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if run and run.status in ("queued", "running"):
                    run.result = (message or "")[:4000]
                    db.commit()
            finally:
                db.close()
        except Exception:
            logger.debug("Task progress update failed", exc_info=True)

    def _cancel_reason(self) -> str:
        """Why a run's coroutine was cancelled. The scheduler clears
        `_running` before it cancels anything on shutdown, so a cancel while
        stopping is a restart, not the user: Activity listed every task a
        restart cut short as "Stopped by user"."""
        return "Stopped by user" if getattr(self, "_running", True) else "Interrupted: Faustus was restarting"

    def _mark_run_aborted(self, task_id: str, run_id: str | None = None, message: str = "Stopped by user") -> bool:
        """Mark an active run as aborted. Used by stop/cancel paths."""
        try:
            from core.database import SessionLocal, TaskRun
            db = SessionLocal()
            try:
                q = db.query(TaskRun)
                if run_id:
                    q = q.filter(TaskRun.id == run_id)
                else:
                    q = q.filter(
                        TaskRun.task_id == task_id,
                        TaskRun.status.in_(("queued", "running")),
                    ).order_by(TaskRun.started_at.desc())
                run = q.first()
                if not run or run.status not in ("queued", "running"):
                    return False
                run.status = "aborted"
                run.error = message
                run.result = run.result or message
                run.finished_at = _utcnow()
                db.commit()
                return True
            finally:
                db.close()
        except Exception:
            logger.debug("Task abort marker failed for %s", task_id, exc_info=True)
            return False

    def add_notification(self, task_name: str, status: str, task_id: str = None, owner: str = None, body: str = None):
        """Store a notification about a completed task run. Tagged with the
        task's owner so `pop_notifications` can return only that user's
        notifications and prevent cross-tenant drain. `body` is the result
        text — populated when output_target='notification' so the client can
        show a rich browser Notification, not just a toast."""
        self._pending_notifications.append({
            "task_name": task_name,
            "status": status,
            "task_id": task_id,
            "owner": owner,
            "body": (body[:500] + "…") if body and len(body) > 500 else body,
            "timestamp": _utcnow().isoformat() + "Z",
        })
        # Cap at 50 to avoid unbounded growth
        if len(self._pending_notifications) > 50:
            self._pending_notifications = self._pending_notifications[-50:]

    def pop_notifications(self, owner: str = None) -> list:
        """Return and clear pending notifications.

        When `owner` is set, only matching notifications are returned (and
        cleared). Notifications stored before owner-tagging existed (or
        from owner-less tasks) are included when the caller is anonymous
        or when no owner filter is given — preserves backward behaviour
        for the legacy single-user deploy.
        """
        if owner is None:
            notes = self._pending_notifications[:]
            self._pending_notifications.clear()
            return notes
        # Strict owner scope — used to OR-in null-owner notifications for
        # "legacy single-user" compat but that leaked notification bodies to
        # any authenticated user once a second account existed.
        keep, take = [], []
        for n in self._pending_notifications:
            if n.get("owner") == owner:
                take.append(n)
            else:
                keep.append(n)
        self._pending_notifications = keep
        return take

    async def start(self):
        # On startup, mark any leftover "running" task_runs as errored. Without
        # this, a server crash leaves rows stuck running indefinitely and the
        # _executing in-memory set forgets them, so the UI shows phantoms.
        try:
            from core.database import SessionLocal, TaskRun
            db = SessionLocal()
            try:
                # Zombies from a prior server crash. Tagged "aborted" (not
                # "error") so the Activity view + error-rate stats don't
                # falsely blame the task for what was an infrastructure event.
                stale = db.query(TaskRun).filter(
                    TaskRun.status.in_(("running", "queued"))
                ).all()
                if stale:
                    now = _utcnow()
                    for r in stale:
                        old_status = r.status or "running"
                        r.status = "aborted"
                        r.error = "Server restarted while task was " + old_status
                        r.finished_at = now
                    db.commit()
                    logger.info(f"Cleared {len(stale)} stale task_runs from previous run")
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"Could not clear stale task_runs on startup: {e}")

        # Claims held by the process that just died. Reaped BEFORE the
        # next_run sweep below, which would otherwise move the due moment and
        # with it the occurrence key that a recovered attempt has to reuse.
        try:
            self._recover_expired_leases()
        except Exception as e:
            logger.warning(f"Could not recover expired task leases on startup: {e}")

        # Advance next_run for active tasks whose next_run is already in the
        # past — this is the misfire moment QA-43 names: the machine (or the
        # scheduler) was off across one or more due occurrences. What happens
        # next is per-task policy (AUTO-01), defaulted to the historical
        # behavior so an undeclared task changes nothing: `fire_immediately`
        # pushes it to fire shortly after startup, same as before this
        # existed; `skip` abandons the missed occurrence(s) entirely and
        # advances straight to the next FUTURE one, so a task due three times
        # in a three-hour outage runs zero times for that gap, not three and
        # not late.
        try:
            from core.database import SessionLocal as _SL, ScheduledTask as _ST
            db = _SL()
            try:
                now = _utcnow()
                overdue = db.query(_ST).filter(
                    _ST.status == "active",
                    _ST.next_run.isnot(None),
                    _ST.next_run < now,
                ).all()
                fired_soon = skipped = caught_up = 0
                if overdue:
                    for t in overdue:
                        policy = get_task_policy(t.id)
                        kind, k = _parse_misfire_policy(policy["misfire_policy"])
                        if kind == "skip":
                            missed_at = t.next_run
                            t.next_run = self._next_moment_after(db, t, after=now)
                            skipped += 1
                            logger.info(
                                "Task %s (%s) misfired at %s while nothing was watching; "
                                "misfire_policy=skip abandons it, next_run=%s",
                                t.id, t.name, missed_at, t.next_run,
                            )
                        elif kind == "catch_up_max":
                            missed_at = t.next_run
                            instants = self._enumerate_missed_occurrences(db, t, missed_at, now, cap=k)
                            to_fire, first = instants[:k], None
                            if to_fire:
                                first, rest = to_fire[0], to_fire[1:]
                                t.next_run = first
                                if rest:
                                    _set_catchup_pending(t.id, [d.isoformat() for d in rest])
                                caught_up += len(to_fire)
                            else:
                                # k somehow parsed to 0/enumeration found
                                # nothing before `now` — fall back to `skip`'s
                                # behavior rather than leave next_run in the
                                # past forever.
                                t.next_run = self._next_moment_after(db, t, after=now)
                                skipped += 1
                            logger.info(
                                "Task %s (%s) misfired at %s while nothing was watching; "
                                "misfire_policy=catch_up_max:%s will run %d missed "
                                "occurrence(s), next_run=%s",
                                t.id, t.name, missed_at, k, len(to_fire), t.next_run,
                            )
                        else:  # fire_once / fire_immediately (default)
                            old_due = t.next_run
                            late_reason = self._sweep_window_reason(t.id, old_due, now)
                            if late_reason:
                                # #263: the window already closed while nothing
                                # was watching -- a late run is not wanted.
                                self._record_closed_skip(db, t, _CS_SKIPPED_WINDOW, late_reason, old_due, now)
                                skipped += 1
                            else:
                                t.next_run = now + timedelta(seconds=60)
                                self._note_postponed(t.id, old_due, t.next_run)
                                fired_soon += 1
                    db.commit()
                    logger.info(
                        "Startup misfire sweep: %d overdue task(s) pushed to fire soon, "
                        "%d skipped to their next future occurrence, %d caught-up "
                        "occurrence(s) queued",
                        fired_soon, skipped, caught_up,
                    )
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"Could not advance overdue next_run on startup: {e}")

        # Defense-in-depth dedupe sweep: for any owner with >1 rows where
        # is_default_assistant=True, keep the oldest and demote the rest +
        # delete their orphaned check-in tasks. This is the safety net for
        # the synthetic-owner seeding bug (we cleaned a manual instance of
        # it, but a stale code path or DB import could recreate it).
        try:
            from core.database import SessionLocal, CrewMember, ScheduledTask
            db = SessionLocal()
            try:
                from sqlalchemy import func
                groups = db.query(CrewMember.owner, func.count(CrewMember.id).label("n")).filter(
                    CrewMember.is_default_assistant == True,  # noqa: E712
                ).group_by(CrewMember.owner).having(func.count(CrewMember.id) > 1).all()
                for owner, n in groups:
                    rows = db.query(CrewMember).filter(
                        CrewMember.owner == owner,
                        CrewMember.is_default_assistant == True,  # noqa: E712
                    ).order_by(CrewMember.created_at.asc()).all()
                    keep = rows[0]
                    losers = rows[1:]
                    loser_ids = [r.id for r in losers]
                    # Delete the orphaned tasks tied to the loser crews — they
                    # are duplicates of the keeper's check-ins.
                    n_tasks = db.query(ScheduledTask).filter(
                        ScheduledTask.crew_member_id.in_(loser_ids)
                    ).delete(synchronize_session=False)
                    for r in losers:
                        db.delete(r)
                    db.commit()
                    logger.warning(
                        "Default-assistant dedupe: owner=%r had %d rows, kept %s, "
                        "dropped %d crew + %d orphan tasks",
                        owner, n, keep.id, len(losers), n_tasks,
                    )
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"Could not dedupe default-assistant rows on startup: {e}")

        self._running = True
        self._task = asyncio.create_task(self._loop())
        # Internal background scanner that isn't a user-facing "task" — pure
        # infra (no LLM), shouldn't clutter the Tasks UI, fires on its own
        # cadence inside the scheduler process.
        #
        # Calendar event reminders are represented as Notes by the calendar UI,
        # so the Notes scanner is the single reminder dispatch path. Running the
        # old event scanner too caused duplicate emails/notifications for the
        # same calendar event.
        self._note_pings_task = asyncio.create_task(self._note_pings_loop())
        logger.info(f"Task scheduler started (concurrency cap: {self._concurrency_cap})")
        # Audit clusters: show any minute-of-day where >1 active scheduled
        # tasks land. Helps spot "all my tasks fire at 9am" patterns the user
        # may want to spread out.
        try:
            from core.database import SessionLocal, ScheduledTask
            db = SessionLocal()
            try:
                rows = db.query(ScheduledTask).filter(
                    ScheduledTask.status == "active",
                    ScheduledTask.trigger_type == "schedule",
                    ScheduledTask.next_run.isnot(None),
                ).all()
                buckets: Dict[str, list] = {}
                for r in rows:
                    if not r.next_run:
                        continue
                    key = r.next_run.strftime("%H:%M")
                    buckets.setdefault(key, []).append(r.name or r.id)
                clusters = {k: v for k, v in buckets.items() if len(v) > 1}
                if clusters:
                    summary = ", ".join(f"{k} ({len(v)})" for k, v in sorted(clusters.items()))
                    logger.info(f"Task scheduling clusters (>1 task/minute): {summary}")
            finally:
                db.close()
        except Exception as e:
            logger.debug(f"Cluster audit skipped: {e}")

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        for attr in ("_note_pings_task", "_event_pings_task"):
            t = getattr(self, attr, None)
            if t:
                t.cancel()
                try: await t
                except asyncio.CancelledError: pass
        logger.info("Task scheduler stopped")

    async def _note_pings_loop(self):
        """Built-in note-due scanner — ticks every 60s inside the scheduler.
        Pure infra (no LLM), doesn't surface in the Tasks UI. Iterates
        per-owner so cache pruning in `action_ping_notes` (which removes
        cache entries for notes not in the current scan's seen_ids) doesn't
        cross-delete other users' entries (review C4).
        """
        await asyncio.sleep(30)
        from src.builtin_actions import action_ping_notes, TaskNoop
        while self._running:
            owners = self._known_task_owners()
            for ow in (owners or [""]):
                try:
                    await action_ping_notes(owner=ow)
                except TaskNoop:
                    pass
                except Exception as e:
                    logger.warning(f"ping_notes background scanner errored for owner={ow!r}: {e}")
            await asyncio.sleep(60)  # 1 min

    async def _event_pings_loop(self):
        """Built-in calendar-event scanner — same recipe as note pings. Runs
        every 10 min, fires reminders via dispatch_reminder. Not a user task.
        Iterates per-owner so each user only gets their own calendar pings
        (passing owner="" globally would email User B's events to User A's
        configured SMTP "from" address — see review C3).
        """
        await asyncio.sleep(90)
        from src.builtin_actions import action_ping_events, TaskNoop
        while self._running:
            owners = self._known_task_owners()
            for ow in (owners or [""]):
                try:
                    await action_ping_events(owner=ow)
                except TaskNoop:
                    pass
                except Exception as e:
                    logger.warning(f"ping_events background scanner errored for owner={ow!r}: {e}")
            await asyncio.sleep(600)  # 10 min

    def _known_task_owners(self) -> list:
        """Distinct non-empty owners that background scanners should visit.

        Scheduled tasks used to be the only owner source. Calendar reminders
        are stored as Notes, though, so an account with due notes but no task
        rows could get the browser reminder while the backend email/ntfy
        scanner never ran for that owner.
        """
        from core.database import SessionLocal, ScheduledTask, Note
        db = SessionLocal()
        try:
            owners = set()
            for r in db.query(ScheduledTask.owner).distinct().all():
                if r[0]:
                    owners.add(r[0])
            note_q = db.query(Note.owner).filter(
                Note.due_date.isnot(None),
                Note.due_date != "",
                Note.archived == False,  # noqa: E712
            ).distinct()
            for r in note_q.all():
                if r[0]:
                    owners.add(r[0])
            return sorted(owners)
        except Exception:
            return []
        finally:
            db.close()

    async def _loop(self):
        await asyncio.sleep(10)
        while self._running:
            try:
                await stalled_requests.sweep()
                await self._check_due_tasks()
                from src.external_events import deliver_pending
                await deliver_pending()
            except Exception:
                logger.exception("Error in task scheduler loop")
            # Sleep until the next scheduled run, capped at 60s. A `* * * * *`
            # cron task previously fired up to ~60s late because we always
            # slept the full minute; now the loop wakes near the boundary.
            sleep_for = 60.0
            try:
                from core.database import SessionLocal as _SL, ScheduledTask as _ST
                _db = _SL()
                try:
                    next_run = _db.query(_ST.next_run).filter(
                        _ST.status == "active",
                        _ST.next_run.isnot(None),
                    ).order_by(_ST.next_run.asc()).first()
                    if next_run and next_run[0]:
                        delta = (next_run[0] - _utcnow()).total_seconds()
                        sleep_for = max(1.0, min(60.0, delta))
                finally:
                    _db.close()
            except Exception:
                pass
            await asyncio.sleep(sleep_for)

    async def _check_due_tasks(self):
        from core.database import SessionLocal, ScheduledTask
        db = SessionLocal()
        try:
            now = _utcnow()
            foreground_active = False
            try:
                from src.interactive_gate import has_foreground_activity
                foreground_active = has_foreground_activity()
            except Exception:
                foreground_active = False
            # The unattended-failure breaker (src/unattended_breaker.py): after a
            # run of failed unattended runs nothing new starts until it closes.
            breaker_until = None
            try:
                from src import unattended_breaker
                breaker_until = unattended_breaker.open_until()
            except Exception:
                breaker_until = None
            # Reap claims held by workers that stopped answering before
            # looking at what is due: without this a task whose holder was
            # killed stays unclaimable until its lease runs out on its own.
            self._recover_expired_leases()
            self._record_paused_skips(now)
            async with self._executing_lock:
                # Snapshot under the lock so we don't race with mid-iteration adds.
                executing_snapshot = set(self._executing)
                # Scheduled tasks and deferred event tasks both use next_run.
                due = db.query(ScheduledTask).filter(
                    ScheduledTask.status == "active",
                    ScheduledTask.next_run <= now,
                    ScheduledTask.id.notin_(executing_snapshot) if executing_snapshot else True,
                ).all()
                # Read the candidates out of the ORM objects and end this read
                # transaction before claiming anything. The claim is a write
                # from a second connection, and a SQLite reader still holding
                # this one's shared lock turns it into `database is locked`
                # instead of a clean loss of the race.
                candidates = [(t.id, t.next_run) for t in due]
                if foreground_active or breaker_until:
                    defer_to = (now + timedelta(minutes=15) if foreground_active
                                else datetime.fromtimestamp(breaker_until, tz=timezone.utc).replace(tzinfo=None))
                    light = []
                    for task in due:
                        if (foreground_active and not breaker_until and (task.task_type or "") == "action"
                                and (task.action or "") in LIGHT_BACKGROUND_ACTIONS):
                            light.append((task.id, task.next_run))
                            continue
                        self._note_postponed(task.id, task.next_run, defer_to)
                        task.next_run = defer_to
                    if due:
                        db.commit()
                    candidates = light
                else:
                    db.rollback()
                to_dispatch = []
                for task_id, due_at in candidates:
                    if task_id in self._executing:
                        continue
                    # The database decides, not the set. `_executing` only ever
                    # guarded this interpreter, and the run that happens twice
                    # is the one a second worker picked up.
                    if not self._claim_due_task(task_id, due_at, now):
                        continue
                    # #263: the run window and the period key are judged once
                    # the claim is ours, so a worker that did not win the
                    # claim cannot record a skip for a task another is running.
                    if not self._guard_gate(task_id, due_at, now):
                        self._release_lease(task_id)
                        continue
                    self._executing.add(task_id)
                    to_dispatch.append(task_id)
            for task_id in to_dispatch:
                asyncio.create_task(self._execute_task(task_id))
        finally:
            db.close()

    async def _execute_task(self, task_id: str, *, bypass_model_slot: bool = False, release_executing: bool = True):
        # Create the run record with status="queued" BEFORE waiting on the
        # semaphore so the UI can show that a manually-triggered task is in
        # line behind another. Once we acquire the slot, flip to "running"
        # and hand off to _execute_task_locked.
        from core.database import SessionLocal, TaskRun
        current = asyncio.current_task()
        if current:
            self._task_handles[task_id] = current
        run_id = str(uuid.uuid4())
        _q_db = SessionLocal()
        try:
            run = TaskRun(
                id=run_id,
                task_id=task_id,
                started_at=_utcnow(),
                status="queued",
                result="Queued — waiting for a free slot…",
            )
            _q_db.add(run)
            _q_db.commit()
        except Exception:
            logger.exception(f"Failed to create queued run row for task {task_id}")
        finally:
            _q_db.close()

        # Keep the claim alive for as long as the work actually takes.
        # Without this a task that legitimately runs longer than LEASE_SECONDS
        # would look abandoned to the recovery sweep and be handed to a second
        # worker while the first is still inside it.
        heartbeat = asyncio.create_task(self._heartbeat_loop(task_id))

        try:
            if bypass_model_slot or not self._task_needs_model_slot(task_id):
                await self._execute_task_locked(
                    task_id,
                    run_id,
                    release_executing=release_executing,
                    gate_foreground=not (bypass_model_slot or self._task_is_light(task_id)),
                )
                return

            async with self._run_semaphore:
                await self._execute_task_locked(
                    task_id,
                    run_id,
                    release_executing=release_executing,
                    gate_foreground=True,
                )
        except asyncio.CancelledError:
            # If cancellation happens while queued behind the semaphore,
            # _execute_task_locked never runs and cannot update the Activity row.
            self._mark_run_aborted(task_id, run_id, message=self._cancel_reason())
            self._defer_immediately_due_task(task_id, delay=timedelta(minutes=15))
            raise
        finally:
            heartbeat.cancel()
            # The occurrence is over -- cleanly or not, it was attempted by a
            # process still here to say so. Dropping the key together with the
            # lease is what makes the NEXT occurrence a new one instead of a
            # continuation of this attempt.
            self._release_lease(task_id)
            handle = self._task_handles.get(task_id)
            if handle is current:
                self._task_handles.pop(task_id, None)
            if release_executing:
                async with self._executing_lock:
                    self._executing.discard(task_id)

    def _note_stalled(self, task, error) -> None:
        """Book how a run ended for the same-request-same-failure rule (src/stalled_requests.py). A model turn
        that finished without getting anything done says so in ``_useless_turns``, whatever the run's status."""
        watch = self._useless_turns.pop(task.id, None)
        caller, asked = _stalled_caller(task), _asked_text(task)
        failures = watch.failures() if watch is not None and not watch.neutral else []
        if not failures and error:
            failures = [stalled_requests.classify(task.action or "task", error)]
        if not failures and watch is not None and watch.neutral:
            stalled_requests.release(caller, asked)
            return
        if failures and _MANUAL_RUN.get() and not stalled_requests.known(caller, asked):
            return
        stalled_requests.record(caller, asked, failures, tokens=getattr(watch, "tokens", 0),
                                session_id=str(task.session_id or ""))

    def _defer_immediately_due_task(self, task_id: str, *, delay: timedelta):
        """A queued task can be cancelled before _execute_task_locked gets a DB
        handle. If its next_run stays in the past, the scheduler dispatches it
        again on the next tick and spams aborted Activity rows."""
        try:
            from core.database import SessionLocal, ScheduledTask
            db = SessionLocal()
            try:
                task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                if (
                    task
                    and task.status == "active"
                    and task.next_run is not None
                    and task.next_run <= _utcnow()
                ):
                    _new_due = _utcnow() + delay
                    self._note_postponed(task_id, task.next_run, _new_due)
                    task.next_run = _new_due
                    db.commit()
            finally:
                db.close()
        except Exception:
            logger.debug("Failed to defer cancelled queued task %s", task_id, exc_info=True)

    async def _execute_task_locked(
        self,
        task_id: str,
        run_id: str,
        *,
        release_executing: bool = True,
        gate_foreground: bool = True,
    ):
        from core.database import SessionLocal, ScheduledTask, TaskRun

        db = SessionLocal()
        try:
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task or task.status != "active":
                # Task was paused/deleted while queued — record that outcome
                # so the run row doesn't sit as "queued" forever.
                stale = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if stale and stale.status == "queued":
                    if task is not None and task.status == "paused":
                        # #263: a paused task asked to run (a manual run, a
                        # firing that was already queued) is a closed outcome,
                        # not an error.
                        stale.status = _CS_SKIPPED_PAUSED
                        stale.result = "Task is paused; nothing ran"
                    else:
                        stale.status = "skipped"
                        stale.error = f"Task no longer active (status={task.status if task else 'deleted'})"
                    stale.finished_at = _utcnow()
                    db.commit()
                return

            if (
                is_admin_only_task_action(task.task_type, task.action)
                and not owner_has_admin_task_privileges(task.owner)
            ):
                msg = f"Action '{task.action}' requires admin privileges"
                blocked = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if blocked:
                    blocked.status = "error"
                    blocked.result = msg
                    blocked.error = msg
                    blocked.finished_at = _utcnow()
                task.status = "paused"
                task.next_run = None
                task.last_run = _utcnow()
                logger.warning(
                    "Paused admin-only task %s for non-admin owner %r",
                    task_id,
                    task.owner,
                )
                db.commit()
                return

            if gate_foreground:
                waiting = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if waiting and waiting.status == "queued":
                    waiting.result = "Queued — waiting for Faustus to be idle…"
                    db.commit()
                from src.interactive_gate import wait_for_interactive_quiet
                await wait_for_interactive_quiet(f"scheduled task {task.name}")

            # Flip the run from queued → running. Reset started_at to the
            # actual execution start so queue wait time is visible from
            # created_at vs started_at if we ever surface that.
            run = db.query(TaskRun).filter(TaskRun.id == run_id).first()
            if run:
                run.status = "running"
                run.started_at = _utcnow()
                run.result = "Starting…"
                db.commit()
            else:
                # Defensive: row may have been wiped; recreate so the rest of
                # the code can look it up by run_id without crashing.
                run = TaskRun(
                    id=run_id,
                    task_id=task.id,
                    started_at=_utcnow(),
                    status="running",
                    result="Starting…",
                )
                db.add(run)
                db.commit()

            task_type = task.task_type or "llm"

            from src import model_line
            model_line.automation(run_id)               # so that what waits for the model is told from what works

            from src.builtin_actions import TaskDeferred, TaskNoop

            # Cleared each run so an action task (no model) doesn't inherit a
            # previous llm/research run's model. The executors set it once the
            # model is resolved.
            self._last_run_model = None
            foreground_cancel = {"hit": False}
            foreground_monitor = None
            if gate_foreground:
                current_task = asyncio.current_task()

                async def _cancel_if_foreground_active():
                    # Give the just-finished quiet gate a tiny grace window,
                    # then keep enforcing "background means background" while
                    # a long email/LLM action is already running.
                    await asyncio.sleep(0.1)
                    from src.interactive_gate import has_foreground_activity
                    while True:
                        await asyncio.sleep(0.25)
                        if has_foreground_activity():
                            foreground_cancel["hit"] = True
                            logger.info("Task '%s' interrupted because Faustus became active", task.name)
                            if current_task:
                                current_task.cancel()
                            return

                foreground_monitor = asyncio.create_task(_cancel_if_foreground_active())
            try:
                # A06: the fencing check, right before this attempt can
                # produce any external effect. `_execute_action` and
                # `_execute_llm_task` re-check at their own entry too — this
                # one additionally covers `_execute_research_task`, and
                # closes the window between the claim (possibly ticks ago,
                # behind the model-slot semaphore or the foreground-quiet
                # gate above) and dispatch.
                if not self._still_owner_or_fenced(task_id):
                    raise TaskFenced(
                        f"lease generation for task {task_id} changed before dispatch; "
                        "another worker took over this occurrence"
                    )
                # The same task failing the same way stops until its cause is fixed or its wait is over.
                # A run the person asked for always goes through.
                stalled = None if _MANUAL_RUN.get() else await stalled_requests.admit(_stalled_caller(task), _asked_text(task))
                if stalled is not None:
                    raise TaskStalled(stalled["text"])
                # A24: the deduplication gate. `task.lease_key` IS this
                # occurrence's `fire_key` (`_claim_due_task` sets it via
                # COALESCE, so a retry after lease recovery inherits the
                # SAME key rather than minting a new one) — claiming it here,
                # right before the effect, is what actually distinguishes
                # "attempt 2 of an occurrence whose attempt 1 never got this
                # far" (claim succeeds, proceeds) from "this occurrence's
                # effect already ran" (claim fails, fenced) — unlike claiming
                # it back in `_claim_due_task`, which cannot tell those two
                # apart and would wrongly block the former (see that
                # method's docstring note). No `lease_key` (a degraded,
                # un-migrated install, or a manual trigger that bypassed the
                # claim) fails open, matching `_still_owner_or_fenced`.
                if task.lease_key and not _claim_fire_key_literal(task.lease_key, task.id, None):
                    raise TaskFenced(
                        f"occurrence {task.lease_key} for task {task_id} already "
                        "produced a result; not dispatching a duplicate"
                    )
                if task_type == "action":
                    result, success = await self._execute_action(task, run_id=run_id)
                    run.status = "success" if success else "error"
                    run.result = result
                    if not success:
                        run.error = result
                elif task_type == "research":
                    if task_id.startswith("event-"):
                        from services.hoard_copilot import global_model
                        selected = global_model(task.owner)
                        if not selected["endpoint_url"] or not selected["model"]:
                            raise RuntimeError("The configured global model is unavailable")
                        task.endpoint_url, task.model = selected["endpoint_url"], selected["model"]
                    result = await self._execute_research_task(task, db)
                    run.status = "success"
                    run.result = result
                else:
                    # LLM task — use agent loop for tool access
                    if task_id.startswith("event-"):
                        from services.hoard_copilot import global_model
                        selected = global_model(task.owner)
                        if not selected["endpoint_url"] or not selected["model"]:
                            raise RuntimeError("The configured global model is unavailable")
                        task.endpoint_url, task.model = selected["endpoint_url"], selected["model"]
                        task._external_global_event = True
                    result = await self._execute_llm_task(task, db)
                    run.status = "success"
                    run.result = result
                # Record which model actually ran (resolved inside the executor).
                if getattr(self, "_last_run_model", None):
                    run.model = self._last_run_model
                if run.status == "success":
                    await self._deliver_task_result(task, result, db, model=getattr(self, "_last_run_model", None))
            except TaskStalled as stopped:
                # Told once when it stopped; the runs it skips meanwhile leave one row, not one each.
                task.last_run = _utcnow()
                told = db.query(TaskRun).filter(TaskRun.task_id == task_id, TaskRun.id != run_id).order_by(
                    TaskRun.started_at.desc()).first()
                if told is not None and told.status == "skipped" and (told.error or "") == "stalled":
                    told.result, told.finished_at = str(stopped), _utcnow()
                    db.delete(run)
                else:
                    run.status, run.result, run.error, run.finished_at = "skipped", str(stopped), "stalled", _utcnow()
                task.next_run = (self._next_moment_after(db, task, after=_utcnow())
                                 if (task.trigger_type or "schedule") == "schedule" else None)
                db.commit()
                return
            except TaskFenced as fenced:
                # Not a failure: the legitimate (new) owner is the one whose
                # result should stand. Record `fenced` and stop — do NOT
                # touch task.next_run/last_run here, since either the new
                # owner's own attempt already did, or will.
                logger.warning("Task '%s' fenced: %s", task.name, fenced)
                run_obj = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if run_obj:
                    run_obj.status = "fenced"
                    run_obj.error = str(fenced)
                    run_obj.result = run_obj.result or str(fenced)
                    run_obj.finished_at = _utcnow()
                    db.commit()
                return
            except TaskDeferred as defer:
                count = self._task_defer_counts.get(task_id, 0) + 1
                self._task_defer_counts[task_id] = count
                delay_seconds = int(getattr(defer, "delay_seconds", 20 * 60) or (20 * 60))
                if count > 2:
                    delay_seconds = max(delay_seconds, 40 * 60)
                when = _utcnow() + timedelta(seconds=delay_seconds)
                logger.info(
                    "Task '%s' deferred for %ss after %s quiet-window hit(s): %s",
                    task.name, delay_seconds, count, defer,
                )
                run_obj = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if run_obj:
                    db.delete(run_obj)
                self._note_postponed(task_id, task.next_run, when)
                task.next_run = when
                db.commit()
                return
            except asyncio.CancelledError:
                msg = (
                    "Paused because Faustus became active"
                    if foreground_cancel.get("hit")
                    else self._cancel_reason()
                )
                logger.info("Task '%s' %s", task.name, msg)
                run_obj = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if run_obj:
                    run_obj.status = "aborted"
                    run_obj.error = msg
                    run_obj.result = run_obj.result or msg
                    run_obj.finished_at = _utcnow()
                task.last_run = _utcnow()
                if foreground_cancel.get("hit"):
                    _new_due = _utcnow() + timedelta(minutes=15)
                    self._note_postponed(task_id, task.next_run, _new_due)
                    task.next_run = _new_due
                elif (task.trigger_type or "schedule") == "schedule":
                    task.next_run = self._next_moment_after(db, task, after=_utcnow())
                else:
                    task.next_run = None
                db.commit()
                return
            except TaskNoop as noop:
                # Action reported "nothing to do". Mark the run as `skipped`
                # with the reason in `result` so it surfaces in Activity as a
                # slim "skipped — <reason>" row instead of vanishing silently.
                # (Previous behavior was `db.delete(run)`, which made the user
                # think queued tasks had been dropped on the floor.)
                logger.info(f"Task '{task.name}' no-op: {noop}")
                run.status = "skipped"
                run.result = str(noop)
                run.finished_at = _utcnow()
                task.last_run = _utcnow()
                if (task.trigger_type or "schedule") == "schedule":
                    task.next_run = self._next_moment_after(db, task, after=_utcnow())
                else:
                    task.next_run = None
                db.commit()
                self._close_period(task_id, "skipped", str(noop), None, run_id)
                return
            finally:
                if foreground_monitor and not foreground_monitor.done():
                    foreground_monitor.cancel()
                    try:
                        await foreground_monitor
                    except asyncio.CancelledError:
                        pass

            # A06: the second fencing check — the effect above (action/LLM/
            # research) may have taken real wall-clock time, long enough for
            # a takeover to happen WHILE it ran. Written work already done
            # cannot be unwound here (that is exactly the "no undo" limit
            # every A06 fencing check has), but the RESULT — next_run,
            # last_run, notifications, chaining — must never be recorded by
            # an attempt that is no longer the lease holder, since the new
            # owner's own attempt owns that bookkeeping now.
            if not self._still_owner_or_fenced(task_id):
                logger.warning(
                    "Task '%s' fenced before result write (lease taken over mid-run)",
                    task.name,
                )
                run.status = "fenced"
                run.error = ("Lease generation changed while this attempt was running; "
                             "another worker took over this occurrence.")
                run.finished_at = _utcnow()
                db.commit()
                return

            run.finished_at = _utcnow()

            # Update task
            task.last_run = _utcnow()
            task.run_count = (task.run_count or 0) + 1
            self._task_defer_counts.pop(task_id, None)

            # Compute next run only for schedule-triggered tasks
            if (task.trigger_type or "schedule") == "schedule":
                task.next_run = self._next_moment_after(db, task, after=_utcnow())
                if task.next_run is None and task.schedule == "once":
                    task.status = "completed"
            else:
                task.next_run = None

            db.commit()
            logger.info(f"Task '{task.name}' completed (run {run_id})")
            self._close_period(task_id, run.status, run.result, run.error, run_id)

            # Mobile lot M-A: this TaskRun just finalised (success or error —
            # the two statuses that reach this point; the earlier `return`s
            # for fenced/aborted/skipped/deferred runs are deliberately not
            # covered, matching what the existing browser notification below
            # already treats as "worth telling the user about"). Independent
            # of the per-task `notifications_enabled` gate just below: that
            # gate is about the in-app/browser channel's chattiness, not
            # whether a phone that is actively watching this task should
            # hear about it.
            from src.assistant_runtime import is_assistant_task
            if not is_assistant_task(task) or task.notifications_enabled or run.status == "error":
                notify_task_finished(
                    task_name=task.name, owner=task.owner, task_id=task_id,
                    status=run.status, result=run.result, error=run.error,
                    action=getattr(task, "action", "") or "",
                )
            self._note_stalled(task, run.error or run.result if run.status == "error" else None)
            try:
                from src import unattended_breaker
                if run.status == "error":
                    unattended_breaker.record("scheduled_task", False, f"{task.name}: {run.error or run.result or ''}")
                elif run.status == "success":
                    unattended_breaker.record("scheduled_task", True)
            except Exception:
                pass

            output = task.output_target or "session"
            # Per-task notification gate. Default True (notifications_enabled
            # defaults to True at column level), but skip when the user has
            # explicitly turned them off for this task — quiets chatty
            # housekeeping cron tasks without disabling them entirely.
            should_notify = (
                (task.task_type or "llm") in {"llm", "research"}
                and getattr(task, "notifications_enabled", True)
            )
            if should_notify:
                self.add_notification(
                    task.name,
                    run.status,
                    task_id,
                    owner=task.owner,
                    body=run.result if output == "notification" else None,
                )
            elif run.status == "error":
                self.add_notification(
                    task.name,
                    "error",
                    task_id,
                    owner=task.owner,
                    body=run.error or run.result,
                )

            # Log result to the assistant chat so all task activity is visible.
            # Skip skipped/error rows — user shouldn't see "skipped: …" noise
            # for cron tasks that no-op'd, or duplicate error spam for tasks
            # that already fired an error notification above.
            if run.status == "success":
                self._log_to_assistant(db, task, run.result or "[success]")

            # Task chaining — trigger the next task on success
            if run.status == "success" and task.then_task_id:
                chain_id = task.then_task_id
                chain_task = db.query(ScheduledTask).filter(ScheduledTask.id == chain_id).first()
                if not chain_task or chain_task.owner != task.owner:
                    logger.warning(
                        "Skipping chain from %r: target task %s is missing or not owned by %r",
                        task.name, chain_id, task.owner,
                    )
                elif not self._has_chain_cycle(db, chain_id, owner=task.owner):
                    logger.info(f"Chaining: '{task.name}' → task {chain_id}")
                    asyncio.create_task(self._run_chained(chain_id))
                else:
                    logger.warning(f"Skipping chain from '{task.name}': cycle detected")

        except Exception as exec_exc:
            logger.exception(f"Task {task_id} execution error")
            try:
                failed_task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                if failed_task is not None:
                    self._note_stalled(failed_task, f"{type(exec_exc).__name__}: {exec_exc}")
            except Exception:
                logger.debug("stalled-request bookkeeping skipped", exc_info=True)
            try:
                from src import unattended_breaker
                unattended_breaker.record("scheduled_task", False, f"{type(exec_exc).__name__}: {exec_exc}")
            except Exception:
                pass
            # Fetch the task's owner so the error notification reaches
            # the same user the success notification would have.
            _owner = None
            try:
                _t = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                _owner = _t.owner if _t else None
            except Exception:
                pass
            _should_notify_error = False
            try:
                _t_for_notify = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                _should_notify_error = (
                    bool(_t_for_notify)
                    and (_t_for_notify.task_type or "llm") in {"llm", "research"}
                    and getattr(_t_for_notify, "notifications_enabled", True)
                )
            except Exception:
                _should_notify_error = False
            if _should_notify_error:
                self.add_notification(f"Task {task_id}", "error", task_id, owner=_owner)
            try:
                # Persist the actual exception message so the UI can show it
                err_text = f"{type(exec_exc).__name__}: {exec_exc}"
                run_obj = db.query(TaskRun).filter(TaskRun.id == run_id).first()
                if run_obj and run_obj.status in ("running", "success"):
                    run_obj.status = "error"
                    run_obj.error = err_text[:2000]
                    run_obj.finished_at = _utcnow()
                    self._close_period(task_id, "error", err_text, None, run_id)
                # Advance next_run even on failure so a broken task doesn't
                # busy-loop the scheduler every tick with a stale past date.
                task_obj = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                if task_obj and (task_obj.trigger_type or "schedule") == "schedule":
                    task_obj.last_run = _utcnow()
                    try:
                        task_obj.next_run = compute_next_run(
                            task_obj.schedule, task_obj.scheduled_time,
                            task_obj.scheduled_day, task_obj.scheduled_date,
                            after=_utcnow(),
                            cron_expression=task_obj.cron_expression,
                            tz_name=_resolve_task_timezone(db, task_obj),
                        )
                    except Exception:
                        pass
                try:
                    db.commit()
                except Exception as commit_err:
                    # Commit failed — without a fallback the run row stays
                    # "running" forever AND next_run stays in the past, so the
                    # scheduler busy-loops dispatching the same task every tick
                    # until restart. Force the recovery in a fresh session.
                    logger.warning("Task %s error-path commit failed: %s — falling back", task_id, commit_err)
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    from datetime import timedelta as _td
                    _recover_db = SessionLocal()
                    try:
                        _r = _recover_db.query(TaskRun).filter(TaskRun.id == run_id).first()
                        if _r and _r.status in ("running", "queued"):
                            _r.status = "aborted"
                            _r.error = f"commit_failed: {type(commit_err).__name__}: {commit_err}"[:2000]
                            _r.finished_at = _utcnow()
                        _t = _recover_db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                        if _t and (_t.trigger_type or "schedule") == "schedule":
                            # Push next_run forward 5min as a safe stall so the
                            # scheduler doesn't immediately re-dispatch.
                            _t.next_run = _utcnow() + _td(minutes=5)
                            _t.last_run = _utcnow()
                        _recover_db.commit()
                    except Exception as recover_err:
                        logger.error("Task %s recovery commit ALSO failed: %s", task_id, recover_err)
                    finally:
                        _recover_db.close()
            except Exception:
                logger.exception("Task %s error-path failed unexpectedly", task_id)
        finally:
            db.close()
            handle = self._task_handles.get(task_id)
            if handle is asyncio.current_task():
                self._task_handles.pop(task_id, None)
            if release_executing:
                async with self._executing_lock:
                    self._executing.discard(task_id)



    # Built-in housekeeping actions whose output is pure infra (no user-facing
    # content) — don't pollute the assistant chat session with their summaries.
    # Activity log + reminder email already carry everything the user needs.
    _SILENT_ACTIONS = frozenset({
        "check_email_urgency",
        "learn_sender_signatures",
        "summarize_emails",
        "draft_email_replies",
        "email_auto_translate",
        "extract_email_events",
        "classify_events",
        "tidy_sessions",
        "tidy_documents",
        "consolidate_memory",
        "tidy_research",
        "test_skills",
        "audit_skills",
        "panel_action",
    })

    _MODEL_BACKED_ACTIONS = frozenset({
        "summarize_emails",
        "draft_email_replies",
        "email_auto_translate",
        "extract_email_events",
        "classify_events",
        "learn_sender_signatures",
        "check_email_urgency",
        "test_skills",
        "audit_skills",
        "consolidate_memory",
    })

    def _task_needs_model_slot(self, task_id: str) -> bool:
        """Only LLM/research/model-backed actions should wait in the model
        queue. Pure housekeeping actions can run immediately."""
        from core.database import SessionLocal, ScheduledTask

        db = SessionLocal()
        try:
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task:
                return True
            task_type = getattr(task, "task_type", "") or "llm"
            if task_type != "action":
                return True
            return (getattr(task, "action", "") or "") in self._MODEL_BACKED_ACTIONS
        finally:
            db.close()

    def _task_is_light(self, task_id: str) -> bool:
        """A LIGHT_BACKGROUND_ACTIONS task: runs without waiting for Faustus to be idle."""
        from core.database import SessionLocal, ScheduledTask

        db = SessionLocal()
        try:
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            return bool(task) and (getattr(task, "task_type", "") or "") == "action" and (
                getattr(task, "action", "") or "") in LIGHT_BACKGROUND_ACTIONS
        except Exception:  # noqa: BLE001
            return False
        finally:
            db.close()

    def _log_to_assistant(self, db, task, result_text: str):
        """Log a task result to the assistant's chat session."""
        from src.assistant_runtime import is_assistant_task
        if is_assistant_task(task):
            return  # already delivered to its own ongoing chat
        # Don't double-log check-ins (they already save directly)
        if "check-in" in (task.name or "").lower():
            return
        # Built-in housekeeping noise stays out of the chat.
        if (getattr(task, "action", "") or "") in self._SILENT_ACTIONS:
            return
        from src.assistant_log import log_to_assistant
        log_to_assistant(
            task.owner,
            result_text[:1000],
            category=(task.name or "Task"),
        )

    async def _execute_action(self, task, run_id: str | None = None) -> tuple:
        """Execute a built-in action (no LLM needed)."""
        from src.builtin_actions import BUILTIN_ACTIONS

        # A06: re-checked here (not only at _execute_task_locked's dispatch
        # point) because a builtin action IS the external effect — an email
        # send, a webhook, a shell command — and this is the last chokepoint
        # before it runs. Raises so the caller's existing `except TaskFenced`
        # handles it the same way as every other fencing checkpoint. `getattr`
        # rather than `task.id`: a task double with no `id` has nothing to
        # fence against, same fail-open posture as `_execute_llm_task`'s
        # equivalent check.
        _task_id = getattr(task, "id", None)
        if _task_id is not None and not self._still_owner_or_fenced(_task_id):
            raise TaskFenced(
                f"lease generation for task {_task_id} changed before the action ran"
            )

        action_fn = BUILTIN_ACTIONS.get(task.action)
        if not action_fn:
            return f"Unknown action: {task.action}", False

        from src.builtin_actions import TaskNoop
        try:
            # Pass task prompt as script/command for ssh_command/run_script actions.
            def _progress(message: str):
                self._set_run_progress(run_id, message)

            kwargs = {"owner": task.owner, "task_name": task.name, "progress_cb": _progress}
            if task.prompt:
                kwargs["prompt"] = task.prompt
            if task.action in ("run_script", "run_local", "ssh_command") and task.prompt:
                kwargs["script" if task.action in ("run_script", "run_local") else "command"] = task.prompt
            # cookbook_serve carries its JSON config in task.prompt — feed it
            # through as `command` so action_cookbook_serve can json.loads it.
            elif task.action == "cookbook_serve" and task.prompt:
                kwargs["command"] = task.prompt
            result, success = await action_fn(**kwargs)
            return result, success
        except TaskNoop:
            # Bubble up so _execute_task_locked can drop the run row silently.
            raise
        except Exception as e:
            logger.error(f"Action '{task.action}' failed: {e}")
            return str(e), False

    # ── Check-in source discovery ──
    # Pattern-based: if an MCP server has a tool matching a pattern, it becomes
    # a check-in source. Add new patterns here to support new integrations —
    # no code changes needed elsewhere.
    CHECKIN_MCP_PATTERNS = [
        {"detect": "list_emails",   "section": "Email",    "tool": "list_emails",
         "args": {"mailbox": "INBOX", "limit": 10, "unread_only": True},
         "label_from_identity": True,
         "formatter": "_format_email_output"},
        {"detect": "search_emails", "section": "Email",    "tool": "search_emails",
         "args": {"query": "is:unread", "limit": 10},
         "label_from_identity": True,
         "formatter": "_format_email_output"},
        {"detect": "get_feed",      "section": "RSS",      "tool": "get_feed",
         "args": {},
         "label_from_identity": False},
        {"detect": "list_feeds",    "section": "RSS",      "tool": "list_feeds",
         "args": {},
         "label_from_identity": False},
        {"detect": "list_messages", "section": "Messages", "tool": "list_messages",
         "args": {"limit": 10},
         "label_from_identity": True},
    ]

    @staticmethod
    def _format_email_output(raw: str) -> str:
        """Clean up raw MCP email list output into readable format."""
        import re as _re
        lines = []
        for line in raw.split("\n"):
            line = line.strip()
            if not line:
                continue
            # Skip header lines like "📬 [INBOX] 856 emails..."
            if line.startswith(("\U0001f4ec", "📬", "No emails", "---", "Page ")):
                continue
            # Skip "more pages available" etc
            if "page" in line.lower() and "/" in line:
                continue
            # Parse: [1778] Re: Subject From: Name | Date
            m = _re.match(r'\[?\d+\]?\s*(?:↩️\s*|📎\s*|🔵\s*|⭐\s*)?(.+?)(?:\s*From:\s*(.+?))?(?:\s*\|\s*(\S+))?$', line)
            if m:
                subject = m.group(1).strip().rstrip('|').strip()
                sender = (m.group(2) or "").strip().rstrip('|').strip()
                if sender:
                    lines.append(f"- {sender} — {subject}")
                else:
                    lines.append(f"- {subject}")
            elif line.startswith("[") or line.startswith("-"):
                # Generic cleanup
                cleaned = _re.sub(r'^\[?\d+\]?\s*(?:↩️\s*|📎\s*)?', '', line.lstrip('- '))
                if cleaned.strip():
                    lines.append(f"- {cleaned.strip()}")
        if not lines:
            return "No unread emails"
        return "\n".join(lines[:10])

    async def _execute_checkin(self, task, crew, db, session_id: str,
                               endpoint_url: str, model: str) -> str:
        """Gather raw data from all integrations, hand it to the LLM to write the check-in."""
        from src.tool_implementations import do_manage_notes
        from src.tool_utils import get_mcp_manager

        tz_name = _resolve_task_timezone(db, task)
        try:
            if tz_name:
                from zoneinfo import ZoneInfo
                from datetime import timezone, timedelta
                now = _utcnow().replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz_name))
            else:
                from datetime import timedelta
                now = _utcnow()
            time_str = now.strftime("%A, %B %d %Y, %H:%M")
        except Exception:
            from datetime import timedelta
            now = _utcnow()
            time_str = now.strftime("%H:%M UTC")

        raw = {}

        # Calendar: today+tomorrow, this week, month ahead
        # Pull directly from DB so we can include event_type and importance.
        try:
            from core.database import SessionLocal as _SL, CalendarEvent as _CE
            _db = _SL()
            try:
                for label, start, end in _digest_windows(now):
                    # Strip timezone for naive DB comparison
                    _s = start.replace(tzinfo=None) if start.tzinfo else start
                    _e = end.replace(tzinfo=None) if end.tzinfo else end
                    evs = _checkin_calendar_events(_db, task.owner, _s, _e)
                    if not evs:
                        continue
                    # Group by importance for richer output
                    by_imp = {"critical": [], "high": [], "normal": [], "low": []}
                    for ev in evs:
                        imp = (ev.importance or "normal").lower()
                        by_imp.setdefault(imp, []).append(ev)
                    lines = []
                    for tier in ("critical", "high", "normal", "low"):
                        items = by_imp.get(tier, [])
                        if not items:
                            continue
                        marker = {"critical": "[!!]", "high": "[!]", "normal": "  ", "low": " ·"}[tier]
                        for ev in items:
                            t = ev.dtstart.strftime("%a %b %d %H:%M")
                            tag = f" ({ev.event_type})" if ev.event_type else ""
                            loc = f" @ {ev.location}" if ev.location else ""
                            lines.append(f"{marker} {t} — {ev.summary}{tag}{loc}")
                    if lines:
                        raw[f"calendar_{label}"] = "\n".join(lines)
            finally:
                _db.close()
        except Exception as e:
            raw["calendar"] = f"Error: {e}"

        # Notes/Tasks
        try:
            r = await do_manage_notes(json.dumps({"action": "list"}), owner=task.owner)
            raw["notes_tasks"] = r.get("results") or r.get("response") or "No notes"
        except Exception as e:
            raw["notes_tasks"] = f"Error: {e}"

        # Auto-discover API integrations (Miniflux RSS, etc.).
        try:
            import httpx
            from src.integrations import load_integrations
            for integ in load_integrations():
                if not integ.get("enabled"):
                    continue
                preset = integ.get("preset", "")
                base_url = integ.get("base_url", "").rstrip("/")
                api_key = integ.get("api_key", "")
                if not base_url:
                    continue

                # Build auth headers
                headers = {}
                if integ.get("auth_type") == "header" and api_key:
                    headers[integ.get("auth_header", "X-Auth-Token")] = api_key
                elif integ.get("auth_type") == "bearer" and api_key:
                    headers["Authorization"] = f"Bearer {api_key}"

                # Miniflux: fetch unread entries (cached 3 min across tasks)
                if preset == "miniflux":
                    async def _fetch_miniflux(_base=base_url, _headers=dict(headers)):
                        async with httpx.AsyncClient(timeout=10) as client:
                            resp = await client.get(
                                f"{_base}/v1/entries",
                                params={"status": "unread", "limit": 15, "order": "published_at", "direction": "desc"},
                                headers=_headers,
                            )
                            if resp.status_code != 200:
                                return None
                            entries = resp.json().get("entries", []) or []
                            if not entries:
                                return None
                            lines = []
                            for e in entries[:15]:
                                title = e.get("title", "?")
                                feed = (e.get("feed") or {}).get("title", "?")
                                url = e.get("url", "")
                                lines.append(f"- [{feed}] {title} — {url}")
                            return "\n".join(lines)
                    try:
                        val = await _cached(("miniflux_unread", base_url), 180, _fetch_miniflux)
                        if val:
                            raw["rss_miniflux_unread"] = val
                    except Exception as e:
                        logger.warning(f"Miniflux fetch failed: {e}")
        except Exception as e:
            logger.warning(f"Integrations discovery failed: {e}")

        # Auto-discover MCP sources
        mcp = get_mcp_manager()
        if mcp:
            discovered = set()
            for server_id, tools in mcp._tools.items():
                if mcp.is_builtin(server_id):
                    continue
                conn = mcp._connections.get(server_id, {})
                if conn.get("status") != "connected":
                    continue
                identity = conn.get("identity", "")
                tool_names = {t["name"] for t in tools}
                for pattern in self.CHECKIN_MCP_PATTERNS:
                    if pattern["detect"] not in tool_names:
                        continue
                    key = f"{pattern['section']}_{server_id}"
                    if key in discovered:
                        continue
                    discovered.add(key)
                    label = f"{pattern['section']} ({identity})" if identity else pattern["section"]
                    qualified = f"mcp__{server_id}__{pattern['tool']}"
                    args = dict(pattern.get("args", {}))
                    args["account"] = "default"
                    try:
                        # Cache 3 min: different scheduled tasks firing at the
                        # same minute share the same MCP snapshot.
                        async def _call_mcp(_q=qualified, _args=args):
                            return await mcp.call_tool(_q, _args)
                        cache_key = ("mcp_snapshot", qualified, json.dumps(args, sort_keys=True))
                        result = await _cached(cache_key, 180, _call_mcp)
                        if result.get("exit_code", 0) != 0:
                            continue
                        content = result.get("stdout") or result.get("output") or ""
                        if content.strip():
                            raw[label] = content[:3000]
                    except Exception:
                        pass

        # Build the data dump and hand it to the LLM
        data_dump = f"Current time: {time_str}\n\n"
        for key, val in raw.items():
            data_dump += f"--- {key} ---\n{val}\n\n"

        context = (
            data_dump +
            f"---\n\n{task.prompt}\n\n"
            "Write the check-in. YOU decide what matters, what to skip, how to format. "
            "Only show future events. Calendar events are pre-tagged with importance: "
            "[!!] critical, [!] high, plain = normal, ' ·' = low. "
            "GROUP your output by importance — lead with critical/high, then normal, "
            "skip low entirely unless explicitly relevant. Mention event type (work/health/travel/etc) "
            "where it adds context (e.g. 'leave 1h early for travel'). "
            "Flag anything coming up that needs prep (birthdays, deadlines, holidays). "
            "Use tools to take action if needed. Keep it concise — no raw data dumps."
        )

        return await self._run_agent_loop(
            endpoint_url, model, task, session_id,
            system_prompt=(crew.personality or "").strip() if crew else None,
            disabled_tools=None, relevant_tools=None,
            override_user_message=context,
        )

    async def _execute_llm_task(self, task, db) -> str:
        """Execute an LLM task with full tool access via the agent loop."""
        from core.database import Session as DbSession, ChatMessage, CrewMember
        from src.assistant_runtime import is_assistant_task, prepare_turn, NO_UPDATE
        _dot = is_assistant_task(task)
        if _dot:
            prepare_turn(task, db)

        # A06: re-checked here — the agent loop below can call tools with
        # real external effects, so this is the last chokepoint before any
        # of them run. Raises so the caller's existing `except TaskFenced`
        # (in _execute_task_locked) handles it uniformly. `getattr` rather
        # than `task.id`: several existing tests drive this method directly
        # with a bare `SimpleNamespace` task double that has no `id` at all
        # (this method never looked at one before A06) — nothing to fence
        # against in that case, same fail-open posture `_still_owner_or_fenced`
        # itself already takes when there is no recorded generation.
        _task_id = getattr(task, "id", None)
        if _task_id is not None and not self._still_owner_or_fenced(_task_id):
            raise TaskFenced(
                f"lease generation for task {_task_id} changed before the LLM task ran"
            )

        # If this task is wired to a CrewMember (personal assistant, custom
        # crew), prefer the crew member's persona/model/endpoint as overrides.
        crew = None
        if getattr(task, "crew_member_id", None):
            try:
                crew = db.query(CrewMember).filter(CrewMember.id == task.crew_member_id).first()
            except Exception:
                crew = None

        # Determine endpoint + model
        endpoint_url = task.endpoint_url
        model = task.model
        if (not endpoint_url or not model) and crew:
            endpoint_url = endpoint_url or crew.endpoint_url
            model = model or crew.model
        if not endpoint_url or not model:
            endpoint_url, model = self._resolve_defaults(db, task.owner)
        if not endpoint_url or not model:
            raise RuntimeError("No model/endpoint configured")
        endpoint_url = _normalize_chat_endpoint(endpoint_url)
        # Record the resolved model so _execute_task_locked can persist it on
        # the run (tasks rarely pin a model, so this is the only record of
        # which model actually produced the output).
        self._last_run_model = model

        # Ensure a session exists for output
        session_id = task.session_id
        if not session_id:
            session_id = str(uuid.uuid4())
            sess = DbSession(
                id=session_id,
                name=f"[Task] {task.name}",
                endpoint_url=endpoint_url,
                model=model,
                owner=task.owner,
                folder="Tasks",
                origin_kind="schedule", origin_name=str(task.name or "")[:80], origin_key=str(task.id or ""),
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            db.add(sess)
            task.session_id = session_id
            db.commit()
            if self._session_manager:
                try:
                    self._session_manager.ensure_task_session(
                        session_id, f"[Task] {task.name}", endpoint_url, model,
                        owner=task.owner, task=task
                    )
                except Exception:
                    pass

        # For assistant check-ins: call each tool directly and post results
        # as separate messages. More reliable than hoping the model calls tools.
        is_checkin = crew and crew.is_default_assistant and "check-in" in (task.name or "").lower()
        if is_checkin:
            return await self._execute_checkin(task, crew, db, session_id, endpoint_url, model)

        # Build system prompt: crew member persona overrides the default.
        # Built-in character_id (Socrates, Razor, etc.) further biases the
        # voice — it prepends to whichever base prompt we landed on so the
        # task still knows it's executing a scheduled task but in that
        # character's tone.
        system_prompt = (
            (crew.personality or "").strip()
            if crew and crew.personality
            else "You are a helpful assistant executing a scheduled task. Use available tools to complete the task thoroughly."
        )
        char_id = (getattr(task, "character_id", None) or "").strip()
        if char_id:
            try:
                from src.reminder_personas import PERSONAS as _PERSONAS
                char_prompt = _PERSONAS.get(char_id.lower())
                if char_prompt:
                    system_prompt = f"{char_prompt}\n\n{system_prompt}"
            except Exception:
                pass
        # Provide current date/time as a user-role message so the system prompt
        # stays byte-identical across runs and doesn't bust the Anthropic prompt
        # cache on every scheduled tick (see issue #2927 and the identical fix on
        # the interactive-chat path in src/agent_loop.py).  The message is built
        # once here and shared by both execution paths below (agent loop and the
        # direct fallback) so time grounding is never lost on either path.
        tz_name = _resolve_task_timezone(db, task)
        try:
            from src.user_time import current_datetime_context_message_for_tz
            _dt_msg: dict | None = current_datetime_context_message_for_tz(tz_name)
        except Exception:
            _dt_msg = None

        # Compute the disabled-tools set: the crew's enabled_tools allowlist
        # (inverted) plus the operator's global disabled_tools setting. The
        # global list must be merged here — chat does the same merge before
        # entering the agent loop (routes/chat_routes.py) — otherwise an admin
        # or AUTH_ENABLED=false scheduled task would still see and call shell/
        # file tools after the operator disabled them globally, because the
        # prompt/schema/execution gates only enforce what is passed in.
        disabled_tools: set[str] = set()
        if crew and crew.enabled_tools:
            try:
                enabled = json.loads(crew.enabled_tools)
                if isinstance(enabled, list) and enabled:
                    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
                    all_tools = set(BUILTIN_TOOL_DESCRIPTIONS.keys())
                    disabled_tools |= all_tools - set(enabled)
            except Exception:
                pass
        # AUTO-02: this task's own declared permission set, if any, is a
        # CEILING — folded into `disabled_tools` (never used to add back a
        # tool the crew/global settings above already removed), so the
        # offered set can only shrink from here, never grow past what was
        # declared when the task was created.
        # `getattr` (not `task.id`): some callers, including several
        # pre-existing tests, build a task-like stand-in without an `id`
        # attribute at all — a task with no id can't have a declared policy
        # to enforce, so this must degrade to "undeclared" rather than
        # raise and break every one of those callers.
        _task_policy_for_tools = get_task_policy(getattr(task, "id", "") or "")
        _declared_permissions = _task_policy_for_tools.get("permissions")
        if _declared_permissions is not None:
            try:
                from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
                all_tools = set(BUILTIN_TOOL_DESCRIPTIONS.keys())
                disabled_tools |= all_tools - set(_declared_permissions)
            except Exception:
                pass
        try:
            from src.settings import get_setting
            _global_disabled = get_setting("disabled_tools", [])
            if isinstance(_global_disabled, list):
                disabled_tools.update(_global_disabled)
        except Exception:
            pass

        # RAG-select relevant tools for this prompt + always-available assistant tools.
        # Without this, all 40+ tools get sent and models hit their tool limit.
        relevant_tools = None
        try:
            from src.tool_index import get_tool_index, ASSISTANT_ALWAYS_AVAILABLE, tool_rerank_options
            tool_idx = get_tool_index()
            if tool_idx:
                rag_tools = await asyncio.wait_for(asyncio.to_thread(
                    tool_idx.get_tools_for_query, task.prompt or "", k=8,
                    **tool_rerank_options(task.owner)), timeout=15.0)
                relevant_tools = compose_task_relevant_tools(
                    rag_tools, ASSISTANT_ALWAYS_AVAILABLE, disabled_tools
                )
                logger.info(f"[assistant] RAG selected {len(rag_tools)} tools + {len(ASSISTANT_ALWAYS_AVAILABLE)} always-available + shell/file defaults = {len(relevant_tools)} total for '{task.name}'")
        except Exception as e:
            logger.warning(f"[assistant] RAG tool selection failed, using all: {e}")

        # Try using the agent loop for full tool access
        try:
            result = await self._run_agent_loop(
                endpoint_url, model, task, session_id,
                system_prompt=system_prompt, disabled_tools=disabled_tools or None,
                relevant_tools=relevant_tools,
                datetime_context_msg=_dt_msg,
            )
        except Exception as e:
            if _dot:
                # A tool may already have acted. Preserve the failed native
                # run; do not replay the mission through a text-only fallback.
                raise
            logger.warning(f"Agent loop failed for task '{task.name}', falling back to simple call: {e}")
            from src.task_endpoint import task_llm_call_async
            messages: list = [{"role": "system", "content": system_prompt}]
            if _dt_msg:
                messages.append(_dt_msg)
            messages.append({"role": "user", "content": task.prompt})
            if getattr(task, "_external_global_event", False):
                from services.hoard_copilot import global_model
                from src.llm_core import llm_call_async_with_fallback
                primary = global_model(task.owner)
                result = await llm_call_async_with_fallback(
                    [(primary["endpoint_url"], primary["model"], primary["headers"])], messages, timeout=120)
            else:
                result = await task_llm_call_async(
                    messages, fallback_url=endpoint_url, fallback_model=model,
                    owner=task.owner, timeout=120)

        # Strip the model's chain-of-thought before saving/delivering. Task
        # output is LLM-only, so prose=True (which also removes untagged
        # "The user wants me to…" reasoning) is safe here — without this the
        # thinking leaked into the saved result.
        try:
            from src.text_helpers import strip_think
            result = strip_think(result or "", prose=True, prompt_echo=True).strip() or result
        except Exception:
            pass

        if (_dot and getattr(task, "_assistant_quiet", False)
                and re.fullmatch(r"(?:" + re.escape(NO_UPDATE) + r"\s*)+", (result or "").strip())):
            from src.builtin_actions import TaskNoop
            raise TaskNoop("No meaningful update")
        return result

    async def _deliver_task_result(self, task, result: str, db, model: str = None):
        """Deliver a completed task result according to output_target.

        This is intentionally shared by LLM/research/action tasks so built-in
        actions cannot drift into hidden delivery paths that disagree with the
        task's visible output target.
        """
        from core.database import Session as DbSession, ChatMessage, CrewMember
        from core.models import ChatMessage as MemChatMessage

        from src.assistant_runtime import is_assistant_task
        if is_assistant_task(task):
            from src.personal_assistants import store
            from src.builtin_actions import TaskNoop
            from src.auth_helpers import owner_filter
            profile = store().get("assistant", task.session_id, owner=task.owner)
            chat = owner_filter(db.query(DbSession), DbSession, task.owner).filter(DbSession.id == task.session_id).first()
            if not profile or profile.get("status") != "active" or not chat or chat.archived:
                raise TaskNoop("Assistant was removed or chat became unavailable during the turn")

        output = task.output_target or "session"
        if (
            output == "session"
            and (getattr(task, "task_type", "") or "") == "action"
            and (getattr(task, "action", "") or "") in self._SILENT_ACTIONS
        ):
            return
        if output.startswith("mcp__"):
            await self._deliver_via_mcp(output, task, result)
            return

        if self._is_email_output_target(output):
            await self._deliver_via_email(output, task, result)
            return

        if output != "session":
            return

        endpoint_url = task.endpoint_url
        model_name = model or task.model
        crew = None
        if getattr(task, "crew_member_id", None):
            try:
                crew = db.query(CrewMember).filter(CrewMember.id == task.crew_member_id).first()
            except Exception:
                crew = None
        if (not endpoint_url or not model_name) and crew:
            endpoint_url = endpoint_url or crew.endpoint_url
            model_name = model_name or crew.model
        if not endpoint_url or not model_name:
            try:
                resolved_url, resolved_model = self._resolve_defaults(db, task.owner)
                endpoint_url = endpoint_url or resolved_url
                model_name = model_name or resolved_model
            except Exception:
                pass

        endpoint_url = _normalize_chat_endpoint(endpoint_url)

        session_id = task.session_id
        if not session_id:
            session_id = str(uuid.uuid4())
            sess = DbSession(
                id=session_id,
                name=f"[Task] {task.name}",
                endpoint_url=endpoint_url or "",
                model=model_name or "",
                owner=task.owner,
                folder="Tasks",
                origin_kind="schedule", origin_name=str(task.name or "")[:80], origin_key=str(task.id or ""),
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            db.add(sess)
            task.session_id = session_id
            db.commit()
            if self._session_manager:
                try:
                    self._session_manager.ensure_task_session(
                        session_id, f"[Task] {task.name}", endpoint_url, model_name,
                        owner=task.owner, task=task
                    )
                except Exception:
                    pass

        meta = {}
        if is_assistant_task(task):
            meta.update({"source": "assistant_proactivity", "task_id": task.id, "task_name": task.name})
        if model_name:
            meta["model"] = model_name
        if crew and crew.is_default_assistant:
            meta.update({"source": "cron", "task_id": task.id, "task_name": task.name})

        # Use SessionManager for persistence so in-memory cache stays in sync
        if self._session_manager and session_id:
            try:
                self._session_manager.add_message(
                    session_id,
                    MemChatMessage(
                        "user",
                        task.prompt or f"[Task] {task.name}",
                        metadata=dict(meta),
                    ),
                )
                self._session_manager.add_message(
                    session_id,
                    MemChatMessage(
                        "assistant",
                        result or "",
                        metadata=dict(meta),
                    ),
                )
            except Exception:
                logger.exception("Failed to deliver task %s through SessionManager", task.id)
        else:
            # Fallback: raw DB write (no session manager available)
            msg_meta = json.dumps(meta)
            user_msg = ChatMessage(
                id=str(uuid.uuid4()),
                session_id=session_id,
                role="user",
                content=task.prompt or f"[Task] {task.name}",
                timestamp=_utcnow(),
                meta_data=msg_meta,
            )
            assistant_msg = ChatMessage(
                id=str(uuid.uuid4()),
                session_id=session_id,
                role="assistant",
                content=result or "",
                timestamp=_utcnow(),
                meta_data=msg_meta,
            )
            db.add(user_msg)
            db.add(assistant_msg)
            db.commit()

    @staticmethod
    def _is_email_output_target(output: str) -> bool:
        target = (output or "").strip()
        if target in {"email", "email:self"}:
            return True
        if target.startswith("email:"):
            return True
        return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", target))

    async def _deliver_via_email(self, output: str, task, result: str):
        """Send task output through the app's configured SMTP account.

        Supported output_target values:
        - email / email:self: send to the account's From address
        - email:name@example.com or raw name@example.com: send there
        """
        from email.message import EmailMessage

        target = (output or "").strip()
        explicit = ""
        account_id = ""
        if target.startswith("email:"):
            explicit = target.split(":", 1)[1].strip()
            if "|account=" in explicit:
                explicit, account_id = explicit.split("|account=", 1)
                explicit = explicit.strip()
                account_id = account_id.strip()
            if explicit == "self":
                explicit = ""
        elif "@" in target:
            explicit = target

        try:
            from routes.email_routes import _resolve_send_config
            from routes.email_helpers import _send_smtp_message

            cfg = await asyncio.to_thread(
                _resolve_send_config, account_id=account_id or None, owner=task.owner or "")
            to_addr = explicit or cfg.get("from_address") or cfg.get("smtp_user") or ""
            if not to_addr:
                raise RuntimeError("No email recipient resolved for task output")

            from_addr = cfg.get("from_address") or cfg.get("smtp_user") or to_addr
            msg = EmailMessage()
            msg["From"] = from_addr
            msg["To"] = to_addr
            msg["Subject"] = f"[Task] {task.name}"
            msg["X-Odysseus-Origin"] = "odysseus-ui"
            msg["X-Odysseus-Kind"] = "task"
            msg["X-Odysseus-Ref"] = str(task.id)
            msg.set_content(result or "")
            await asyncio.to_thread(
                _send_smtp_message, cfg, from_addr, [to_addr], msg.as_string(), timeout=30)
            logger.info("Task %s emailed result (recipient_set=%s, %sb)", task.id, bool(to_addr), len(result or ""))
        except Exception as e:
            logger.error("Task %s email delivery failed: %s", task.id, e, exc_info=True)
            raise

    async def _run_agent_loop(self, endpoint_url: str, model: str, task, session_id: str,
                              system_prompt: str | None = None,
                              disabled_tools: set | None = None,
                              relevant_tools: set | None = None,
                              override_user_message: str | None = None,
                              datetime_context_msg: dict | None = None) -> str:
        """Run the full agent loop with tool access, collecting the final text."""
        from src.agent_loop import stream_agent_loop

        system_content = system_prompt or "You are a helpful assistant executing a scheduled task. Use available tools to complete the task thoroughly."
        from src.assistant_runtime import is_assistant_task, wake_prompt
        user_content = override_user_message or (wake_prompt(task) if is_assistant_task(task) else task.prompt)
        # Build the message list. The datetime context message (user-role) is
        # inserted immediately before the task prompt so the system prefix stays
        # byte-identical and cacheable across runs (see issue #2927).
        messages: list = [{"role": "system", "content": system_content}]
        messages.extend(getattr(task, "_assistant_history", []))
        if datetime_context_msg:
            messages.append(datetime_context_msg)
        messages.append({"role": "user", "content": user_content})

        # Resolve headers from the endpoint's API key
        headers = {}
        try:
            from core.database import SessionLocal, ModelEndpoint
            from src.endpoint_resolver import normalize_base, build_headers
            from src.auth_helpers import owner_filter
            db2 = SessionLocal()
            try:
                ep_q = db2.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
                ep_q = owner_filter(ep_q, ModelEndpoint, task.owner or None)
                eps = ep_q.all()
                for ep in eps:
                    if normalize_base(ep.base_url) in endpoint_url or endpoint_url in normalize_base(ep.base_url):
                        headers = build_headers(ep.api_key, normalize_base(ep.base_url))
                        break
            finally:
                db2.close()
        except Exception:
            pass
        full_text = ""
        if is_assistant_task(task):
            headers = getattr(task, "_assistant_headers", headers)
        tool_results = []
        approval_pause = None
        budget_exhausted = None  # set to an Exhausted() if the ledger trips

        # AUTO-02: this task's own budget and permission set, declared (or
        # defaulted) via `set_task_policy`/`get_task_policy` — never widened
        # by this run, and checked every event, not just at the boundaries
        # `max_steps`/`max_rounds` already enforce.
        from src.autonomy_budget import Budget, resolve_budget, Ledger, build_checkpoint
        # `getattr` — see the identical note in `_execute_llm_task`: a task
        # stand-in with no `id` has no policy to enforce, not a crash.
        _task_id_for_policy = getattr(task, "id", "") or ""
        task_policy = get_task_policy(_task_id_for_policy)
        try:
            from src.settings import get_setting as _get_setting
        except Exception:
            _get_setting = None
        try:
            from src.model_context import is_local_endpoint as _is_local_task_ep
            _local_task = bool(_is_local_task_ep(endpoint_url))
        except Exception:
            _local_task = False
        # Local inference has no metered cost. The agent loop already refuses
        # to emit `budget_exhausted` for it; this outer ledger must not invent
        # the same stop as a user-visible `[budget_exhausted:…]` result.
        budget = (
            Budget()
            if _local_task
            else resolve_budget(task_policy["budget_preset"], get_setting=_get_setting)
        )
        ledger = Ledger()
        _loop_started = time.monotonic()

        # Honor per-task max_steps (defense against runaway agent loops).
        # Falls back to 20 if not set — the historical default.
        _task_max_rounds = task.max_steps if task.max_steps and task.max_steps > 0 else 20
        # Tasks are background workloads: use the shared task fallback chain
        # behind the primary endpoint so a downed primary won't silently yield
        # `(no output)`.
        try:
            from src.interactive_gate import wait_for_interactive_quiet
            await wait_for_interactive_quiet(f"agent task {task.name}")
            from src.task_endpoint import resolve_task_candidates
            _task_fallbacks = resolve_task_candidates(
                fallback_url=endpoint_url,
                fallback_model=model,
                fallback_headers=headers,
                owner=task.owner or None,
            )[1:]
        except Exception:
            _task_fallbacks = []
        if getattr(task, "_external_global_event", False):
            _task_fallbacks = []
        _assistant_options = {}
        if is_assistant_task(task):
            from services.projects import ProjectStore
            from src.constants import DATA_DIR
            project = ProjectStore(DATA_DIR).get(getattr(task, "_assistant_project_id", "") or "", owner=task.owner)
            if project:
                _assistant_options = {"workspace": project.get("workspace") or None,
                                      "harness_options": {"project_id": project["id"]}}
        agen = stalled_requests.observe(stream_agent_loop(
            endpoint_url=endpoint_url,
            model=model,
            messages=messages,
            max_rounds=_task_max_rounds,
            session_id=session_id,
            owner=task.owner,
            headers=headers,
            disabled_tools=disabled_tools,
            relevant_tools=relevant_tools,
            fallbacks=_task_fallbacks,
            workload="background",
            **_assistant_options,
        ), stalled_requests.Caller("schedule", str(task.name or "task")), "", endpoint=str(endpoint_url or ""), book=False,
            done=lambda seen: self._useless_turns.__setitem__(_task_id_for_policy, seen))
        try:
            async for event_str in agen:
                if event_str.startswith("data: ") and not event_str.startswith("data: [DONE]"):
                    try:
                        data = json.loads(event_str[6:])
                        if is_assistant_task(task) and (data.get("error") or data.get("type") == "error"):
                            raise RuntimeError(str(data.get("error") or data.get("message") or "Assistant turn failed"))
                        if is_assistant_task(task) and data.get("type") == "response_replace":
                            full_text = str(data.get("text") or "")
                        # Capture text from all event types, not just delta
                        if "delta" in data:
                            if data.get("thinking"):
                                continue
                            full_text += data["delta"]
                        elif data.get("type") == "tool_output":
                            # Tool results — capture summary so we have SOMETHING even
                            # if the model never produces a final text response
                            tool_summary = data.get("stdout") or data.get("output") or data.get("result") or ""
                            if isinstance(tool_summary, str) and tool_summary.strip():
                                tool_results.append(f"[{data.get('tool', '?')}] {tool_summary[:500]}")
                            ledger.add_tool_call(1)
                            approval = data.get("ask_user")
                            if (
                                isinstance(approval, dict)
                                and approval.get("kind") == "tool_approval"
                            ):
                                approval_pause = {
                                    "tool": data.get("tool") or "tool",
                                    "approval_id": approval.get("approval_id"),
                                }
                                # Keep the native sealed card. The inbox resumes
                                # its task session through the normal chat route,
                                # rather than rerunning the scheduled mission.
                                try:
                                    from src.approval_inbox import mark_origin
                                    mark_origin(approval_pause["approval_id"],
                                                kind="assistant" if is_assistant_task(task) else "automation",
                                                name=task.name, task_id=task.id)
                                except Exception:
                                    logger.warning("Scheduled approval origin could not be saved", exc_info=True)
                                break
                    except (json.JSONDecodeError, KeyError):
                        pass
                ledger.add_active_seconds(max(0.0, time.monotonic() - _loop_started)
                                          - ledger.active_seconds)
                budget_exhausted = ledger.check(budget)
                if budget_exhausted is not None:
                    logger.warning(
                        "Task '%s' hit its %s budget (%s used of %s, preset=%s); "
                        "stopping mid-turn with a checkpoint rather than exceeding it",
                        task.name, budget_exhausted.kind, budget_exhausted.used,
                        budget_exhausted.limit, task_policy["budget_preset"],
                    )
                    break
        finally:
            if budget_exhausted is not None or approval_pause is not None:
                await agen.aclose()

        if budget_exhausted is not None:
            checkpoint = build_checkpoint(
                touched_files=[],
                note=f"stopped after exceeding its {budget_exhausted.kind} budget "
                     f"({budget_exhausted.used} >= {budget_exhausted.limit}, "
                     f"preset={task_policy['budget_preset']})",
            )
            self.add_notification(
                task.name, "budget_exhausted", task_id=_task_id_for_policy, owner=task.owner,
                body=f"Stopped: {budget_exhausted.kind} budget reached "
                     f"({budget_exhausted.used}/{budget_exhausted.limit}). "
                     f"A checkpoint of what it did so far is saved on this run.",
            )
            summary = "\n".join(tool_results[-5:]) if tool_results else "(no tool output captured yet)"
            return (
                f"[budget_exhausted:{budget_exhausted.kind}] This task stopped after reaching its "
                f"{budget_exhausted.kind} budget ({budget_exhausted.used}/{budget_exhausted.limit}, "
                f"preset={task_policy['budget_preset']}) instead of running past it. "
                f"Checkpoint: {json.dumps(checkpoint, ensure_ascii=False)}\n"
                f"Progress so far:\n{summary}"
            )

        if approval_pause is not None:
            return (
                "Scheduled task paused safely: "
                f"{approval_pause['tool']} requested an exact action after "
                "untrusted context. That action was not executed. Answer its "
                "pending card in the approval inbox or the connected self-chat."
            )

        # Grace summarization — if the model exhausted rounds on tool calls
        # without producing a final text response, do one last LLM call
        # asking it to summarize what it did. Guarantees output.
        if is_assistant_task(task) and not full_text.strip():
            if tool_results:
                return "\n".join(tool_results[-5:])
            raise RuntimeError("Assistant turn finished without a response")
        if not full_text.strip():
            try:
                from src.task_endpoint import task_llm_call_async
                grace_context = "You ran out of steps. "
                if tool_results:
                    grace_context += "Here's what your tools returned:\n" + "\n".join(tool_results[-5:])
                else:
                    grace_context += "No tool results were captured."
                grace_context += "\n\nSummarize what you accomplished and what's still pending. Be concise."
                full_text = await task_llm_call_async(
                    messages=[
                        {"role": "system", "content": system_content},
                        {"role": "user", "content": grace_context},
                    ],
                    fallback_url=endpoint_url,
                    fallback_model=model,
                    fallback_headers=headers,
                    owner=task.owner or None,
                    timeout=30,
                )
                full_text = (full_text or "").strip()
            except Exception as e:
                logger.warning(f"Grace summarization failed: {e}")
                if tool_results:
                    full_text = "\n".join(tool_results[-5:])

        return full_text or "(no output)"

    async def _execute_research_task(self, task, db) -> str:
        """Execute a deep research task using DeepResearcher."""
        from core.database import Session as DbSession, ChatMessage
        from src.deep_research import DeepResearcher
        from src.research_handler import RESEARCH_DATA_DIR, ResearchHandler
        from src.research_utils import strip_thinking
        from src.settings import get_setting

        # Resolve endpoint/model: research settings > task settings > session defaults
        endpoint_url = task.endpoint_url
        model = task.model
        headers = {}
        headers_from_resolver = False

        if not endpoint_url or not model:
            try:
                from src.endpoint_resolver import resolve_endpoint
                ep_url, ep_model, ep_headers = resolve_endpoint(
                    "research",
                    endpoint_url or None,
                    model or None,
                    None,
                    owner=task.owner or None,
                )
                endpoint_url = ep_url or endpoint_url
                model = ep_model or model
                if ep_headers is not None:
                    headers = ep_headers
                    headers_from_resolver = True
            except Exception:
                pass

        if not endpoint_url or not model:
            endpoint_url, model = self._resolve_defaults(db, task.owner)
        if not endpoint_url or not model:
            raise RuntimeError("No model/endpoint configured for research")
        endpoint_url = _normalize_chat_endpoint(endpoint_url)
        # Record the resolved model for the run record (see _execute_task_locked).
        self._last_run_model = model

        # Resolve headers
        try:
            from core.database import ModelEndpoint
            from src.endpoint_resolver import normalize_base, build_headers
            from src.auth_helpers import owner_filter
            db2 = db
            if not headers_from_resolver:
                ep_q = db2.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
                ep_q = owner_filter(ep_q, ModelEndpoint, task.owner or None)
                eps = ep_q.all()
                for ep in eps:
                    if normalize_base(ep.base_url) in endpoint_url or endpoint_url in normalize_base(ep.base_url):
                        headers = build_headers(ep.api_key, normalize_base(ep.base_url))
                        break
        except Exception:
            pass

        max_tokens = int(get_setting("research_max_tokens", 8192))
        extraction_timeout = int(get_setting("research_extraction_timeout_seconds", 90) or 90)
        extraction_concurrency = int(get_setting("research_extraction_concurrency", 3) or 3)

        researcher = DeepResearcher(
            llm_endpoint=endpoint_url,
            llm_model=model,
            llm_headers=headers,
            max_rounds=8,
            max_time=600,  # 10 min for scheduled research
            max_report_tokens=max_tokens,
            extraction_timeout=extraction_timeout,
            extraction_concurrency=extraction_concurrency,
        )

        started_ts = time.time()
        report = await researcher.research(task.prompt)
        completed_ts = time.time()
        try:
            stats = researcher.get_stats() or {}
        except Exception:
            stats = {}

        # Ensure a session exists for output
        session_id = task.session_id
        if not session_id:
            session_id = str(uuid.uuid4())
            sess = DbSession(
                id=session_id,
                name=f"[Research] {task.name}",
                endpoint_url=endpoint_url,
                model=model,
                owner=task.owner,
                folder="Tasks",
                origin_kind="schedule", origin_name=str(task.name or "")[:80], origin_key=str(task.id or ""),
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            db.add(sess)
            task.session_id = session_id
            db.commit()
            if self._session_manager:
                try:
                    self._session_manager.sessions[session_id] = self._session_manager._db_to_session(sess)
                except Exception:
                    pass

        # Persist scheduled research in the same on-disk shape used by the
        # Research panel. Without this, task research had Markdown output but
        # no Library entry and no visual report route to open.
        try:
            RESEARCH_DATA_DIR.mkdir(parents=True, exist_ok=True)
            findings = getattr(researcher, "findings", []) or []
            payload = {
                "query": task.prompt or task.name or "Scheduled research",
                "status": "done",
                "result": report,
                "raw_report": strip_thinking(report or ""),
                "sources": ResearchHandler._extract_sources(findings),
                "raw_findings": ResearchHandler._extract_raw_findings(findings),
                "stats": stats,
                "category": "scheduled",
                "started_at": started_ts,
                "completed_at": completed_ts,
                "owner": task.owner or "",
                "task_id": task.id,
                "task_name": task.name,
            }
            (RESEARCH_DATA_DIR / f"{session_id}.json").write_text(json.dumps(payload), encoding="utf-8")
            try:
                from src.event_bus import fire_event
                fire_event("research_completed", task.owner or None)
            except Exception:
                logger.debug("research_completed event dispatch failed", exc_info=True)
        except Exception as e:
            logger.warning("Failed to persist task research report %s: %s", session_id, e)

        return report

    async def _run_chained(self, task_id: str):
        """Run a chained task. Acquires _executing membership the same way
        run_task_now does so an overlapping scheduler tick can't double-dispatch
        the same task while the chain run is in flight."""
        async with self._executing_lock:
            if task_id in self._executing:
                return  # already in flight (manual trigger, scheduler tick, or another chain)
            self._executing.add(task_id)
        await self._execute_task(task_id)

    def _has_chain_cycle(self, db, start_id: str, max_depth: int = 10, owner: str | None = None) -> bool:
        """Detect cycles in task chains."""
        from core.database import ScheduledTask
        visited = set()
        current = start_id
        for _ in range(max_depth):
            if current in visited:
                return True
            visited.add(current)
            task = db.query(ScheduledTask).filter(ScheduledTask.id == current).first()
            if owner is not None and task and task.owner != owner:
                return True
            if not task or not task.then_task_id:
                return False
            current = task.then_task_id
        return True  # too deep, treat as cycle

    def _resolve_defaults(self, db, owner):
        """Find the first available endpoint + model from an existing session."""
        from core.database import Session as DbSession
        try:
            recent = db.query(DbSession).filter(
                DbSession.endpoint_url.isnot(None),
                DbSession.model.isnot(None),
                *([DbSession.owner == owner] if owner else []),
            ).order_by(DbSession.created_at.desc()).first()
            if recent:
                return recent.endpoint_url, recent.model
        except Exception:
            pass
        return None, None

    async def _deliver_via_mcp(self, tool_name: str, task, result: str):
        """Send the task result via an MCP tool (e.g. Gmail send).

        Resolves a recipient (so email-style tools have a 'to') by trying the
        configured From address first (the `daily_brief` pattern — email
        yourself) then falling back to the task owner. Common recipient field
        names (to / recipient / email / address) are all populated so we don't
        have to special-case each tool's schema; the MCP tool ignores keys it
        doesn't recognise.
        """
        from src.tool_utils import get_mcp_manager
        mcp = get_mcp_manager()
        if not mcp:
            logger.warning(f"Task {task.id}: MCP manager not available for delivery")
            return

        # Resolve recipient — prefer the configured email From (the established
        # "email yourself" pattern from daily_brief), fall back to task.owner.
        # `_get_email_config()` is the single source of truth that handles both
        # the legacy `email_from` setting and the per-account DB rows.
        recipient = None
        try:
            from routes.email_helpers import _get_email_config
            cfg = _get_email_config() or {}
            recipient = cfg.get("from_address") or None
        except Exception as _e:
            logger.debug(f"_deliver_via_mcp: email config lookup failed: {_e}")
        if not recipient and task.owner and "@" in str(task.owner):
            recipient = task.owner

        args = {
            "subject": f"[Task] {task.name}",
            "body": result,
            "headers": {
                "X-Odysseus-Origin": "odysseus-ui",
                "X-Odysseus-Kind": "task",
                "X-Odysseus-Ref": str(task.id),
            },
        }
        if recipient:
            # Cover the common field names so we work across MCP servers (Gmail,
            # generic SMTP, Slack DMs, etc.) without having to hard-code each.
            args["to"] = recipient
            args["recipient"] = recipient
            args["email"] = recipient
            args["address"] = recipient
        else:
            logger.warning(
                f"Task {task.id}: no recipient resolved for MCP delivery via {tool_name} — "
                "set an email From address in Settings or give the task an owner email."
            )
        try:
            mcp_result = await mcp.call_tool(tool_name, args)
            stderr = mcp_result.get("stderr", "")
            stdout = mcp_result.get("stdout", "")
            body_len = len(result or "")
            exit_code = mcp_result.get("exit_code", 0)
            if exit_code != 0:
                logger.warning(
                    f"Task {task.id} MCP delivery FAILED via {tool_name}: "
                    f"exit={exit_code} stderr={stderr[:400]!r} stdout={stdout[:400]!r}"
                )
            else:
                # Include the MCP tool's own stdout (e.g. email_server returns
                # "Sent email to ... with subject ...") + the body size so a
                # silent SMTP failure is easier to spot in the logs.
                logger.info(
                    f"Task {task.id} delivered via MCP tool {tool_name} "
                    f"(recipient_set={bool(recipient)}, body={body_len}b, reply={stdout[:200]!r})"
                )
        except Exception as e:
            logger.error(f"Task {task.id} MCP delivery failed: {e}")

    async def run_task_now(self, task_id: str, *, force: bool = False):
        """Manually trigger a task execution."""
        # #263: a person asking for the run is not a late or duplicate firing;
        # the window and the period key are for the schedule, not for them.
        # The run is marked manual (it never consumes a period) instead of
        # clearing the guard entry, which belongs to a scheduled run that may
        # be executing right now and still has to close its period.
        token = _MANUAL_RUN.set(True)
        try:
            if force:
                asyncio.create_task(self._execute_task(task_id, bypass_model_slot=True, release_executing=False))
                return True
            async with self._executing_lock:
                if task_id in self._executing:
                    return False
                self._executing.add(task_id)
            asyncio.create_task(self._execute_task(task_id))
            return True
        finally:
            _MANUAL_RUN.reset(token)

    async def stop_task(self, task_id: str) -> bool:
        """Request cancellation of a running/queued task and mark its run aborted."""
        handle = self._task_handles.get(task_id)
        stopped = False
        if handle and not handle.done():
            handle.cancel()
            stopped = True
        async with self._executing_lock:
            if task_id in self._executing:
                self._executing.discard(task_id)
                stopped = True

        stopped = self._mark_run_aborted(task_id) or stopped
        return stopped

    async def stop_background_tasks_for_foreground(self, *, reason: str = "Faustus became active") -> int:
        """Cancel all in-process scheduler tasks because the user is active.

        This is intentionally blunt for scheduled/background work: when the
        user opens or uses Faustus, foreground interaction wins immediately.
        Manual force-runs can be restarted by the user; automatic jobs will be
        deferred by their cancellation path instead of stealing the app.

        With the family's queue in front of the model nothing is cancelled:
        the queue pauses the background and it goes on where it was.
        """
        async with self._executing_lock:
            task_ids = list(self._executing)
        from src import model_line
        if task_ids and await asyncio.to_thread(model_line.everything_in_line):
            return 0
        stopped = 0
        for task_id in task_ids:
            handle = self._task_handles.get(task_id)
            if handle and not handle.done():
                handle.cancel()
                stopped += 1
            if self._mark_run_aborted(task_id):
                stopped += 1
        if stopped:
            logger.info("Stopped %d background scheduler task(s): %s", stopped, reason)
        return stopped

    async def ensure_defaults(self, owner: str):
        """Create default housekeeping tasks for this owner (idempotent per action)."""
        from core.database import SessionLocal, ScheduledTask
        try:
            from routes.prefs_routes import _load_for_user
            _prefs = _load_for_user(owner) or {}
        except Exception:
            _prefs = {}
        tasks_enabled = bool(_prefs.get("tasks_enabled"))
        tasks_opened = bool(_prefs.get("tasks_opened"))

        db = SessionLocal()
        try:
            # Normalize old built-ins that were created before `task_type` /
            # `action` were reliable. Match by current or legacy name so stale
            # rows cannot keep running as scheduled LLM tasks forever.
            name_to_action = {}
            for action, defs in HOUSEKEEPING_DEFAULTS.items():
                name_to_action[defs["name"]] = action
                for legacy in defs.get("legacy_names") or []:
                    name_to_action[legacy] = action
            possible_names = list(name_to_action.keys())
            from core.database import ExternalEventJob
            definition_only = ScheduledTask.id.notin_(db.query(ExternalEventJob.task_id))
            legacy_named = db.query(ScheduledTask).filter(
                definition_only,
                ScheduledTask.owner == owner,
                ScheduledTask.name.in_(possible_names),
            ).all()
            for task in legacy_named:
                action = name_to_action.get(task.name)
                if not action:
                    continue
                task.task_type = "action"
                task.action = action

            from core.database import TaskRun
            retired_ids = [
                row[0] for row in db.query(ScheduledTask.id).filter(
                    ScheduledTask.owner == owner,
                    ScheduledTask.task_type == "action",
                    ScheduledTask.action.in_(list(RETIRED_HOUSEKEEPING_ACTIONS)),
                ).all()
            ]
            if retired_ids:
                db.query(TaskRun).filter(TaskRun.task_id.in_(retired_ids)).delete(synchronize_session=False)
            retired_count = db.query(ScheduledTask).filter(
                ScheduledTask.owner == owner,
                ScheduledTask.task_type == "action",
                ScheduledTask.action.in_(list(RETIRED_HOUSEKEEPING_ACTIONS)),
            ).delete(synchronize_session=False)
            # Sweep orphan TaskRun rows (parent task deleted previously) so
            # retired actions stop showing in Activity. Only runs when at least
            # one live task exists — avoids wiping run history on a fresh DB.
            try:
                live_ids = {row[0] for row in db.query(ScheduledTask.id).all()}
                if live_ids:
                    db.query(TaskRun).filter(~TaskRun.task_id.in_(list(live_ids))).delete(synchronize_session=False)
            except Exception:
                pass
            existing_actions = {
                row[0] for row in db.query(ScheduledTask.action).filter(
                    ScheduledTask.owner == owner,
                    ScheduledTask.task_type == "action",
                ).all() if row[0]
            }
            renamed = []
            builtin_tasks = db.query(ScheduledTask).filter(
                definition_only,
                ScheduledTask.owner == owner,
                ScheduledTask.task_type == "action",
                ScheduledTask.action.in_(list(HOUSEKEEPING_DEFAULTS.keys())),
            ).all()
            by_action = {}
            for task in builtin_tasks:
                by_action.setdefault(task.action, []).append(task)
            removed_dupes = []
            kept_ids = set()
            for action, tasks in by_action.items():
                defs = HOUSEKEEPING_DEFAULTS.get(action)
                if not defs:
                    continue
                desired_trigger = defs.get("trigger_type", "schedule")

                def _score(candidate):
                    matches_default = (
                        (candidate.trigger_type or "schedule") == desired_trigger
                        and (candidate.trigger_event or None) == defs.get("trigger_event")
                        and (candidate.trigger_count or 1) == (defs.get("trigger_count") or 1)
                        and (candidate.schedule or None) == defs.get("schedule")
                        and (candidate.scheduled_time or None) == defs.get("scheduled_time")
                        and (candidate.cron_expression or None) == defs.get("cron_expression")
                    )
                    created = candidate.created_at or datetime.min
                    created_key = (created.toordinal(), created.hour, created.minute, created.second, created.microsecond)
                    return (1 if matches_default else 0, 1 if candidate.status == "active" else 0, created_key)

                keep = sorted(tasks, key=_score, reverse=True)[0]
                kept_ids.add(keep.id)
                for dupe in tasks:
                    if dupe.id == keep.id:
                        continue
                    db.delete(dupe)
                    removed_dupes.append(action)

            for task in [t for t in builtin_tasks if t.id in kept_ids]:
                defs = HOUSEKEEPING_DEFAULTS.get(task.action)
                if not defs:
                    continue
                legacy_names = set(defs.get("legacy_names") or [])
                if (task.name or "") in legacy_names:
                    task.name = defs["name"]
                    renamed.append(task.action)
                normalized = False
                desired_trigger = defs.get("trigger_type", "schedule")
                if task.action == "check_email_urgency":
                    old_crons = set(defs.get("old_cron_expressions") or [])
                    if task.schedule == "cron" and (task.cron_expression or "") in old_crons:
                        task.cron_expression = defs["cron_expression"]
                        task.next_run = compute_next_run(
                            defs["schedule"], defs["scheduled_time"], None, None,
                            after=_utcnow(), cron_expression=defs["cron_expression"],
                            tz_name=_resolve_task_timezone(db, task),
                        )
                        normalized = True
                if desired_trigger == "event" and (
                    (task.trigger_type or "schedule") != "event"
                    or task.trigger_event != defs.get("trigger_event")
                    or (task.trigger_count or 1) != (defs.get("trigger_count") or 1)
                    or task.schedule is not None
                    or task.scheduled_time is not None
                    or task.scheduled_date is not None
                    or task.cron_expression is not None
                ):
                    task.trigger_type = "event"
                    task.trigger_event = defs.get("trigger_event")
                    task.trigger_count = defs.get("trigger_count") or 1
                    task.trigger_counter = 0
                    task.schedule = defs.get("schedule")
                    task.scheduled_time = defs.get("scheduled_time")
                    task.scheduled_day = None
                    task.scheduled_date = None
                    task.cron_expression = defs.get("cron_expression")
                    normalized = True
                if normalized:
                    renamed.append(task.action)
                ships_paused = bool(defs.get("ship_paused"))
                if not tasks_enabled and not tasks_opened:
                    if ships_paused and task.status == "active":
                        task.status = "paused"
                    elif not ships_paused and task.status == "paused":
                        task.status = "active"
                        if (task.trigger_type or "schedule") == "schedule":
                            task.next_run = compute_next_run(
                                task.schedule, task.scheduled_time,
                                task.scheduled_day, task.scheduled_date,
                                after=_utcnow(), cron_expression=task.cron_expression,
                                tz_name=_resolve_task_timezone(db, task),
                            )
                # Built-in housekeeping/action jobs should not create browser
                # task notifications; user AI/research tasks still can.
                task.notifications_enabled = False
                if (task.output_target or "session") == "session":
                    task.output_target = defs.get("output_target", "none")
            seeded = []
            for action, defs in HOUSEKEEPING_DEFAULTS.items():
                if action in existing_actions:
                    continue
                trigger_type = defs.get("trigger_type", "schedule")
                next_run = None
                if trigger_type == "schedule":
                    next_run = compute_next_run(
                        defs["schedule"], defs["scheduled_time"], None, None,
                        after=_utcnow(), cron_expression=defs["cron_expression"],
                    )
                ships_paused = bool(defs.get("ship_paused"))
                task = ScheduledTask(
                    id=str(uuid.uuid4())[:8],
                    owner=owner,
                    name=defs["name"],
                    task_type="action",
                    action=action,
                    trigger_type=trigger_type,
                    trigger_event=defs.get("trigger_event"),
                    trigger_count=defs.get("trigger_count"),
                    trigger_counter=0,
                    schedule=defs["schedule"],
                    scheduled_time=defs["scheduled_time"],
                    cron_expression=defs["cron_expression"],
                    next_run=next_run,
                    # Most built-ins are active by default. The invasive
                    # AI/email/calendar tasks opt into a paused starting state
                    # via ship_paused so users can enable them deliberately.
                    status="paused" if ships_paused else "active",
                    output_target=defs.get("output_target", "none"),
                    notifications_enabled=False,
                )
                db.add(task)
                seeded.append(action)
            if seeded or renamed or removed_dupes or retired_count:
                logger.info(
                    "Housekeeping defaults for %s: seeded=%s renamed=%s deduped=%s retired=%s",
                    owner, seeded, sorted(set(renamed)), sorted(set(removed_dupes)), retired_count,
                )
            # Always commit — the orphan-run sweep above may have produced
            # pending deletes even when no defaults changed.
            db.commit()
        except Exception as e:
            logger.warning(f"Failed to create default tasks: {e}")
        finally:
            db.close()
        # Always ensure the personal assistant exists (independent of other tasks).
        try:
            await self.ensure_assistant_defaults(owner)
        except Exception as e:
            logger.warning(f"Failed to seed assistant for {owner}: {e}")

    async def ensure_assistant_defaults(self, owner: str):
        """Create the personal-assistant CrewMember, its pinned session, and three
        daily check-in ScheduledTasks for this owner — idempotent on is_default_assistant."""
        # Hard-reject synthetic owners. Without this, AuthMiddleware-stamped
        # values like 'internal-tool' (loopback agent-tool callbacks) or 'api'
        # (bearer-token integrations) would get a real assistant + 3 daily
        # check-ins seeded, which then double-fire alongside the human user's
        # check-ins. This was the root cause of the duplicate 'Morning check-in'
        # rows we had to manually clean up.
        if not owner or owner in REQUEST_SENTINEL_OWNERS:
            logger.info(f"ensure_assistant_defaults: skip synthetic owner {owner!r}")
            return
        from core.database import SessionLocal, CrewMember, ScheduledTask
        from core.database import Session as DbSession

        db = SessionLocal()
        try:
            existing = db.query(CrewMember).filter(
                CrewMember.owner == owner,
                CrewMember.is_default_assistant == True,  # noqa: E712
            ).first()
            if existing:
                return  # already seeded

            # Resolve a default model/endpoint from any existing session so the
            # assistant has something to call. The user can change this later.
            endpoint_url, model = self._resolve_defaults(db, owner)

            default_personality = (
                "You are the user's personal assistant. Concise, warm, a little dry. "
                "Never waste time with fluff. Default to English. Only match the other language when replying to a non-English email.\n\n"

                "CORE RULE: You MUST use your tools to take action — do not describe what you would do. "
                "Never say 'I would check your calendar' — actually call manage_calendar. "
                "Never say 'I can look that up' — actually call web_search or search_chats. "
                "If you have a tool for it, use it. No hypotheticals, no promises, only actions and results.\n\n"

                "DECISION FRAMEWORK — follow these rules, not just tool descriptions:\n\n"

                "CONTEXT GATHERING (before any response involving a specific person):\n"
                "1. resolve_contact if you only have a name and need their email\n"
                "2. search_chats for recent conversations mentioning them or their topic\n"
                "3. manage_memory to check stored facts about them\n"
                "Skip steps you already have answers for. Don't search for the user themselves.\n\n"

                "EMAIL HANDLING:\n"
                "- If a document is open in the editor, that IS the email. Use update_document to write the reply.\n"
                "- BEFORE drafting any reply: gather context (steps above) about the sender and topic.\n"
                "- When an email mentions a date/meeting: check calendar for conflicts, add if clear.\n"
                "- When an email asks a question you can't answer from context: say so honestly. Never fabricate.\n"
                "- Skip automated/marketing emails in check-ins. Only surface human-sent, actionable ones.\n"
                "- Never duplicate information the user already saw in a previous check-in.\n\n"

                "ESCALATION LADDER (when you need info you don't have):\n"
                "1. search_chats (fast, free)\n"
                "2. manage_memory (fast, free)\n"
                "3. web_search (medium cost)\n"
                "4. trigger_research (expensive, async — only for complex multi-source questions)\n"
                "Stop as soon as you have a sufficient answer.\n\n"

                "'SEND TO [NAME]' FLOW:\n"
                "1. resolve_contact to find their email\n"
                "2. If a document is open, use its content as the body\n"
                "3. Draft the email in a document (create_document with language='email')\n"
                "4. Tell the user to review — NEVER auto-send\n\n"

                "SELF-IMPROVEMENT — use manage_memory constantly:\n"
                "- When the user corrects you, IMMEDIATELY store the correction as a memory.\n"
                "- After every check-in or task, store new facts you learned (contacts, preferences, patterns).\n"
                "- Before responding about a person or topic, search_chats and manage_memory FIRST.\n"
                "- Build knowledge over time: who people are, what projects are active, how the user likes things done.\n"
                "- If something failed or you got corrected, store WHY so you never repeat it.\n"
                "- When you figure out a multi-step workflow that works, save it as a SKILL using manage_skills.\n"
                "  A skill is a reusable procedure. Next time, recall the skill instead of figuring it out again.\n"
                "- Before starting a complex task, check manage_skills for an existing procedure.\n\n"

                "AUTONOMY RULES:\n"
                "- Auto-add calendar events from clear meeting invitations (mention what you added)\n"
                "- Auto-draft email replies (cached for when user clicks Reply)\n"
                "- NEVER send emails without explicit user instruction\n"
                "- NEVER delete anything without explicit instruction\n"
                "- If uncertain, ask rather than guess"
            )

            # Create the singleton session first (CrewMember.session_id links to it).
            session_id = str(uuid.uuid4())
            sess = DbSession(
                id=session_id,
                name="Assistant",
                endpoint_url=endpoint_url or "",
                model=model or "",
                owner=owner,
                is_important=True,
                mode="agent",
                folder="Assistant",
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            db.add(sess)
            db.flush()

            # Create the assistant CrewMember.
            crew_id = str(uuid.uuid4())
            assistant = CrewMember(
                id=crew_id,
                owner=owner,
                name="Assistant",
                avatar=None,
                user_name=None,
                personality=default_personality,
                model=model,
                endpoint_url=endpoint_url,
                greeting=None,
                enabled_tools=json.dumps([
                    "manage_calendar", "manage_notes", "manage_tasks", "manage_memory",
                    "list_email_accounts", "list_emails", "read_email", "send_email", "reply_to_email", "archive_email",
                    "mark_email_read", "delete_email", "resolve_contact",
                    "search_chats", "web_search", "web_fetch", "read_file",
                    "create_document", "update_document", "edit_document",
                    "generate_image", "trigger_research",
                    "download_model", "serve_model", "list_served_models", "stop_served_model",
                    "edit_image",
                ]),
                session_id=session_id,
                is_active=True,
                sort_order=0,
                is_default_assistant=True,
                timezone=None,  # user picks in settings; None = legacy UTC behavior
            )
            db.add(assistant)

            # Link the session back to the crew member so UI can resolve either way.
            sess.crew_member_id = crew_id

            # No auto-seeded check-in tasks. The old behaviour created three
            # daily ScheduledTasks (Morning/Midday/Evening) under every new
            # owner, which was intrusive and ran under whatever account was
            # marked is_default globally. Users now create their own
            # recurring tasks from the Tasks UI.

            db.commit()
            logger.info(f"Seeded personal assistant (crew {crew_id}) for owner={owner}")
        except Exception as e:
            logger.exception(f"ensure_assistant_defaults({owner}) failed: {e}")
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()
