"""Detached agent-run manager.

Keeps an agent/chat stream running server-side after the SSE client disconnects
(tab close, navigate away, refresh). The streaming generator is drained by a
background asyncio task into a per-session replay buffer; SSE clients SUBSCRIBE
to that buffer (replay everything so far, then live). Closing the SSE only drops
the subscriber — the drain task keeps going.

The wrapped generator already persists the assistant message to the session on
completion, so reopening the session shows the finished result even if nobody
was connected when it finished. Reconnecting mid-run replays the buffer + streams
live (pick up where it is).

Durability
----------
* In memory while the server process runs (tab close / navigation / refresh).
* On disk as a replay log (one exclusive JSONL per run in DATA_DIR/runs) so a run that the
  process took down with it (restart, crash) is not lost: at the next startup
  `recover_interrupted_runs()` turns every log that never reached a terminal
  status into a saved, clearly-marked partial assistant message ("interrupted
  by a restart") and flags the chat in the sidebar. The generation itself
  cannot be resumed — the model state is gone — but nothing the run produced
  disappears, and the user can press Continue.

Queue
-----
Runs may carry a *lane* ("local" for a local GPU endpoint). A lane admits
`limit` concurrent runs (setting `agent_queue_local_concurrency`, default 1 —
one GPU, one generation); the rest wait FIFO with a live `queue_status`
event (position) so several requests can be fired off and the GPU works
through them one by one, each chat notifying when it is done. Stop works on a
queued run too (it leaves the queue).
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
import weakref
from bisect import bisect_right
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from src import agent_loop_state, api_version

logger = logging.getLogger(__name__)


def _setting(key: str, default: Any) -> Any:
    try:
        from src.settings import get_setting
        return get_setting(key, default)
    except Exception:
        return default


# ---------------------------------------------------------------------------
# OBS-02: the eight phases a turn can honestly be in, in the order they occur.
# ---------------------------------------------------------------------------
#
# Every module that has ever reported a run's phase invented its own words
# for it (this module: starting/queued/waiting_model/tool/thinking/writing/
# research/awaiting_user/finishing; src/vram_admission.py's admission gate:
# vram_blocked/unloading_model/warning; src/research_handler.py's model
# readiness: loading_model/probing). None of those get deleted or renamed —
# a client reading `phase` today keeps reading exactly the same values
# (COMUN rule 3) — but nothing outside this module could ask "is this run
# queued, loading, generating, or waiting on a human" without knowing every
# subsystem's private vocabulary. `phase_canonical` is that one answer,
# `phase_raw` is the ad hoc value it was computed from (nothing lost), and
# `CANONICAL_PHASES` is the closed set `phase_canonical` is ever one of.
CANONICAL_PHASES = (
    "queued", "admission", "loading_model", "prefill",
    "generating", "tool", "verifying", "waiting_human",
)

#: ad hoc phase string (this module's own, or one an upstream module's
#: progress payload carries) -> canonical bucket. Unmapped values leave the
#: previous canonical bucket in place (see `_canonical_phase`) rather than
#: guessing -- a phase word nothing has classified yet is not evidence the
#: run moved to a different stage of the turn.
_PHASE_CANON: Dict[str, str] = {
    # This module's own vocabulary (_set_phase / _observe_activity).
    "starting": "admission",
    "queued": "queued",
    "waiting_model": "prefill",
    "thinking": "generating",
    "writing": "generating",
    "tool": "tool",
    "research": "tool",
    "awaiting_user": "waiting_human",
    "finishing": "generating",
    # src/vram_admission.py's admission-gate phases (`vram_admission` SSE
    # events, routes/chat_routes.py::_vram_admission_events).
    "vram_blocked": "admission",
    "unloading_model": "loading_model",
    # src/research_handler.py's model-readiness phases (`research_progress`
    # SSE events, when the payload carries its own `phase`).
    "loading_model": "loading_model",
    "probing": "loading_model",
    # This module's own word for genuine post-tool verification work (see
    # `_HARNESS_VERIFICATION_STATUSES` / `_observe_activity`'s `harness_check`
    # branch below) — self-mapped, same pattern as "tool": "tool" above.
    "verifying": "verifying",
}

#: `harness_check` (src/agent_loop.py's reliability harness) statuses that
#: are actual verification work — static analysis, a test run, an
#: independent reviewer model, or a claims check — as opposed to a status
#: that is really "make the model continue" (checkpoint/auto_continue/
#: think_cutoff/rejected/empty_round/unknown_tool/required_action/
#: target_substituted). Only these move the phase; everything else leaves
#: it exactly where it was — a harness nudge is not evidence the turn moved
#: to a new stage, and treating it as one would be exactly the kind of
#: invented signal OBS-02 exists to stop.
_HARNESS_VERIFICATION_STATUSES = frozenset({
    "static_analysis", "syntax_error", "tests_running", "tests_failed",
    "review_running", "review_issues", "verified", "unverified",
})


def _canonical_phase(raw_phase: str, previous: str = "admission") -> str:
    """The canonical bucket for an ad hoc phase string, or `previous`
    (sticky) when nothing has classified this word yet. Never raises, never
    invents a bucket a mapping entry did not vouch for."""
    return _PHASE_CANON.get(str(raw_phase or ""), previous)


def _outcome_of(status: str) -> Optional[str]:
    """The four-value outcome (src/tool_outcome.py) of a run status: a run the
    user stopped is `cancelled`, not an error. None while the setting is off
    (so nothing new is written and nothing counts differently) and None while
    the run is still going — an unfinished run has no outcome yet."""
    if str(status or "").strip().lower() in ("", "running", "queued", "pending"):
        return None
    try:
        from src import tool_outcome
        if not tool_outcome.enabled():
            return None
        return tool_outcome.classify_status(status).value
    except Exception:  # noqa: BLE001 - bookkeeping, never load-bearing
        return None


class _Run:
    __slots__ = ("buffer", "buffer_sequences", "subscribers", "status", "task", "evict_task",
                 "run_id", "last_key",
                 "lane", "queued_position", "log", "started_at", "label",
                 "phase", "phase_since", "last_event_at", "round", "tool", "detail", "loop",
                 # Since when the turn waits for a model that is not there, or
                 # for its place in the model's queue; None while it works.
                 "waiting_since",
                 "model", "endpoint_url",
                 # OBS-02: canonical phase vocabulary, additive to `phase`
                 # (see the CANONICAL_PHASES block above) -- phase_raw is
                 # ALWAYS the exact ad hoc word a module used, never lost.
                 "phase_raw", "phase_canonical",
                 # OBS-02: a completion percentage, but ONLY when a real
                 # total is known (todowrite's done/total count today --
                 # see `_observe_activity`'s "progress_update" branch). None
                 # means exactly that: no measurable total, so nothing is
                 # shown rather than a number invented from elapsed time.
                 "percent",
                 # UX-04: pause/steer/queue for the MAIN session turn (the
                 # subagent equivalents are src/agent_tools/subagent_tools.py's
                 # own _WORKER_RUNS — deliberately separate stores, same shape).
                 # `pause_requested` is consumed once by stream_agent_loop's
                 # `pending_pause` at the next safe point. `steer_queue` is
                 # drained the same way via `pending_user_messages` and applied
                 # to the CURRENT turn. `send_after_queue` is NOT applied to the
                 # live turn; it is delivered as a new chat turn once this one
                 # ends (drained by the route layer via take_send_after).
                 "pause_requested", "steer_queue", "send_after_queue",
                 # H19: receipt ids of the queued steers, in queue order
                 # (src/steering_journal.py); entries stay plain dicts.
                 "steer_receipts",
                 # BUG-STOP-01: an explicit, polled cancellation flag,
                 # independent of asyncio task cancellation. `stop()` sets
                 # this to a reason string (never cleared) at the same
                 # moment it calls `task.cancel()`, so the round loop can
                 # check it directly at every safe point instead of relying
                 # solely on a CancelledError actually being delivered and
                 # propagated through however many nested try/except layers
                 # a real turn's tool execution goes through. Authoritative:
                 # once set, it is never reset for this run.
                 "cancel_requested",
                 # The terminal `cancelled` frame went out (once per run).
                 "cancel_published")

    @property
    def outcome(self) -> Optional[str]:
        return _outcome_of(self.status)

    def __init__(self, lane: Optional[str] = None, label: str = "") -> None:
        self.buffer: list = []          # ordered SSE event strings (replay log)
        self.buffer_sequences: list[int] = []  # wire sequences by replay slot
        self.subscribers: set = set()   # one bounded wake queue per connected client
        self.status: str = "running"    # running | done | error | stopped
        self.task: Optional[asyncio.Task] = None
        self.evict_task: Optional[asyncio.Task] = None
        # Stable across every subscription/replay of this exact detached run.
        # The browser uses it to make local cost accounting replay-idempotent.
        self.run_id: str = uuid.uuid4().hex
        self.last_key: Optional[str] = None   # compaction key of buffer[-1] (see _compact_key)
        self.lane: Optional[str] = lane
        self.queued_position: int = 0         # >0 while waiting for the lane
        self.log: Optional["_RunLog"] = None
        self.started_at: float = time.time()
        self.label: str = label
        # A compact, owner-filtered account of what the detached task is doing.
        # The replay buffer has the evidence, but making every sidebar parse a
        # potentially huge token stream just to distinguish prefill from a
        # running tool would be wasteful and brittle.
        self.phase: str = "starting"
        self.phase_since: float = self.started_at
        self.last_event_at: float = self.started_at
        self.round: int = 1
        self.tool: Optional[str] = None
        self.detail: str = ""
        self.waiting_since: Optional[float] = None
        # Plan -> act -> observe of this turn (src/agent_loop_state.py), set by start().
        self.loop: Optional[agent_loop_state.LoopState] = None
        # Which model on which endpoint, so the heartbeat can ask Ollama what
        # the model is doing while the turn waits for its first token.
        self.model: str = ""
        self.endpoint_url: str = ""
        # OBS-02
        self.phase_raw: str = self.phase
        self.phase_canonical: str = _canonical_phase(self.phase)
        self.percent: Optional[float] = None
        # UX-04
        self.pause_requested: bool = False
        self.steer_queue: list = []
        self.send_after_queue: list = []
        self.steer_receipts: list = []
        # BUG-STOP-01
        self.cancel_requested: Optional[str] = None
        self.cancel_published = False


_RUNS: Dict[str, _Run] = {}

# The last /api/ps answer per Ollama root, so ten idle heartbeats a minute do
# not become ten HTTP calls; the state changes on the scale of seconds.
_MODEL_STATE_CACHE: Dict[str, tuple] = {}
_MODEL_STATE_TTL_S = 4.0


async def model_state(run: "_Run") -> Optional[Dict[str, Any]]:
    """What the run's model is doing right now, from Ollama's /api/ps.

    "Waiting for the model" with the model loaded read as a hang (the user,
    09-09-2026: 35 GB in VRAM and PCIe spill at 01:28). The three states
    that look identical from the browser are different problems: not
    resident yet (loading, 13-34 s cold), resident and fully on the GPU
    (reading a long context — prefill), and resident but spilling to RAM
    (everything is slow and will stay slow). None for remote endpoints,
    an unknown model, or an Ollama that does not answer.
    """
    if not run.model or not run.endpoint_url:
        return None
    try:
        from src.vram_admission import ollama_root
        root = ollama_root(run.endpoint_url)
    except Exception:
        return None
    if not root:
        return None
    now = time.time()
    cached = _MODEL_STATE_CACHE.get(root)
    if cached and now - cached[0] < _MODEL_STATE_TTL_S:
        models = cached[1]
    else:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=1.5) as client:
                r = await client.get(f"{root}/api/ps")
                r.raise_for_status()
                models = list((r.json() or {}).get("models") or [])
        except Exception:
            return None
        _MODEL_STATE_CACHE[root] = (now, models)
    want = str(run.model).strip().lower()
    for m in models:
        names = {str(m.get("name") or "").lower(), str(m.get("model") or "").lower()}
        if want in names or (":" not in want and f"{want}:latest" in names):
            size = int(m.get("size") or 0)
            vram = int(m.get("size_vram") or 0)
            return {
                "resident": True,
                "size_bytes": size,
                "vram_bytes": vram,
                "spill": bool(size and vram < size * 0.98),
                "context": int(m.get("context_length") or 0),
            }
    return {"resident": False}

# How long a FINISHED run (and its full replay buffer) is retained after the
# last subscriber disconnects, so a reconnect within the window can still
# replay the result. After this, the run is evicted to bound memory — without
# it, every session that ever streamed kept its entire event log forever.
_EVICT_GRACE_S = 180


# ---------------------------------------------------------------------------
# CMP-05 (deepens ADP-11): a durable "this run reached a terminal status"
# marker, keyed by session id, outliving `_EVICT_GRACE_S`'s in-memory
# eviction. Before this existed, `src/attention.py`'s `finished_unreviewed`
# had no real source once a run left `_RUNS` — it fell back to
# `Session.last_message_at`, which cannot tell "the agent just finished a
# turn" apart from "the human sent one more message and has not gotten a
# reply yet", and always guessed the outcome as `done` even for a run that
# actually failed or was stopped (see docs/api/attention.md's former "known
# limit"). This file is the single place `run.status` ever settles to a
# terminal value (`_drain`'s `finally`), so it is the only correct place to
# record it. Read-only history once written: nothing here ever feeds back
# into a LIVE run's own status, which is still exclusively `_RUNS`/
# `activity_details()`.
# ---------------------------------------------------------------------------

_FINISHED_MARKER_LOCK = threading.Lock()


def _finished_marker_path() -> str:
    try:
        from src.constants import DATA_DIR
    except Exception:  # pragma: no cover
        DATA_DIR = os.path.join(os.getcwd(), "data")
    return os.path.join(DATA_DIR, "finished_runs.json")


def _terminal_error(events: List[str]) -> Optional[Dict[str, Any]]:
    for event in reversed(events):
        try:
            payload = json.loads(event.split("data:", 1)[1].strip())
        except (ValueError, IndexError):
            continue
        name = event.partition("\n")[0].partition(":")
        if isinstance(payload, dict) and (
            (name[0] == "event" and name[2].strip() == "error")
            or payload.get("type") == "error"
        ):
            return payload
    return None


def _record_finished_marker(session_id: str, run: "_Run") -> None:
    """Best-effort durable write for a run that just reached done/error/
    stopped. Never raises — a marker write must not break the run actually
    finishing (the same "never let bookkeeping break the real thing"
    contract `_schedule_evict` next to it already follows)."""
    if run.status not in ("done", "error", "stopped"):
        return
    entry = {
        "run_id": run.run_id,
        "status": run.status,
        "finished_at": time.time(),
        "label": run.label,
        "model": run.model,
    }
    if run.status == "error":
        error = _terminal_error(run.buffer)
        if error is not None:
            entry["error"] = error
    path = _finished_marker_path()
    _FINISHED_UNWRITTEN[(path, str(session_id))] = entry
    from core import later
    later.soon(f"finished:{path}:{session_id}", lambda: _write_finished_marker(path, str(session_id), entry))


#: Markers recorded and still on their way to the file; a reader sees them too.
_FINISHED_UNWRITTEN: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _read_finished_markers(path: str) -> Dict[str, Dict[str, Any]]:
    """The marker file. While it is being replaced, Windows refuses to open it for an instant: that is not an empty file."""
    for pause in (0.005, 0.01, 0.02, 0.05, None):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except PermissionError:
            if pause is None:
                raise
            time.sleep(pause)
    return {}


def _write_finished_marker(path: str, session_id: str, entry: Dict[str, Any]) -> None:
    try:
        with _FINISHED_MARKER_LOCK:
            try:
                data = _read_finished_markers(path)
            except ValueError:
                data = {}
            data[session_id] = entry
            # Bound the file — one entry per SESSION (overwritten on its next
            # run, not appended per-turn), but an instance that runs forever
            # still needs a cap; keep the newest, same shape as
            # `attention.py`'s own read-marks file next to it.
            if len(data) > 5000:
                newest = sorted(data.items(), key=lambda kv: (kv[1] or {}).get("finished_at", 0), reverse=True)[:5000]
                data = dict(newest)
            from core.atomic_io import atomic_write_json
            atomic_write_json(path, data)
            if _FINISHED_UNWRITTEN.get((path, session_id)) is entry:
                _FINISHED_UNWRITTEN.pop((path, session_id), None)
    except Exception:  # noqa: BLE001 - see docstring
        logger.warning("[agent-run] could not record finished marker for %s", session_id, exc_info=True)


def finished_marker(session_id: str) -> Optional[Dict[str, Any]]:
    """This session's durable finished-run marker, or None if it never ran a
    detached run through this module's `start()`/`_drain()` (an old session
    predating this marker, or one whose only activity never went through a
    detached run at all)."""
    return finished_markers().get(str(session_id))


def finished_markers() -> Dict[str, Dict[str, Any]]:
    """Every durable finished-run marker on record, `{session_id: {...}}`.
    `src/attention.py` is the intended reader — see its `_default_finished_rows`."""
    path = _finished_marker_path()
    unwritten = {sid: entry for (where, sid), entry in list(_FINISHED_UNWRITTEN.items()) if where == path}
    try:
        return {**_read_finished_markers(path), **unwritten}
    except (OSError, ValueError):
        return unwritten


_PROGRESS_PREFIX = 'data: {"type": "tool_progress"'


def _compact_key(ev: str) -> Optional[str]:
    """Replay-log compaction key for a live-progress event, else None.

    A long bash/python command emits a `tool_progress` (elapsed + stdout tail)
    every 2 s; only the LATEST one matters for a client that reconnects, and a
    1-hour command would otherwise leave ~1800 near-identical events in the
    buffer. Consecutive progress events of the same tool call collapse into
    one slot.

    Sub-agent board events are state changes and are never merged — except
    the two periodic ones: a worker's own bash tail (`tool`/`progress`, keyed
    by worker id + tool) and the watchdog `tick` (keyed by worker id).
    """
    if not ev.startswith(_PROGRESS_PREFIX):
        return None
    try:
        d = json.loads(ev[6:])
    except Exception:
        return None
    sa = d.get("subagent")
    if isinstance(sa, dict):
        if sa.get("event") == "tick":
            return f"subagent|{sa.get('id')}|tick"
        if sa.get("event") == "tool" and sa.get("phase") == "progress":
            return f"subagent|{sa.get('id')}|progress|{sa.get('tool')}"
        return None
    if "subagent" in d:
        return None
    if d.get("call_id"):
        # Concurrent calls can share tool/round. Replay compaction must not
        # replace one call's progress with another's trace evidence.
        return json.dumps(["call", d.get("call_id"), d.get("tool"),
                           d.get("round"), d.get("approved")], ensure_ascii=True)
    return f"{d.get('tool')}|{d.get('round')}|{d.get('approved')}"


# ---------------------------------------------------------------------------
# On-disk replay log
# ---------------------------------------------------------------------------

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _runs_dir() -> str:
    try:
        from src.constants import DATA_DIR
    except Exception:  # pragma: no cover
        DATA_DIR = os.path.join(os.getcwd(), "data")
    return os.path.join(DATA_DIR, "runs")


def _legacy_log_path(session_id: str) -> str:
    return os.path.join(_runs_dir(), _SAFE_NAME_RE.sub("_", str(session_id))[:120] + ".jsonl")


def _session_log_prefix(session_id: str) -> str:
    return "run-" + hashlib.sha256(str(session_id).encode("utf-8")).hexdigest() + "-"


def _run_log_path(session_id: str, run_id: str, started_at: float = 0) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("invalid runtime run id")
    stamp = max(0, int(started_at * 1_000_000))
    return os.path.join(_runs_dir(), _session_log_prefix(session_id) + f"{stamp:020d}-" + run_id + ".jsonl")


def _session_log_names(session_id: str, *, sidecars: bool = False) -> List[str]:
    suffix = r"(?:\.status)?" if sidecars else ""
    pattern = re.compile(re.escape(_session_log_prefix(session_id)) + r"[0-9]{20}-[0-9a-f]{32}\.jsonl" + suffix)
    try:
        return sorted((name for name in os.listdir(_runs_dir()) if pattern.fullmatch(name)), reverse=True)
    except FileNotFoundError:
        return []


def _log_header(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            header = json.loads(handle.readline(65536))
        return header if isinstance(header, dict) else {}
    except (OSError, ValueError):
        return {}


def _log_order(header: Dict[str, Any]) -> tuple:
    try:
        timestamp = float(header.get("ts") or 0)
    except (TypeError, ValueError):
        timestamp = 0.0
    return timestamp, str(header.get("run_id") or "")


def _session_log_paths(session_id: str) -> List[str]:
    """Enumerate by start time without opening historical JSONL bodies."""
    paths = [os.path.join(_runs_dir(), name) for name in _session_log_names(session_id)]
    legacy = _legacy_log_path(session_id)
    if os.path.isfile(legacy):
        paths.append(legacy)
    return paths


_STEERING_READ_MAX_BYTES = 8 * 1024 * 1024
_STEERING_READ_MAX_LINES = 100000


def read_steering_receipt(parent_session_id: str, parent_run_id: str,
                          child_session_id: str, receipt_id: str) -> Optional[dict]:
    """Bounded exact-journal observation; no fsync proof or queue restoration."""
    if (not isinstance(parent_run_id, str) or not isinstance(receipt_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", parent_run_id)
            or not re.fullmatch(r"[0-9a-f]{32}", receipt_id)):
        raise ValueError("invalid steering locator")
    unknown = {"receipt_id": receipt_id, "state": "unknown", "evidence": "journal",
               "durability": "unknown", "journal_present": False}
    try:
        names = [name for name in _session_log_names(parent_session_id)
                 if name.endswith("-" + parent_run_id + ".jsonl")]
        if len(names) != 1:
            return unknown
        with open(os.path.join(_runs_dir(), names[0]), "rb") as handle:
            raw = handle.read(_STEERING_READ_MAX_BYTES + 1)
        unknown["journal_present"] = True
        if len(raw) > _STEERING_READ_MAX_BYTES or not raw.endswith(b"\n"):
            return unknown
        lines = raw.decode("utf-8").splitlines()
        if not lines or len(lines) > _STEERING_READ_MAX_LINES:
            return unknown
        header = json.loads(lines[0])
        if (not isinstance(header, dict) or header.get("session_id") != parent_session_id
                or header.get("run_id") != parent_run_id):
            return unknown
        receipts = {}
        for line in lines[1:]:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                return unknown
            if "run_id" in obj and obj["run_id"] != parent_run_id:
                return unknown
            if "ev" not in obj:
                if "status" in obj or isinstance(obj.get("effect_recovery"), dict):
                    continue
                return unknown
            ev = obj["ev"]
            seq = obj.get("seq")
            if (not isinstance(ev, str) or not isinstance(seq, int)
                    or isinstance(seq, bool) or seq < 0):
                return unknown
            if not ev.startswith("data: {"):
                continue
            payload = json.loads(ev[6:])
            if payload.get("type") != "steering_receipt":
                continue
            rid, child = payload.get("receipt_id"), payload.get("child_session_id")
            accepted = payload.get("accepted_attempt_run_id")
            if (not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid)
                    or not isinstance(child, str) or not child
                    or payload.get("parent_run_id") != parent_run_id
                    or not isinstance(accepted, str) or not accepted):
                return unknown
            if (not isinstance(payload.get("worker_id"), str) or not payload["worker_id"]
                    or not isinstance(payload.get("delegation_id"), str)
                    or payload.get("source") not in ("user", "supervisor")):
                return unknown
            for key in ("drained_attempt_run_id", "applied_attempt_run_id"):
                if key in payload and (not isinstance(payload[key], str) or not payload[key]):
                    return unknown
            previous = receipts.get(rid)
            state = payload.get("state")
            if previous is None:
                if state != "queued":
                    return unknown
            else:
                if (previous.get("child_session_id") != child
                        or previous.get("accepted_attempt_run_id") != accepted
                        or previous.get("worker_id") != payload.get("worker_id")
                        or previous.get("delegation_id") != payload.get("delegation_id")
                        or previous.get("source") != payload.get("source")
                        or state not in {"queued": {"drained", "dropped"}, "drained": {"applied"}}.get(previous["state"], set())):
                    return unknown
            if state != "applied" and payload.get("applied_attempt_run_id"):
                return unknown
            if state in {"queued", "dropped"} and payload.get("drained_attempt_run_id"):
                return unknown
            if state == "drained" and not payload.get("drained_attempt_run_id"):
                return unknown
            if state == "applied" and (not payload.get("applied_attempt_run_id")
                    or payload.get("applied_attempt_run_id") != payload.get("drained_attempt_run_id")
                    or payload.get("drained_attempt_run_id") != previous.get("drained_attempt_run_id")):
                return unknown
            receipts[rid] = payload
        receipt = receipts.get(receipt_id)
        if receipt is None or receipt.get("child_session_id") != child_session_id:
            return None  # Foreign/missing only after a validated complete journal.
        return {key: receipt[key] for key in ("receipt_id", "state", "parent_run_id", "child_session_id",
                "worker_id", "delegation_id", "accepted_attempt_run_id", "source",
                "drained_attempt_run_id", "applied_attempt_run_id") if key in receipt} | {
                    "evidence": "journal", "durability": "unknown", "journal_present": True}
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
        return unknown


def _log_path(session_id: str) -> str:
    """Latest only: an invalid current header must never expose an older run."""
    paths = _session_log_paths(session_id)
    legacy = _legacy_log_path(session_id)
    if not paths:
        return legacy
    path = paths[0]
    header = _log_header(path)
    if header.get("session_id") == session_id or (path == legacy and not header.get("session_id")):
        return path
    return os.path.join(_runs_dir(), _session_log_prefix(session_id) + "missing.jsonl")


_OPEN_RUN_LOGS = weakref.WeakSet()


def purge_session_logs(session_id: str) -> int:
    """Close all writers before removing this session's logs and sidecars."""
    for log in list(_OPEN_RUN_LOGS):
        if log.session_id == session_id:
            log.orphan()
    # Purge torn headers and sidecar-only files through the strict namespace.
    paths = list(dict.fromkeys(_session_log_paths(session_id) + [
        os.path.join(_runs_dir(), name.removesuffix(".status"))
        for name in _session_log_names(session_id, sidecars=True)]))
    removed = 0
    for path in paths:
        # An old sanitized filename can collide; never purge another header.
        header = _log_header(path)
        if header.get("session_id") not in (None, session_id):
            continue
        for target in (path, _status_sidecar(path)):
            try:
                os.remove(target)
            except FileNotFoundError:
                pass
        removed += 1
    return removed


def persistence_enabled() -> bool:
    return bool(_setting("agent_runs_persist", True))


# A tiny `<log>.status` next to each run log holds its last status. Opening
# the log itself to learn that can cost minutes on Windows: the first open of
# a large file that changed since the last scan is held by the antivirus
# while it reads the whole thing (26-09: 145 s inside `open()` for the 107 MB
# log of an exam run). The sidecar is a few bytes, so that scan is instant.
_TERMINAL_STATUSES = ("done", "stopped", "error", "interrupted", "waiting_user")


def _status_sidecar(path: str) -> str:
    return path + ".status"


def _write_status_sidecar(path: str, status: str, *, effects_scanned: bool = False) -> None:
    """`<status> <log size>`: the size ties the sidecar to the exact log it
    describes, and reading a size never opens the log.

    A third token, `scanned`, is written only by startup recovery after it read
    the whole terminal log and found no unresolved tool effect (or had already
    acknowledged them). It lets the next startup skip that log without opening
    it, which a status alone cannot: a terminal log may still hold an uncertain
    effect that needs a notice, so only a completed scan can vouch for it."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = -1
    try:
        with open(_status_sidecar(path), "w", encoding="utf-8") as f:
            f.write(f"{status} {size}" + (" scanned" if effects_scanned else ""))
    except OSError:
        pass


def _read_status_sidecar_parts(path: str) -> Optional[Tuple[str, bool]]:
    try:
        with open(_status_sidecar(path), "r", encoding="utf-8") as f:
            parts = f.read(80).split()
        if len(parts) not in (2, 3) or int(parts[1]) != os.path.getsize(path):
            return None
        if len(parts) == 3 and parts[2] != "scanned":
            return None
    except (OSError, ValueError):
        return None
    return (parts[0], len(parts) == 3) if parts[0] else None


def _read_status_sidecar(path: str) -> Optional[str]:
    """The sidecar's status when the log is still exactly the size it had
    when the sidecar was written; None when it is missing or stale."""
    parts = _read_status_sidecar_parts(path)
    return parts[0] if parts else None


class _RunLog:
    """Append-only JSONL mirror of a run's replay buffer. Deltas are flushed in
    small batches, never held longer than FLUSH_EVERY_S; every other event
    (tool cards, harness, status) is flushed immediately. A crash loses at most
    a few tokens of prose, also with a model that writes five words a second."""

    FLUSH_EVERY_S = 0.2

    def __init__(self, session_id: str, run: _Run):
        self.path = _run_log_path(session_id, run.run_id, run.started_at)
        self.session_id = session_id
        self._f = None
        self._pending = 0
        self._flushed_at = 0.0
        self._orphaned = False
        self._lock = threading.Lock()
        _OPEN_RUN_LOGS.add(self)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._f = open(self.path, "x", encoding="utf-8")
            try:
                os.remove(_status_sidecar(self.path))  # remove an orphan sidecar
            except OSError:
                pass
            self._write({"status": "running", "run_id": run.run_id, "ts": run.started_at,
                         "session_id": session_id, "lane": run.lane, "label": run.label}, flush=True)
        except OSError as e:
            logger.debug("[agent-run] log unavailable for %s: %s", session_id, e)
            self._f = None

    def orphan(self) -> None:
        """Close a purged/deleted writer; later writes cannot recreate its log."""
        with self._lock:
            self._orphaned = True
            try:
                if self._f is not None:
                    self._f.close()
            except OSError:
                pass
            self._f = None

    def _write(self, obj: dict, flush: bool) -> None:
        if self._f is None or self._orphaned:
            return
        with self._lock:
            # Re-check inside the lock: orphan() may have closed the file
            # between the fast path above and here.
            if self._f is None or self._orphaned:
                return
            try:
                self._f.write(json.dumps(obj, ensure_ascii=False) + "\n")
                self._pending += 1
                now = time.monotonic()
                if flush or self._pending >= 25 or now - self._flushed_at >= self.FLUSH_EVERY_S:
                    self._f.flush()
                    self._pending = 0
                    self._flushed_at = now
            except (OSError, ValueError):
                self._f = None

    def event(self, seq: int, ev: str, replaced: bool, *, durable: bool = False) -> None:
        if durable:
            # Effect admission must not mistake best-effort _write for a
            # durable receipt. Failure propagates to the pre-dispatch gate.
            with self._lock:
                if self._f is None or self._orphaned:
                    raise OSError("run log is unavailable")
                self._f.write(json.dumps({"seq": seq, "ev": ev}, ensure_ascii=False) + "\n")
                self._f.flush()
                os.fsync(self._f.fileno())
                self._pending = 0
            return
        is_delta = ev.startswith('data: {"delta"')
        self._write({"seq": seq, "ev": ev, "r": replaced} if replaced else {"seq": seq, "ev": ev}, flush=not is_delta)

    def finish(self, status: str) -> None:
        line = {"status": status, "ts": time.time()}
        outcome = _outcome_of(status)
        if outcome:
            line["outcome"] = outcome
        self._write(line, flush=True)
        with self._lock:
            wrote = self._f is not None and not self._orphaned
            try:
                if self._f is not None:
                    self._f.close()
            except OSError:
                pass
            self._f = None
        if wrote:
            _write_status_sidecar(self.path, status)


def _augment_sse_fields(ev: str, fields: Dict[str, Any]) -> str:
    """Add `fields` into a `data: {...}` SSE frame's JSON object payload,
    appended AFTER any existing keys, so byte-for-byte prefix checks
    elsewhere (`_compact_key`'s `_PROGRESS_PREFIX`) keep matching as long as
    `type` was already the payload's first key -- which every event this
    module or agent_loop.py emits already puts first.

    Never overrides a key the payload already has: this is strictly
    additive, so a value agent_loop.py deliberately set (or an old client's
    own `sequence`-shaped field, however unlikely) is never clobbered.

    Any frame this cannot safely parse as an object payload -- the `[DONE]`
    sentinel, a non-JSON body, a JSON array/scalar -- passes through
    unchanged rather than guessing at a shape it is not.
    """
    if not fields:
        return ev
    event_line = ""
    rest = ev
    if ev.startswith("event:"):
        nl = ev.find("\n")
        if nl == -1:
            return ev
        event_line, rest = ev[: nl + 1], ev[nl + 1 :]
    if not rest.startswith("data: "):
        return ev
    body = rest[len("data: ") :]
    if body.endswith("\n\n"):
        body = body[:-2]
    else:
        body = body.rstrip("\n")
    if body.strip() == "[DONE]":
        return ev
    try:
        payload = json.loads(body)
    except ValueError:
        return ev
    if not isinstance(payload, dict):
        return ev
    changed = False
    for k, v in fields.items():
        if k not in payload:
            payload[k] = v
            changed = True
    if not changed:
        return ev
    return event_line + "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _observability_fields(run: _Run, *, sequence: int) -> Dict[str, Any]:
    """OBS-01/QA-09 fields every SSE event of this run's stream carries,
    additively: `trace_id` (one per turn -- the run's own opaque identity,
    already the value handed to the client as X-Odysseus-Run-Id, so nothing
    new to correlate), `step_id` (one per round, from the round this
    module's own `_observe_activity` already tracks), `sequence`/`stream_id`
    (QA-09 replay: a stream IS one detached run, so its run_id doubles as
    its stream_id -- reusing the identity rather than minting a second one),
    and `schema_version` (ARCH-01's negotiated wire version)."""
    return {
        "trace_id": run.run_id,
        "step_id": f"{run.run_id}:{run.round}",
        "sequence": sequence,
        "stream_id": run.run_id,
        "schema_version": api_version.API_VERSION,
    }


def _observe_steer_applied(run: _Run, ev: str) -> None:
    """The loop emits a `steer` event at the moment it appends the message to
    the conversation: that, and only that, makes a receipt `applied`."""
    try:
        payload = json.loads(ev.split("data: ", 1)[1])
    except Exception:  # noqa: BLE001
        return
    if payload.get("type") != "steer":
        return
    sid = next((k for k, v in _RUNS.items() if v is run), "")
    _steer_transition(run, sid, " ".join(str(payload.get("text") or "").split()).strip()[:4000], "drained", "applied")


def _is_cancelled_frame(ev: str) -> bool:
    """True for an SSE data line whose JSON payload is a `cancelled` event."""
    if "cancelled" not in ev:
        return False
    try:
        payload = json.loads(ev.split("data:", 1)[1].strip())
    except (ValueError, IndexError):
        return False
    return isinstance(payload, dict) and payload.get("type") == "cancelled"


def _publish_cancelled(run: _Run) -> None:
    """The run's terminal `cancelled` frame, once: a stream that only closed
    would read as a finished answer to its client."""
    if run.cancel_published:
        return
    run.cancel_published = True
    _publish(run, "data: " + json.dumps({
        "type": "cancelled", "reason": run.cancel_requested or "task_cancelled",
    }) + "\n\n")


class _MemoryOnlySteerId(str):
    """An SSE frame whose client steer id belongs only in the live buffer."""


def steer_frame(payload: Dict[str, Any], *, incognito: bool) -> str:
    frame = "data: " + json.dumps(payload) + "\n\n"
    if incognito and payload.get("client_steer_id"):
        return _MemoryOnlySteerId(frame)
    return frame


def _publish(run: _Run, ev: str, *, durable: bool = False) -> None:
    """Store an SSE event (compacting adjacent progress) and wake subscribers."""
    if not durable:
        _observe_activity(run, ev)
        if run.steer_receipts and '"type": "steer"' in ev:
            _observe_steer_applied(run, ev)
    key = _compact_key(ev)
    replaced = key is not None and run.last_key == key and bool(run.buffer)
    # The log still uses replay slots so an overwrite compacts on recovery.
    # On the wire every publication advances the cursor, including overwrites.
    seq = len(run.buffer) - int(replaced)
    sequence = run.buffer_sequences[-1] + 1 if run.buffer_sequences else 1
    private_steer_id = isinstance(ev, _MemoryOnlySteerId)
    ev = _augment_sse_fields(ev, _observability_fields(run, sequence=sequence))
    if durable:
        if run.log is None:
            raise OSError("run has no durable log")
        if replaced:
            raise ValueError("durable effect events must not replace replay entries")
        run.log.event(seq, ev, replaced, durable=True)
    if durable:
        _observe_activity(run, ev)
    if replaced:
        run.buffer[-1] = ev
        run.buffer_sequences[-1] = sequence
    else:
        run.buffer.append(ev)
        run.buffer_sequences.append(sequence)
    run.last_key = key
    if run.log is not None and not durable:
        journal_event = ev
        if private_steer_id:
            payload = json.loads(ev.removeprefix("data: "))
            payload.pop("client_steer_id", None)
            journal_event = "data: " + json.dumps(payload) + "\n\n"
        run.log.event(seq, journal_event, replaced)
    for q in run.subscribers:
        # The pending wake covers all events now in the shared replay buffer.
        if not q.full():
            q.put_nowait((seq, ev, replaced))


# ---------------------------------------------------------------------------
# A05: tool-effect tracking for recovery
# ---------------------------------------------------------------------------
#
# A `tool_effect` event marks the window between "a non-read tool call
# started" and "its result was recorded" -- the same window a crash makes
# ambiguous: the write/exec/send may already have happened, but nothing in
# the run says so. `src.tool_execution.execute_tool_block` calls this once
# with state="pending" right before dispatch and once more with
# state="confirmed"/"failed" right after, for every call whose effect_class
# (src.tool_registry._effect_class_for) is not "read". If the process dies
# in between, the second write never happens and the `pending` event is the
# only trace left in the run's log; `_partial_from_events` below turns any
# `pending` with no matching `confirmed`/`failed` into an `unknown_effect`
# once the run is recovered.

_TOOL_EFFECT_STATES = ("pending", "confirmed", "failed", "partial", "unknown")


def record_tool_effect(
    session_id: Optional[str], *, call_id: str, tool: str, effect_class: str, state: str,
    result_status: Optional[str] = None, uncertainty: Optional[Dict[str, Any]] = None,
    durable: bool = False, intent: Optional[Dict[str, Any]] = None,
) -> None:
    """Append a `tool_effect` event to `session_id`'s active detached run.

    No-op (never raises) when there is no run registered for `session_id` --
    a caller with no detached run behind it (a direct/test call to
    `execute_tool_block`, a headless script) still executes the tool; it is
    simply not tracked for restart recovery. `idempotency_key` is always
    derived here as ``f"{run.run_id}:{call_id}"`` from the run this event is
    actually being recorded against, rather than trusted from the caller, so
    it can never name a different run's id.
    """
    if state not in _TOOL_EFFECT_STATES:
        raise ValueError(f"invalid tool_effect state: {state!r}")
    run = _RUNS.get(str(session_id or ""))
    _record_tool_effect_for_run(run, call_id=call_id, tool=tool,
        effect_class=effect_class, state=state, result_status=result_status,
        uncertainty=uncertainty, durable=durable, intent=intent)


class _EffectRecorder:
    """Server-owned holder for one exact run, independent of its session slot."""

    def __init__(self, run: _Run):
        self._run = run

    @property
    def run_id(self) -> str:
        return self._run.run_id

    def record_steering(self, *, receipt_id: str, state: str,
                        child_session_id: str, worker_id: str, delegation_id: str,
                        accepted_attempt_run_id: str, source: str,
                        drained_attempt_run_id: Optional[str] = None,
                        applied_attempt_run_id: Optional[str] = None) -> None:
        """Durable observation for this exact run; never a restored queue."""
        if (state not in {"queued", "drained", "applied", "dropped"} or not receipt_id
                or not child_session_id or not accepted_attempt_run_id):
            raise ValueError("invalid steering receipt")
        if state == "applied" and (not applied_attempt_run_id
                or applied_attempt_run_id != drained_attempt_run_id):
            raise ValueError("applied receipt requires the drained attempt")
        event = {"type": "steering_receipt", "receipt_id": receipt_id, "state": state,
                 "parent_run_id": self._run.run_id, "child_session_id": child_session_id,
                 "worker_id": worker_id, "delegation_id": delegation_id,
                 "accepted_attempt_run_id": accepted_attempt_run_id, "source": source}
        if drained_attempt_run_id:
            event["drained_attempt_run_id"] = drained_attempt_run_id
        if applied_attempt_run_id:
            event["applied_attempt_run_id"] = applied_attempt_run_id
        _publish(self._run, "data: " + json.dumps(event, ensure_ascii=False) + "\n\n", durable=True)

    def record(self, **fields: Any) -> None:
        log = self._run.log
        if not fields.get("durable") and log is not None and (log._f is None or log._orphaned):
            return  # Best effort never moves a late result into another run.
        _record_tool_effect_for_run(self._run, **fields)


def _record_tool_effect_for_run(
    run: Optional[_Run], *, call_id: str, tool: str, effect_class: str, state: str,
    result_status: Optional[str] = None, uncertainty: Optional[Dict[str, Any]] = None,
    durable: bool = False, intent: Optional[Dict[str, Any]] = None,
) -> None:
    if state not in _TOOL_EFFECT_STATES:
        raise ValueError(f"invalid tool_effect state: {state!r}")
    if durable and (run is None or run.status != "running" or not call_id):
        raise OSError("durable intent requires an active run and call id")
    if run is None:
        return
    idempotency_key = f"{run.run_id}:{call_id}"
    ev = "data: " + json.dumps({
        "type": "tool_effect",
        "call_id": str(call_id),
        "tool": str(tool or ""),
        "effect_class": str(effect_class or ""),
        "state": state,
        "idempotency_key": idempotency_key,
        **({"result_status": result_status} if result_status else {}),
        **({"uncertainty": uncertainty} if uncertainty else {}),
        **({"intent": intent} if intent else {}),
    }, ensure_ascii=False) + "\n\n"
    if durable:
        _publish(run, ev, durable=True)
    else:
        _publish(run, ev)


UNKNOWN_EFFECTS_SYSTEM_PREFIX = (
    "The previous turn in this session was interrupted (a restart) after "
    "starting the following action(s); whether they took effect is unknown. "
    "Do not repeat them without checking first:"
)


def unknown_effects_system_block(sess: Any) -> Optional[str]:
    """A system-role line for the NEXT turn's preface, when the session's
    most recent assistant message carries `metadata.unknown_effects` (set by
    `recover_interrupted_runs` below). Returns None once a later assistant
    message has been saved without that metadata -- i.e. only for the one
    turn right after the interruption, the same way `src.behavior_modes.
    system_block` supplies its own line at this same preface slot
    (routes/chat_helpers.py, src/chat_processor.py)."""
    history = getattr(sess, "history", None) or []
    for msg in reversed(history):
        if getattr(msg, "role", None) != "assistant":
            continue
        meta = getattr(msg, "metadata", None) or {}
        effects = meta.get("unknown_effects") if isinstance(meta, dict) else None
        if not effects:
            return None
        lines = [("A previous turn ended with unresolved tool effects. "
                  "Do not repeat them without checking first:")
                 if meta.get("terminal_effect_recovery") else UNKNOWN_EFFECTS_SYSTEM_PREFIX]
        for item in effects:
            if not isinstance(item, dict):
                continue
            lines.append(
                f"- {item.get('tool', '?')} (call_id={item.get('call_id', '?')}, "
                f"idempotency_key={item.get('idempotency_key', '?')})"
            )
        return "\n".join(lines)
    return None


def _brief(value: Any, limit: int = 160) -> str:
    """One safe line for an activity card, never a full command or output."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    try:
        from core.log_safety import redact_secrets
        text = redact_secrets(text)
    except Exception:
        pass
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _set_phase(run: _Run, phase: str, *, tool: Optional[str] = None, detail: Any = "") -> None:
    now = time.time()
    if phase != run.phase or tool != run.tool:
        run.phase_since = now
    run.phase = phase
    run.waiting_since = None
    run.last_event_at = now
    run.tool = tool
    run.detail = _brief(detail)
    # OBS-02: this module's own vocabulary always maps to a canonical bucket
    # (every value `_set_phase` is ever called with has an entry in
    # _PHASE_CANON above), computed here so every call site gets it for free.
    run.phase_raw = phase
    run.phase_canonical = _canonical_phase(phase, previous=run.phase_canonical)


def _observe_activity(run: _Run, ev: str) -> None:
    """Fold one replay event into the small live activity snapshot.

    This never affects delivery.  Unknown/malformed events merely count as a
    sign of life, so observability cannot break a model run.
    """
    run.last_event_at = time.time()
    if ev.startswith("data: [DONE]"):
        _set_phase(run, "finishing")
        return
    if not ev.startswith("data: "):
        return
    try:
        payload = json.loads(ev[6:])
    except (TypeError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    agent_loop_state.feed(run.loop, payload)
    if "delta" in payload and not payload.get("type"):
        _set_phase(run, "thinking" if payload.get("thinking") else "writing")
        return
    event_type = str(payload.get("type") or "")
    if event_type == "queue_status":
        if payload.get("queued"):
            _set_phase(run, "queued", detail=f"position {payload.get('position') or '?'}")
        else:
            _set_phase(run, "waiting_model")
    elif event_type == "tool_start":
        try:
            run.round = max(run.round, int(payload.get("round") or run.round))
        except (TypeError, ValueError):
            pass
        _set_phase(run, "tool", tool=_brief(payload.get("tool"), 64) or "tool",
                   detail=payload.get("command") or payload.get("full_command"))
    elif event_type == "tool_progress":
        # Worker-board progress is still useful as a sign of life, but its
        # nested payload can be large and may contain task instructions.
        detail = payload.get("message") or payload.get("event") or payload.get("tail")
        _set_phase(run, "tool", tool=_brief(payload.get("tool"), 64) or run.tool or "tool",
                   detail=detail)
    elif event_type == "tool_output":
        _set_phase(run, "waiting_model")
    elif event_type == "agent_step":
        try:
            run.round = max(run.round, int(payload.get("round") or run.round))
        except (TypeError, ValueError):
            pass
        _set_phase(run, "waiting_model")
    elif event_type == "research_progress":
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        detail = data.get("message") or data.get("phase") or "research"
        _set_phase(run, "research", detail=detail)
        # OBS-02: src/research_handler.py's own model-readiness phase
        # (loading_model/probing) is more specific than the "research"
        # bucket _set_phase just computed from THIS module's vocabulary --
        # refine the canonical bucket with it when present, without touching
        # `phase`/`phase_raw` (those stay this module's own value; a wire
        # consumer reading them today sees nothing new).
        _raw = data.get("phase")
        if isinstance(_raw, str) and _raw in _PHASE_CANON:
            run.phase_canonical = _canonical_phase(_raw, previous=run.phase_canonical)
    elif event_type == "ask_user":
        _set_phase(run, "awaiting_user")
    elif event_type in {"model_info", "fallback"}:
        _set_phase(run, "waiting_model")
    elif event_type == "vram_admission":
        # OBS-02: src/vram_admission.py's admission-gate phase
        # (vram_blocked/unloading_model/warning/...), routed through
        # routes/chat_routes.py::_vram_admission_events. Refines ONLY the
        # canonical bucket -- `phase`/`phase_raw` stay whatever this
        # module's own state machine says, so nothing already reading them
        # sees a value it has never seen before.
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        _raw = data.get("phase")
        if isinstance(_raw, str) and _raw in _PHASE_CANON:
            run.phase_canonical = _canonical_phase(_raw, previous=run.phase_canonical)
    elif event_type == "progress_update":
        # OBS-02: "a % only when there is a measurable total" -- the ONE
        # total agent_runs can see honestly today is the plan's own
        # done/total count from `todowrite` (src/agent_loop.py emits this
        # event with the ledger's annotated todos). No progress_update ever
        # observed -> `run.percent` stays None -> activity_snapshot omits
        # the key entirely, never a fabricated number.
        todos = payload.get("todos")
        if isinstance(todos, list) and todos:
            total = len(todos)
            done = sum(1 for t in todos if isinstance(t, dict) and t.get("status") == "done")
            run.percent = round(100.0 * done / total, 1)
    elif event_type == "harness_check":
        # OBS-02: the eighth canonical phase. `_HARNESS_VERIFICATION_STATUSES`
        # is the closed set of statuses that are real verification; anything
        # else leaves the phase alone except for the pre-tool checkpoint,
        # which reports its progress inside the existing tool phase.
        status = str(payload.get("status") or "")
        if payload.get("reason") == "sparks_service_unavailable":
            # The model is put away, being loaded or busy with others: the turn
            # waits, it does not work, until anything else happens in it.
            since = run.waiting_since or time.time()
            _set_phase(run, "waiting_model", detail=payload.get("detail") or payload.get("message"))
            run.waiting_since = since
            run.phase_canonical = "queued"
        elif status == "checkpoint_running":
            _set_phase(run, "tool", tool=_brief(payload.get("tool"), 64) or run.tool,
                       detail=payload.get("label"))
        elif (status == "checkpoint" and payload.get("tool")) or payload.get("checkpoint_reason"):
            _set_phase(run, "tool", tool=_brief(payload.get("tool"), 64) or run.tool,
                       detail=payload.get("detail"))
        elif status in _HARNESS_VERIFICATION_STATUSES:
            _set_phase(run, "verifying", detail=status)


def activity_snapshot(session_id: str) -> Optional[Dict[str, Any]]:
    """Current phase of one detached run; None for absent/terminal runs."""
    run = _RUNS.get(session_id)
    if run is None or run.status != "running":
        return None
    now = time.time()
    snapshot = {
        "run_id": run.run_id,
        # OBS-01: the run IS the stream/trace for one turn -- see _publish's
        # per-event trace_id, which reuses this same identity.
        "trace_id": run.run_id,
        "status": run.status,
        "phase": run.phase,
        "phase_since": run.phase_since,
        "last_event_at": run.last_event_at,
        "server_alive_at": now,
        "started_at": run.started_at,
        "elapsed_s": max(0, round(now - run.started_at, 1)),
        "round": run.round,
        "tool": run.tool,
        "detail": run.detail,
        "queued_position": run.queued_position,
        "label": run.label,
        "subscribers": len(run.subscribers),
        # OBS-02: additive. phase_raw duplicates `phase` under the name the
        # spec asks for (nothing about `phase` itself changes -- see the
        # CANONICAL_PHASES block); phase_canonical is the new 8-value
        # vocabulary; percent is present ONLY when a measurable total was
        # observed (never a fabricated number -- see "progress_update" in
        # _observe_activity).
        "phase_raw": run.phase_raw,
        "phase_canonical": run.phase_canonical,
    }
    if run.percent is not None:
        snapshot["percent"] = run.percent
    if run.waiting_since is not None:
        snapshot["waiting_for"], snapshot["waiting_since"] = "model", run.waiting_since
    return snapshot


async def _heartbeat_snapshot(session_id: str, run: _Run) -> Dict[str, Any]:
    """The activity snapshot plus, while the turn waits for its first token,
    what Ollama says the model is doing (see model_state)."""
    snapshot = activity_snapshot(session_id) or {}
    if snapshot.get("phase") in ("waiting_model", "starting"):
        try:
            state = await model_state(run)
        except Exception:  # noqa: BLE001 - observability never breaks the stream
            state = None
        if state:
            snapshot["model_state"] = state
    return snapshot


def activity_details() -> Dict[str, Dict[str, Any]]:
    """Current detached-run details keyed by session id."""
    out: Dict[str, Dict[str, Any]] = {}
    for session_id in list(_RUNS):
        snapshot = activity_snapshot(session_id)
        if snapshot is not None:
            out[session_id] = snapshot
    return out


def _wake_run_subscribers(run: _Run) -> None:
    """Close subscribers even when the drain task never reached its body."""
    for q in run.subscribers:
        if q.full():
            # A close supersedes the wake; readers still drain the shared buffer.
            q.get_nowait()
            q.task_done()
        q.put_nowait((None, None, False))


def _schedule_evict(session_id: str, expected_run: Optional[_Run] = None) -> None:
    """(Re)arm a grace-period eviction for a terminal run with no subscribers.
    Identity-checked so a run that gets replaced/reused is never evicted by a
    stale timer."""
    run = _RUNS.get(session_id)
    if run is None:
        return
    if expected_run is not None and run is not expected_run:
        return
    if run.evict_task and not run.evict_task.done():
        run.evict_task.cancel()

    async def _evict(run_ref: _Run) -> None:
        try:
            await asyncio.sleep(_EVICT_GRACE_S)
        except asyncio.CancelledError:
            return
        cur = _RUNS.get(session_id)
        if cur is run_ref and cur.status != "running" and not cur.subscribers:
            _RUNS.pop(session_id, None)

    run.evict_task = asyncio.create_task(_evict(run))


def is_active(session_id: str) -> bool:
    r = _RUNS.get(session_id)
    return bool(r and r.status == "running")


# Sessions that are busy WITHOUT a detached run of their own — e.g. the worker
# chats of `delegate_agents`, which are driven by the parent's tool call. They
# get the same blinking dot in the sidebar while their run is in flight.
_EXTERNAL_BUSY: set = set()


def mark_busy(session_id: Optional[str]) -> None:
    if session_id:
        _EXTERNAL_BUSY.add(session_id)


def clear_busy(session_id: Optional[str]) -> None:
    if session_id:
        _EXTERNAL_BUSY.discard(session_id)


def active_session_ids() -> List[str]:
    """Sessions with a run still going (sidebar activity dots): detached runs
    plus externally-marked busy sessions (sub-agent workers)."""
    ids = [sid for sid, r in list(_RUNS.items()) if r.status == "running"]
    for sid in list(_EXTERNAL_BUSY):
        if sid not in ids:
            ids.append(sid)
    return ids


def queued_positions() -> Dict[str, int]:
    """session → 1-based queue position, for runs still waiting for their lane."""
    return {sid: r.queued_position for sid, r in list(_RUNS.items()) if r.status == "running" and r.queued_position > 0}


def get_status(session_id: str) -> Optional[str]:
    r = _RUNS.get(session_id)
    return r.status if r else None


def get_outcome(session_id: str) -> Optional[str]:
    """The run's four-value outcome (`success` / `expected_error` /
    `cancelled` / `panic`), or None when there is no run (or the setting is
    off). A run the user stopped is `cancelled`, never a failure."""
    r = _RUNS.get(session_id)
    return r.outcome if r else None


def get_run_id(session_id: str) -> Optional[str]:
    """Return the opaque identity of the current detached run, if present."""
    r = _RUNS.get(session_id)
    return r.run_id if r else None


def get_replayable_run(session_id: str, run_id: str) -> Optional[_Run]:
    """Get this exact buffered run, whether active or already settled."""
    run = _RUNS.get(session_id)
    return run if run and run.run_id == run_id else None


def get_active_run(session_id: str) -> Optional[_Run]:
    """Return the exact active run currently registered for a session."""
    r = _RUNS.get(session_id)
    return r if r and r.status == "running" else None


def get_retained_run(session_id: str, run_id: Optional[str]) -> Optional[_Run]:
    """The run with exactly this id, live or already finished, while its
    buffer is still retained in memory; never another run of the session."""
    r = _RUNS.get(session_id)
    return r if r is not None and run_id and r.run_id == run_id else None


def run_status_snapshot(session_id: str, run_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Observe a run, including its terminal error, without starting or replaying it.

    The caller verifies session ownership. An explicit run ID never falls back
    to another run, including a newer run of the same session.
    """
    if run_id is not None and not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("invalid runtime run id")

    def snapshot(ident, state, source, error=None, **fields):
        return {"session_id": session_id, "run_id": ident,
                "status": "streaming" if state == "running" else state,
                "state": state, "active": state == "running", "source": source,
                **fields, **({"error": error} if state == "error" and error is not None else {})}

    run = _RUNS.get(session_id)
    if run is not None and (run_id is None or run.run_id == run_id):
        return snapshot(run.run_id, run.status, "registry",
                        _terminal_error(run.buffer) if run.status == "error" else None,
                        label=run.label, model=run.model, started_at=run.started_at)

    marker = finished_marker(session_id)
    if (not isinstance(marker, dict)
            or not re.fullmatch(r"[0-9a-f]{32}", str(marker.get("run_id") or ""))
            or marker.get("status") not in ("done", "error", "stopped")
            or (run_id is not None and marker.get("run_id") != run_id)):
        marker = None
    paths = _session_log_paths(session_id)
    if run_id is not None:
        paths = [path for path in paths if path.endswith("-" + run_id + ".jsonl")
                 or path == _legacy_log_path(session_id)]
    path = paths[0] if paths else None
    legacy_header = _log_header(path) if path == _legacy_log_path(session_id) else {}
    if marker is not None and path is not None and not path.endswith("-" + marker["run_id"] + ".jsonl"):
        stamp = re.search(r"-([0-9]{20})-[0-9a-f]{32}\.jsonl$", path)
        try:
            started = int(stamp[1]) / 1_000_000 if stamp else None
            if (legacy_header.get("session_id") == session_id
                    and legacy_header.get("run_id") != marker["run_id"]):
                started = float(legacy_header["ts"])
            if started is not None and started <= float(marker["finished_at"]):
                # A later run can finish with persistence disabled, leaving
                # only the marker and an older run's journal on disk.
                path = None
        except (KeyError, TypeError, ValueError):
            pass
    # Current markers include the exact error frame. Avoid opening a possibly
    # large journal merely to answer a status poll. A newer journal means the
    # marker belongs to an older run and cannot stand in for the latest one.
    if marker is not None:
        ident = marker.get("run_id")
        matching_path = (path is None or path.endswith("-" + str(ident) + ".jsonl")
                         or legacy_header.get("run_id") == ident)
        if matching_path and (marker["status"] != "error" or isinstance(marker.get("error"), dict)):
            return snapshot(ident, marker["status"], "finished_marker", marker.get("error"),
                            **{key: marker[key] for key in ("finished_at", "label", "model") if key in marker})
    if path is None:
        if marker is not None:
            return snapshot(marker.get("run_id"), marker.get("status"), "finished_marker")
        return None
    header = _log_header(path)
    if header.get("session_id") != session_id or (run_id is not None and header.get("run_id") != run_id):
        return None
    record = _read_log(path)
    if (record.get("session_id") != session_id or record.get("run_id") != header.get("run_id")
            or record.get("status") not in ("running", *_TERMINAL_STATUSES)):
        return None
    # A journal that ended while marked running is evidence of an unfinished
    # run, not evidence that a task is alive in this process. Startup recovery
    # may later record it as interrupted; this read does not change the log.
    state = "unknown" if record["status"] == "running" else record["status"]
    return snapshot(record["run_id"], state, "journal",
                    _terminal_error(record["events"]) if record["status"] == "error" else None,
                    label=record.get("label"), started_at=record.get("ts"))


# ---------------------------------------------------------------------------
# Lanes (the task queue)
# ---------------------------------------------------------------------------

class _Lane:
    def __init__(self, name: str):
        self.name = name
        self.active: int = 0
        self.waiting: List[_Run] = []
        self.cond: Optional[asyncio.Condition] = None

    def _condition(self) -> asyncio.Condition:
        if self.cond is None:
            self.cond = asyncio.Condition()
        return self.cond

    @property
    def limit(self) -> int:
        key = "agent_queue_local_concurrency" if self.name == "local" else f"agent_queue_{self.name}_concurrency"
        # The Sparks serve several sequences at once (vLLM batching); they get
        # their own lane instead of sharing the PC GPUs' one-at-a-time lane.
        fallback = {"local": 1, "sparks": 8}.get(self.name, 0)
        try:
            v = int(_setting(key, fallback) or 0)
        except (TypeError, ValueError):
            v = fallback
        return v  # 0 = unlimited

    def positions(self) -> Dict[str, int]:
        return {r.run_id: i + 1 for i, r in enumerate(self.waiting)}

    async def acquire(self, run: _Run) -> bool:
        """Wait for a slot; True when one was taken (and has to be released).
        A run paused while it waits leaves the queue without one: it goes on
        only to its first safe point, which ends it before it asks a model."""
        limit = self.limit
        if limit <= 0:
            return False
        cond = self._condition()
        self.waiting.append(run)
        try:
            async with cond:
                while True:
                    if run.pause_requested:
                        self.waiting.remove(run)
                        run.queued_position = 0
                        self._broadcast_positions()
                        cond.notify_all()
                        return False
                    if self.active < limit and self.waiting and self.waiting[0] is run:
                        self.waiting.pop(0)
                        self.active += 1
                        run.queued_position = 0
                        _publish(run, "data: " + json.dumps({"type": "queue_status", "queued": False, "position": 0, "lane": self.name}) + "\n\n")
                        self._broadcast_positions()
                        return True
                    pos = self.waiting.index(run) + 1 if run in self.waiting else 0
                    if pos != run.queued_position:
                        run.queued_position = pos
                        ahead = [r.label for r in self.waiting[: pos - 1]] if pos > 1 else []
                        _publish(run, "data: " + json.dumps({
                            "type": "queue_status", "queued": True, "position": pos, "lane": self.name,
                            "active": self.active, "ahead": ahead[:5],
                        }) + "\n\n")
                    await cond.wait()
        except BaseException:
            if run in self.waiting:
                self.waiting.remove(run)
            run.queued_position = 0
            async with cond:
                cond.notify_all()
            raise

    def _broadcast_positions(self) -> None:
        for i, r in enumerate(self.waiting):
            pos = i + 1
            if r.queued_position != pos:
                r.queued_position = pos
                _publish(r, "data: " + json.dumps({"type": "queue_status", "queued": True, "position": pos,
                                                   "lane": self.name, "active": self.active}) + "\n\n")

    async def nudge(self) -> None:
        """Have every waiting run look again at whether it still waits."""
        cond = self._condition()
        async with cond:
            cond.notify_all()

    async def prioritize(self, run_id: str) -> bool:
        """ACT-05: move a still-waiting run to the front of this lane's FIFO
        queue. Reuses `waiting` — the same list `acquire()` already treats as
        the queue's one authority — instead of a parallel priority store
        (COMUN rule 4). A run no longer in `waiting` (already admitted, or
        finished/stopped) has nothing left to reorder, so this returns False
        rather than inventing an effect for it."""
        cond = self._condition()
        async with cond:
            for i, r in enumerate(self.waiting):
                if r.run_id == run_id:
                    if i > 0:
                        self.waiting.pop(i)
                        self.waiting.insert(0, r)
                        self._broadcast_positions()
                        cond.notify_all()
                    return True
            return False

    async def release(self, run: _Run) -> None:
        if self.limit <= 0 and self.active == 0:
            return
        cond = self._condition()
        async with cond:
            self.active = max(0, self.active - 1)
            cond.notify_all()


_LANES: Dict[str, _Lane] = {}


def _lane(name: Optional[str]) -> Optional[_Lane]:
    if not name:
        return None
    lane = _LANES.get(name)
    if lane is None:
        lane = _Lane(name)
        _LANES[name] = lane
    return lane


def queue_snapshot() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for name, lane in _LANES.items():
        out[name] = {"active": lane.active, "limit": lane.limit,
                     "waiting": [{"run_id": r.run_id, "label": r.label, "position": i + 1} for i, r in enumerate(lane.waiting)]}
    return out


async def prioritize_run(run_id: str) -> bool:
    """ACT-05: bump a queued run to the front of its lane. Looked up by
    `run_id` (opaque per-turn identity), not session id, because a session
    id is reused across turns and a stale one could silently prioritize the
    wrong run. Returns False for a run that is not currently waiting (running
    already, or unknown) — see `_Lane.prioritize`."""
    for run in list(_RUNS.values()):
        if run.run_id == run_id and run.status == "running" and run.lane:
            lane = _lane(run.lane)
            if lane is not None:
                return await lane.prioritize(run_id)
    return False


def _ledger_run_event(session_id: str, run: _Run, state: Optional[str]) -> None:
    """Causal record of the run's own transitions (src/exec_ledger.py). Never
    raises: the ledger is a record, not a precondition of the run."""
    try:
        from src import exec_ledger
        if state is None:
            exec_ledger.run_started(run.run_id, session_id, label=run.label, model=run.model)
        else:
            exec_ledger.run_state(run.run_id, session_id, state, reason=run.cancel_requested or "")
    except Exception:  # noqa: BLE001
        logger.debug("exec ledger run event skipped", exc_info=True)


async def _drain(session_id: str, run: _Run, agen: AsyncGenerator[str, None],
                 prev_task: Optional[asyncio.Task] = None, initial_wait_s: Optional[float] = None) -> None:
    """Drain the wrapped generator into the shared buffer and wake subscribers.

    Runs to completion regardless of subscribers.
    """
    subscribers_woken = False
    lane = _lane(run.lane)
    acquired = False
    from src.run_causality import bind_run, reset_run
    causal_token = bind_run(session_id, run.run_id, _effect_recorder=_EffectRecorder(run))

    def _wake_subscribers() -> None:
        nonlocal subscribers_woken
        if subscribers_woken:
            return
        subscribers_woken = True
        _wake_run_subscribers(run)

    # If this run replaced an in-flight one (rapid double-send), wait for that
    # one to fully finish first. Its CancelledError handler calls aclose(), which
    # persists its partial response — letting it complete before we start writing
    # keeps the two runs' session saves sequential instead of interleaved.
    async def _queued_source():
        nonlocal acquired
        try:
            if prev_task is not None and not prev_task.done():
                await asyncio.wait({prev_task})
            if lane is not None:
                acquired = await lane.acquire(run)
            async for event in agen:
                yield event
        finally:
            await agen.aclose()

    try:
        from src.llm_core import _sparks_initial_wait
        initial_wait = initial_wait_s
        if initial_wait is None:
            initial_wait = _sparks_initial_wait(run.endpoint_url) if run.endpoint_url else None
        events = _queued_source()
        if initial_wait is not None:
            from src.first_token_deadline import bounded
            _publish(run, "data: " + json.dumps({"type": "initial_response_budget",
                     "seconds": _sparks_initial_wait(run.endpoint_url) if run.endpoint_url else initial_wait,
                     "remaining_seconds": initial_wait,
                     "scope": "admission_context_queue_first_response"}) + "\n\n")
            def timeout_phase():
                if run.phase == "queued":
                    return "queue"
                if run.phase in {"waiting_model", "loading_model"}:
                    return "model"
                return "preparation"
            events = bounded(events, initial_wait, phase=timeout_phase)
        _ended_paused = False
        async for ev in events:
            if _is_cancelled_frame(ev):
                # One terminal cancellation per run: a cooperative frame from the
                # loop and the CancelledError handler below must not both publish.
                if run.cancel_published:
                    continue
                run.cancel_published = True
            _publish(run, ev)
            # Named and typed terminal errors remain failures even when the
            # generator subsequently ends normally (or emits [DONE]).
            try:
                payload = json.loads(ev.split("data:", 1)[1].strip())
            except (ValueError, IndexError):
                payload = None
            event_name = ev.partition("\n")[0].partition(":")
            if ((event_name[0] == "event" and event_name[2].strip() == "error")
                    or (isinstance(payload, dict) and payload.get("type") == "error")):
                run.status = "error"
            # UX-04: stream_agent_loop's `pending_pause` break emits exactly
            # this event right before ending the generator normally -- same
            # shape as every other typed SSE event this loop already checks
            # by substring (see _observe_activity below), so a plain
            # generator "done" is told apart from "paused at a safe point,
            # resumable" without agent_runs reaching into the loop's
            # internals.
            if '"type": "paused"' in ev:
                _ended_paused = True
        if run.status == "running":
            run.status = "waiting_user" if _ended_paused else "done"
    except asyncio.CancelledError:
        run.status = "stopped"
        # Closing the stream alone looks like a successful answer to clients.
        # Publish before cleanup/waking subscribers so replay carries the same
        # terminal outcome as a client that was connected when Stop arrived.
        _publish_cancelled(run)
        # Let the wrapped generator's own CancelledError handler run (it saves
        # the partial response to the session).
        try:
            await agen.aclose()
        except Exception:
            pass
        # A rapid third replacement can cancel this task while it is still
        # waiting for its predecessor. Close this run's subscribers promptly,
        # but keep the task alive until the predecessor finishes so the next
        # run still observes the transitive session-save ordering barrier.
        _wake_subscribers()
        if prev_task is not None and not prev_task.done():
            try:
                await asyncio.shield(prev_task)
            except (asyncio.CancelledError, Exception):
                pass
    except Exception as e:
        logger.error("[agent-run] %s failed: %s", session_id, e, exc_info=True)
        run.status = "error"
        _publish(
            run,
            "event: error\n"
            f"data: {json.dumps({'error': 'Agent run failed before completion.', 'status': 500})}\n\n",
        )
        _publish(run, "data: [DONE]\n\n")
    finally:
        reset_run(causal_token)
        if lane is not None and acquired:
            try:
                await lane.release(run)
            except Exception:
                pass
        if run.log is not None:
            try:
                run.log.finish(run.status if run.status != "running" else "done")
            except Exception:
                pass
        _ledger_run_event(session_id, run, run.status if run.status != "running" else "done")
        _tell_ended(session_id, run)
        agent_loop_state.finish(run.loop, run.status if run.status != "running" else "done")
        _drop_unread_steers(session_id, run)
        # Wake every subscriber with the end sentinel so their SSE closes.
        _wake_subscribers()
        # CMP-05: record the durable marker BEFORE the eviction timer is even
        # armed — this is the one place `run.status` is already final,
        # independent of whether/when `_schedule_evict` later frees `run`
        # from memory. No-op for `waiting_user` (not a terminal state).
        _record_finished_marker(session_id, run)
        if _RUNS.get(session_id) is run:
            _dock_presence(session_id, "idle")
        # Run is terminal — arm the grace timer so it (and its buffer) is
        # eventually freed even if nobody ever reconnects. subscribe() cancels
        # this on connect and re-arms on disconnect.
        _schedule_evict(session_id, run)


def _tell_ended(session_id: str, run: _Run) -> None:
    """The Hub, which was told that this turn began (src/turn_receipt.py), hears that it is over."""
    try:
        from src import turn_receipt
        turn_receipt.emit_turn_ended(session_id, run.run_id, run.status)
    except Exception:  # noqa: BLE001
        logger.debug("turn end not told", exc_info=True)


def _dock_presence(session_id: str, state: str) -> None:
    """Tell the app docked beside the chat that a turn started (`thinking`) or ended (`idle`)."""
    try:
        from src import app_dock
        app_dock.presence(session_id, state)
    except Exception:
        pass


def start(session_id: str, agen: AsyncGenerator[str, None], lane: Optional[str] = None, label: str = "",
          model: str = "", endpoint_url: str = "", initial_wait_s: Optional[float] = None, prompt: str = "") -> _Run:
    """Start a detached run draining `agen` for a session. If a run is already in
    flight for this session (e.g. a rapid double-send), it's cancelled first.

    `lane` puts the run in a FIFO queue shared by every run of that lane
    (see _Lane); None runs immediately. `label` is what other queued chats see
    as "ahead of you". `prompt` is the person's message, which the agent loop
    reads to judge the answer's language and any format asked for."""
    prev = _RUNS.get(session_id)
    prev_task: Optional[asyncio.Task] = None
    if prev:
        if prev.task and not prev.task.done():
            # A task cancelled before its first instruction never enters
            # _drain(), so its except/finally blocks cannot update status or
            # wake a response already bound to this exact run. Terminalize it
            # synchronously before cancelling; _drain's cleanup is idempotent
            # when the task had already started.
            if prev.status == "running":
                prev.status = "stopped"
                # Its subscribers wake now, before the task's own cancellation
                # handler runs: give them the terminal frame first, or they end
                # on a closed stream (seen on Windows, where the handler ran
                # after the subscriber had already returned).
                _publish_cancelled(prev)
                _wake_run_subscribers(prev)
            prev.task.cancel()
            prev_task = prev.task   # new run awaits this before it starts writing
        if prev.evict_task and not prev.evict_task.done():
            try:
                prev.evict_task.cancel()
            except RuntimeError:
                pass  # its event loop is gone (a second app lifespan in this process)
        # Distinct run files let the old drain record its own final state.
        # A task cancelled before entering _drain still needs a terminal log.
        if prev.log is not None and prev.task is not None:
            if prev.task.done():
                # A finished task would schedule the callback on its own loop,
                # which may already be closed; finishing the log now is the same.
                try:
                    prev.log.finish(prev.status)
                except Exception:
                    pass
            else:
                prev.task.add_done_callback(lambda _task, old=prev: old.log.finish(old.status))
    run = _Run(lane=lane, label=label)
    run.model = str(model or "")
    run.endpoint_url = str(endpoint_url or "")
    run.loop = agent_loop_state.begin(session_id, run.run_id, run.started_at, prompt=str(prompt or ""))
    _RUNS[session_id] = run
    _dock_presence(session_id, "thinking")
    if persistence_enabled():
        try:
            run.log = _RunLog(session_id, run)
        except Exception as e:
            logger.debug("[agent-run] log init failed: %s", e)
            run.log = None
    _ledger_run_event(session_id, run, None)
    run.task = asyncio.create_task(_drain(session_id, run, agen, prev_task, initial_wait_s))
    return run


async def subscribe(
    session_id: str,
    expected_run: Optional[_Run] = None,
    from_sequence: Optional[int] = None,
) -> AsyncGenerator[str, None]:
    """Replay the run's buffer from the start, then stream live until it ends.
    Safe to call repeatedly (reconnect) and from multiple clients at once.

    ``expected_run`` binds a lazy StreamingResponse body to the same run whose
    identity was put in its response headers. Without that binding, a rapid
    replacement between response construction and body iteration could replay
    the replacement run under the prior run's identity.

    from_sequence is the last wire sequence the caller has seen. Progress
    replacements get new sequences in the same replay slot, so a reconnect
    starts at the first retained sequence after that cursor. An out-of-range
    cursor is clamped so it cannot hide later events.
    """
    run = expected_run or _RUNS.get(session_id)
    if run is None:
        return
    q: asyncio.Queue = asyncio.Queue(maxsize=1)
    run.subscribers.add(q)            # register BEFORE replaying so nothing is missed
    # A live subscriber is connected — don't let a pending grace timer evict
    # the run out from under it mid-replay.
    if run.evict_task and not run.evict_task.done():
        run.evict_task.cancel()
    try:
        last_sequence = run.buffer_sequences[-1] if run.buffer_sequences else 0
        cursor = max(0, min(int(from_sequence or 0), last_sequence))
        next_slot = bisect_right(run.buffer_sequences, cursor)
        finished = run.status != "running"
        heartbeat_idx = 0
        while True:
            # Only the last slot can be replaced. If it changed after we
            # yielded it, catch that revision before reading any newer slots.
            if next_slot and run.buffer_sequences[next_slot - 1] > cursor:
                next_slot -= 1
            if next_slot < len(run.buffer):
                cursor = run.buffer_sequences[next_slot]
                ev = run.buffer[next_slot]
                next_slot += 1
                yield ev
                continue
            if finished:
                break
            try:
                slot, _, _ = await asyncio.wait_for(q.get(), timeout=10.0)
                q.task_done()
                finished = slot is None
            except asyncio.TimeoutError:
                # Keep slow local models/proxies alive while they prefill before
                # the first token. This is a visible sign of life as well as an
                # HTTP keepalive: the UI can now distinguish a 90-second model
                # prefill from a dead connection, and can retain the last known
                # phase while the user moves between conversations.
                if run.status == "running":
                    heartbeat_idx += 1
                    heartbeat = {
                        "type": "run_activity",
                        "data": await _heartbeat_snapshot(session_id, run),
                        "heartbeat": heartbeat_idx,
                        # OBS-01/ARCH-01: same additive fields _publish stamps
                        # on every buffered event; a heartbeat is synthesized
                        # here rather than drained from the buffer, so it
                        # needs its own copy rather than passing through
                        # _augment_sse_fields.
                        "trace_id": run.run_id,
                        "schema_version": api_version.API_VERSION,
                    }
                    yield "data: " + json.dumps(heartbeat, ensure_ascii=False) + "\n\n"
                else:
                    finished = True
    finally:
        run.subscribers.discard(q)
        # Last subscriber gone on a finished run — (re)arm eviction so the
        # buffer doesn't linger indefinitely.
        if not run.subscribers and run.status != "running":
            _schedule_evict(session_id, run)


def stop(session_id: str, expected_run_id: Optional[str] = None) -> bool:
    """Cancel the matching in-flight run (which saves its partial output).

    A stale browser may issue Stop after another tab has replaced the session's
    run. Once the caller knows its opaque run identity, fail closed rather than
    cancelling that newer run.

    Thin wrapper over `stop_with_reason` for every pre-existing caller that
    only wants the bool. See `stop_with_reason` for WHY a call returned
    False (BUG-STOP-01: the route layer needs the reason to stop reporting a
    bare `stopped: false` when the run WAS there but the id didn't match).
    """
    return stop_with_reason(session_id, expected_run_id)[0]


def stop_with_reason(session_id: str, expected_run_id: Optional[str] = None) -> Tuple[bool, str]:
    """Same as `stop`, plus a machine-readable reason for the route layer to
    surface instead of a bare `False` (BUG-STOP-01, item 3): the caller can
    then tell the person "no live run for this session" from "the run you
    were watching already ended" from "your Stop reached the run" -- three
    very different situations a plain bool cannot distinguish.

    Sets `run.cancel_requested` BEFORE calling `task.cancel()` whenever a
    matching, live run is found -- authoritative for the round loop to poll
    even if asyncio's own cancellation delivery is ever delayed (a blocking
    call, a nested task boundary): the flag does not depend on where in the
    turn the CancelledError actually lands.
    """
    run = _RUNS.get(session_id)
    if run is None:
        return False, "no_active_run"
    if not expected_run_id:
        return False, "no_run_id_supplied"
    if run.run_id != expected_run_id:
        return False, "run_id_mismatch"
    if not run.task or run.task.done():
        return False, "run_already_finished"
    run.cancel_requested = "task_cancelled"
    run.task.cancel()
    return True, "cancelled"


def is_cancel_requested(session_id: str, expected_run_id: Optional[str] = None) -> Optional[str]:
    """BUG-STOP-01: the authoritative, polled cancellation check the round
    loop uses at every safe point (top of round, before every tool call,
    before every auto-continue extension, inside empty-round nudges and
    inside every recovery-ladder step). Returns the cancellation reason
    string once `stop_with_reason`/`stop` has flagged this exact run, else
    None. `expected_run_id`, when given, guards against a loop instance that
    outlives its own run being fooled by a *different*, later run of the
    same session that also got cancelled -- mirrors every other
    `expected_run_id` check in this module."""
    run = _RUNS.get(session_id)
    if run is None:
        return None
    if expected_run_id and run.run_id != expected_run_id:
        return None
    return run.cancel_requested


# ---------------------------------------------------------------------------
# UX-04 -- pause, steer and "send after" for the MAIN session turn.
#
# Fail-closed the same way `stop()` does: `expected_run_id`, when given, must
# match the CURRENT run or nothing happens -- a stale tab must not pause/steer
# a run that already replaced its own. Unlike `stop()`, a bare call with no id
# is accepted here (the pause/steer/queue buttons only ever show while a
# specific run is on screen, so the caller has an id; callers that don't care
# which run -- tests, an internal trigger -- can omit it deliberately).
# ---------------------------------------------------------------------------

def request_pause(session_id: str, expected_run_id: Optional[str] = None) -> bool:
    """Ask a running turn to stop at its next safe point (see
    ``stream_agent_loop``'s ``pending_pause``) instead of finishing every
    round. Returns False when there is nothing running to pause."""
    run = _RUNS.get(session_id)
    if run is None or run.status != "running":
        return False
    if expected_run_id and run.run_id != expected_run_id:
        return False
    run.pause_requested = True
    lane = _LANES.get(run.lane) if run.queued_position > 0 else None
    if lane is not None:
        # Nothing of its own is running yet: it leaves the queue now instead of
        # waiting for its turn only to stop.
        try:
            asyncio.get_running_loop().create_task(lane.nudge())
        except RuntimeError:
            pass
    return True


def take_pause_request(session_id: str) -> bool:
    """Consume (and clear) a pending pause. Called once per round by the
    loop's `pending_pause` callable; clearing it here means a turn resumed
    after a pause does not immediately repause itself."""
    run = _RUNS.get(session_id)
    if run is None or not run.pause_requested:
        return False
    run.pause_requested = False
    return True


#: One limit for the queue, its receipt and the route (src/steering_journal.py).
STEER_TEXT_MAX = 100_000


def queue_steer_receipt(session_id: str, text: str, source: str = "user",
                        expected_run_id: Optional[str] = None,
                        owner: str = "", client_steer_id: str = "") -> Optional[Dict[str, Any]]:
    """Queue an instruction that is injected as a user message at the turn's
    next safe point (mirrors `subagent_tools.steer_worker`, for the main
    session run instead of a delegated worker). Returns a receipt that says
    what happened to it so far -- ``queued`` means accepted into the queue,
    not read -- or None when nothing was queued."""
    text = str(text or "").strip()
    if not text:
        return None
    run = _RUNS.get(session_id)
    if run is None or run.status != "running":
        return None
    if expected_run_id and run.run_id != expected_run_id:
        return None
    source = "supervisor" if source == "supervisor" else "user"
    entry: Dict[str, Any] = {"text": text[:STEER_TEXT_MAX], "source": source}
    if client_steer_id:
        # The client's own name for this instruction, echoed in its stream
        # event and saved message so the client can tell it from same words.
        entry["client_steer_id"] = client_steer_id
    run.steer_queue.append(entry)
    receipt = _journal_steer(session_id, run, text[:STEER_TEXT_MAX], source, "steer", owner)
    run.steer_receipts.append({"id": receipt["receipt_id"], "text": text[:STEER_TEXT_MAX], "state": "queued", "owner": owner})
    return receipt


def queue_steer(session_id: str, text: str, source: str = "user",
                 expected_run_id: Optional[str] = None) -> bool:
    """Bool form of `queue_steer_receipt` (queue admission only)."""
    return queue_steer_receipt(session_id, text, source, expected_run_id) is not None


def _journal_steer(session_id: str, run: _Run, text: str, source: str, mode: str, owner: str) -> Dict[str, Any]:
    try:
        from src import steering_journal
        return steering_journal.queued(session_id, run.run_id, owner=owner, text=text, source=source, mode=mode)
    except Exception:  # noqa: BLE001 - the queue works without the journal; the receipt says so
        logger.debug("steering journal write skipped", exc_info=True)
        import uuid as _uuid
        return {"receipt_id": _uuid.uuid4().hex, "state": "queued", "mode": mode, "durable": False}


def _steer_transition(run: _Run, session_id: str, text: str, frm: str, to: str, reason: str = "") -> None:
    for rec in run.steer_receipts:
        if rec["state"] == frm and rec["text"] == text:
            rec["state"] = to
            try:
                from src import steering_journal
                steering_journal.transition(rec["id"], to, session_id=session_id, run_id=run.run_id,
                                            owner=rec.get("owner", ""), reason=reason, mode="steer")
            except Exception:  # noqa: BLE001
                logger.debug("steering journal transition skipped", exc_info=True)
            return


def _drop_unread_steers(session_id: str, run: _Run) -> None:
    """A run ended: a steer it never read is dropped with a reason, not lost."""
    for rec in run.steer_receipts:
        if rec["state"] in ("queued", "drained"):
            frm = rec["state"]
            rec["state"] = "dropped"
            try:
                from src import steering_journal
                steering_journal.transition(
                    rec["id"], "dropped", session_id=session_id, run_id=run.run_id, owner=rec.get("owner", ""),
                    reason="run_ended_before_it_was_read" if frm == "queued" else "run_ended_before_it_was_applied",
                    mode="steer")
            except Exception:  # noqa: BLE001
                logger.debug("steering journal drop skipped", exc_info=True)


def peek_steers(session_id: str) -> bool:
    """True when a live turn has a steer waiting, without draining it."""
    run = _RUNS.get(session_id)
    return bool(run is not None and run.steer_queue)


def take_steers(session_id: str) -> List[Dict[str, str]]:
    """Drain the steer queue -- what `pending_user_messages` hands the loop
    at its next safe point. Mirrors `subagent_tools.pending_steers`."""
    run = _RUNS.get(session_id)
    if run is None:
        return []
    out, run.steer_queue = list(run.steer_queue), []
    for entry in out:
        _steer_transition(run, session_id, str(entry.get("text") or ""), "queued", "drained")
    return out


def queue_send_after_receipt(session_id: str, text: str, source: str = "user",
                             expected_run_id: Optional[str] = None, owner: str = "") -> Optional[Dict[str, Any]]:
    """Hold a message for delivery as a NEW turn once this one ends. The
    receipt is ``queued`` until the client claims and sends it."""
    text = str(text or "").strip()
    if not text:
        return None
    run = _RUNS.get(session_id)
    if run is None or run.status != "running":
        return None
    if expected_run_id and run.run_id != expected_run_id:
        return None
    source = "supervisor" if source == "supervisor" else "user"
    run.send_after_queue.append({"text": text[:STEER_TEXT_MAX], "source": source})
    return _journal_steer(session_id, run, text[:STEER_TEXT_MAX], source, "send_after", owner)


def queue_send_after(session_id: str, text: str, source: str = "user",
                      expected_run_id: Optional[str] = None) -> bool:
    """Queue a message for delivery as a NEW turn once this one ends ("send
    after" / "Enviar despues") -- unlike `queue_steer`, this is never injected
    into the live turn, so it cannot alter work already in flight."""
    return queue_send_after_receipt(session_id, text, source, expected_run_id) is not None


def take_send_after(session_id: str) -> List[Dict[str, str]]:
    """Drain the "send after" queue. Called by the route layer once a run has
    ended, to actually deliver the queued message as the next chat turn."""
    run = _RUNS.get(session_id)
    if run is None:
        return []
    out, run.send_after_queue = list(run.send_after_queue), []
    return out


def pending_send_after_count(session_id: str) -> int:
    run = _RUNS.get(session_id)
    return len(run.send_after_queue) if run is not None else 0


def tools_ran(session_id: str, run: Optional[_Run] = None) -> List[str]:
    """TASK-04: the tool names a run's buffer shows a `tool_start` for so
    far -- `what_ran_before` on a cancellation response. Reads the replay
    buffer already kept for reconnects; adds nothing new to persist."""
    r = run or _RUNS.get(session_id)
    if r is None:
        return []
    names: List[str] = []
    for ev in r.buffer:
        idx = ev.find('"type": "tool_start"')
        if idx == -1:
            continue
        try:
            payload = json.loads(ev.split("data: ", 1)[1])
        except Exception:
            continue
        tool = payload.get("tool")
        if tool:
            names.append(str(tool))
    return names


def _cancel_anywhere(task: "asyncio.Task") -> bool:
    """Cancel `task` from whatever thread we are on.

    FastAPI runs `def` routes in a threadpool, and asyncio tasks are not
    thread-safe: a bare `task.cancel()` from there can be lost. Hop through the
    task's own loop when we are not already on it.
    """
    try:
        loop = task.get_loop()
    except Exception:                                     # pragma: no cover
        loop = None
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if loop is not None and running is not loop:
        try:
            loop.call_soon_threadsafe(task.cancel)
            return True
        except RuntimeError:                              # loop already closed
            return False
    task.cancel()
    return True


def stop_for_session(session_id: str, reason: str = "session_deleted") -> bool:
    """Stop whatever run `session_id` currently has, without knowing its run_id.

    `stop()` stays fail-closed on purpose: a stale browser tab must never cancel
    the run that replaced its own. A server-side caller that is DESTROYING the
    session has no such ambiguity — there is no newer run left to protect — so
    it gets this explicit entry point instead of a relaxed `stop()`.

    Deleting a chat used to leave its run executing tools and writing files: it
    kept its queue-lane slot (with `agent_queue_local_concurrency=1` that blocks
    every other chat) and was unreachable from the UI, because /api/chat/activity
    and /api/chat/stop 404 once the session is gone.

    Returns True when there was something to stop. Safe to call off the event
    loop.
    """
    was_busy = session_id in _EXTERNAL_BUSY      # a sub-agent worker chat
    run = _RUNS.pop(session_id, None)
    clear_busy(session_id)
    _INTERRUPTED.pop(session_id, None)
    # A delegate_agents worker chat has no detached run of its own: its work
    # is a task inside the parent's tool call. Clearing the busy flag alone
    # left that task running (writing files) and unstoppable — the worker
    # endpoints 404 once the session is gone.
    worker_stopped = False
    try:
        from src.agent_tools.subagent_tools import stop_worker
        worker_stopped = stop_worker(session_id)
    except Exception as exc:                          # pragma: no cover - best effort
        logger.debug("[agent-run] could not stop worker %s: %s", session_id, exc)
    if worker_stopped:
        logger.info("[agent-run] sub-agent worker of session %s stopped (%s)", session_id, reason)
    if run is None:
        return was_busy or worker_stopped
    was_running = run.status == "running"
    if was_running:
        run.status = "stopped"
    # Close the replay log with a terminal status: the session is gone, so a
    # restart must not "recover" it into a chat that no longer exists.
    if run.log is not None:
        try:
            run.log.finish("stopped")
        except Exception:                                 # pragma: no cover
            pass
    if run.task is not None and not run.task.done():
        _cancel_anywhere(run.task)
    if run.evict_task is not None and not run.evict_task.done():
        _cancel_anywhere(run.evict_task)
    logger.info("[agent-run] run of session %s stopped (%s)", session_id, reason)
    return True


# ---------------------------------------------------------------------------
# Recovery after a restart
# ---------------------------------------------------------------------------

_INTERRUPTED: Dict[str, Dict[str, Any]] = {}
INTERRUPTED_NOTE = "[Interrupted: Faustus was restarted while this task was running. What it had produced is kept above; send \"continue\" to pick it up.]"


def _unknown_effects_note(unknown_effects: List[Dict[str, Any]]) -> str:
    """A05: appended to INTERRUPTED_NOTE when the recovered run left one or
    more `tool_effect` calls stuck at "pending" -- see `_partial_from_events`.
    Kept a separate sentence (not folded into INTERRUPTED_NOTE's own text) so
    the base note's wording, and the one existing test asserting it verbatim
    (tests/test_agent_runs_queue_persist.py), never has to change for a run
    that has no unknown effect at all."""
    named = ", ".join(
        f"{e.get('tool', '?')} ({e.get('call_id', '?')})" for e in unknown_effects
    )
    return (
        "[These calls may already have taken effect and were NOT retried: "
        f"{named}. Do not repeat them without checking first.]"
    )


#: Event lines recovery never reads (`_partial_from_events` skips them): the
#: reasoning deltas and the heartbeats are most of a long run's log. Matched
#: on the raw line, before any JSON is parsed.
_RECOVERY_SKIP = ('\\"thinking\\": true', '\\"type\\": \\"run_activity\\"',
                  '\\"type\\": \\"context_packet\\"', '\\"type\\": \\"context_ledger\\"')


def _read_log(path: str, *, for_recovery: bool = False) -> Dict[str, Any]:
    """Parse a run log: {"status", "run_id", "events": [ev...], "ts", "label"}.

    `for_recovery` drops the events recovery never uses before parsing them:
    an exam run killed after four hours left 53 MB of log, and parsing all of
    it held the 7006's startup for two and a half minutes (26-09)."""
    events: Dict[int, str] = {}
    status = None
    meta: Dict[str, Any] = {}
    effect_recovery = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                if for_recovery and any(marker in line for marker in _RECOVERY_SKIP):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj.get("effect_recovery"), dict):
                    effect_recovery = obj["effect_recovery"]
                if "status" in obj:
                    status = obj["status"]
                    if obj["status"] == "running":
                        meta = obj
                    continue
                seq = obj.get("seq")
                if isinstance(seq, int) and isinstance(obj.get("ev"), str):
                    events[seq] = obj["ev"]
    except OSError:
        return {"status": "unreadable", "events": []}
    ordered = [events[k] for k in sorted(events)]
    return {"status": status, "events": ordered,
            **({"effect_recovery": effect_recovery} if effect_recovery else {}),
            **{k: meta.get(k) for k in ("run_id", "ts", "lane", "label", "session_id")}}


def _partial_from_events(events: List[str]) -> Dict[str, Any]:
    text_parts: List[str] = []
    tool_events: List[Dict[str, Any]] = []
    metrics = None
    saved = False
    # A05: call_id -> {call_id, tool, idempotency_key} for every `tool_effect`
    # seen with state="pending"; popped the moment a "confirmed"/"failed" for
    # the SAME call_id shows up. Whatever remains once every event has been
    # walked reached "pending" and never resolved -- an unknown_effect.
    # Explicit partial/unknown replies retain the same protection and their
    # original status; unknown future event states cannot clear that fence.
    _pending_effects: Dict[str, Dict[str, Any]] = {}
    for ev in events:
        if not ev.startswith("data: ") or ev.startswith("data: [DONE]"):
            continue
        try:
            d = json.loads(ev[6:])
        except ValueError:
            continue
        if "delta" in d and not d.get("type"):
            if not d.get("thinking"):
                text_parts.append(str(d["delta"]))
        elif d.get("type") == "tool_output":
            # CALL-05: the call transported cleanly (its tool_output event
            # made it into the run's own replay log) but that says nothing
            # about whether the ACTION succeeded — a non-zero exit_code or a
            # `blocked` refusal is exactly the "a successful transport can
            # still carry a functional error" case the typed contract exists
            # for (src/tool_result.py, lote 62). Reading `exit_code` here ad
            # hoc (as this line did before) and calling it "done" the moment
            # the event merely existed is the bug CALL-05 names: a step's
            # recovered/traced status now comes from the SAME classifier
            # `execute_tool_block` (src/tool_execution.py) already runs on
            # every tool result, not a second, independent reading of the
            # same two fields.
            from src.tool_result import normalize_tool_result
            _typed = normalize_tool_result(d)
            tool_events.append({"tool": d.get("tool"), "command": str(d.get("command") or "")[:400],
                                "output": str(d.get("output") or "")[:1500], "exit_code": d.get("exit_code"),
                                "status": _typed.status})
        elif d.get("type") == "metrics":
            metrics = d.get("data")
        elif d.get("type") == "message_saved":
            saved = True
        elif d.get("type") == "tool_effect":
            call_id = str(d.get("call_id") or "")
            if not call_id:
                continue
            if d.get("state") in {"pending", "partial", "unknown"}:
                _pending_effects[call_id] = {
                    "call_id": call_id,
                    "tool": d.get("tool"),
                    "idempotency_key": d.get("idempotency_key"),
                    **({"state": d["state"]} if d["state"] != "pending" else {}),
                    **({"result_status": d["result_status"]} if d.get("result_status") else {}),
                    **({"uncertainty": d["uncertainty"]} if d.get("uncertainty") else {}),
                }
            elif d.get("state") in {"confirmed", "failed"}:
                _pending_effects.pop(call_id, None)
    unknown_effects = list(_pending_effects.values())
    return {"text": "".join(text_parts), "tool_events": tool_events[:60], "metrics": metrics, "saved": saved,
            "unknown_effects": unknown_effects}


# ---------------------------------------------------------------------------
# OBS-01: reconstruct everything one tool call produced, from the one id all
# three stores already carry.
# ---------------------------------------------------------------------------
#
# `_observability_fields` above already stamps every SSE event of a run with
# `trace_id`/`step_id`; `src/agent_loop.py` already puts the call's own
# `call_id` (the provider's native id, or the `call_{round}_{index}`
# fallback — see tests/test_obs_call_id.py) on its tool_start/tool_progress/
# tool_output events; `src/artifact_store.py::persist` and
# `src/command_guard.py::append_receipt` now take the SAME `call_id` and
# fold it into an artifact's manifest row and a command_guard receipt
# respectively (both additive, optional — neither call site is in this
# lot's file list). What was still missing is the one function that walks
# from a `call_id` back out to all three: today that meant grepping the
# event stream, the artifact manifest table, and the receipts log by hand,
# in three different formats, in three different files. `trace_for_call`
# is that function; wiring it behind an HTTP route (if the caller wants one)
# is integration's job, not this module's — see the lot report.

#: Bound on how many persisted run logs a session-less lookup scans, so one
#: call to `trace_for_call` can never become unbounded disk work on an
#: instance with years of `data/runs/*.jsonl` history. Ordered by mtime
#: (newest first) before the cap is applied, so a recent call_id is found
#: long before an ancient one would be missed.
_TRACE_SCAN_MAX_FILES = 200


def _trace_log_paths(session_id: Optional[str]) -> List[str]:
    if session_id:
        live = _RUNS.get(session_id)
        if live is not None:
            return [live.log.path] if live.log and os.path.isfile(live.log.path) else []
        path = _log_path(session_id)
        return [path] if os.path.isfile(path) else []
    d = _runs_dir()
    try:
        names = [n for n in os.listdir(d) if n.endswith(".jsonl")]
    except OSError:
        return []

    def _mtime(name: str) -> float:
        try:
            return os.path.getmtime(os.path.join(d, name))
        except OSError:
            return 0.0

    # Group new names before opening headers, so retained runs do not multiply
    # expensive Windows antivirus opens. Legacy requires one header per file.
    latest_names = {}
    legacy_names = []
    for name in names:
        match = re.fullmatch(r"run-([0-9a-f]{64})-([0-9]{20})-([0-9a-f]{32})\.jsonl", name)
        if match:
            key = match[1]
            if key not in latest_names or name > latest_names[key]:
                latest_names[key] = name
        else:
            legacy_names.append(name)
    candidates = list(latest_names.values()) + legacy_names
    candidates.sort(key=_mtime, reverse=True)
    latest = {}
    for name in candidates[:_TRACE_SCAN_MAX_FILES]:
        path = os.path.join(d, name)
        header = _log_header(path)
        sid = str(header.get("session_id") or name[:-6])
        namespace = hashlib.sha256(sid.encode("utf-8")).hexdigest()
        if name.startswith("run-"):
            if not header.get("session_id") or not name.startswith("run-" + namespace + "-"):
                continue
        elif namespace in latest_names:
            continue  # a newer file exists, even if its header is unreadable
        rank = _log_order(header)
        if sid not in latest or rank > latest[sid][0]:
            latest[sid] = (rank, path)
    return [entry[1] for entry in latest.values()]


def _receipt_for_call_id(call_id: str) -> Optional[Dict[str, Any]]:
    """The command_guard decision receipt for this call, or None — never a
    fabricated "allowed"/"blocked" guess when the log does not have it.
    Mirrors `command_guard.tail_receipts()`'s own read-only file scan (only
    the live log, not a rotated `.1`; a call_id old enough to have rotated
    out is a real "not found", not a bug in this function)."""
    try:
        from src import command_guard
        match: Optional[Dict[str, Any]] = None
        with open(command_guard._log_path(), "r", encoding="utf-8") as fh:
            for line in fh:
                if call_id not in line:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict) and str(record.get("call_id") or "") == call_id:
                    match = record  # keep scanning; the last (most recent) wins
        return match
    except OSError:
        return None
    except Exception:  # noqa: BLE001 - a trace lookup must never raise
        logger.debug("[trace_for_call] receipt lookup failed for %s", call_id, exc_info=True)
        return None


def _artifacts_for_call_id(call_id: str) -> List[Dict[str, Any]]:
    """Every artifact manifest row this call produced (ART-01's
    `artifact_manifests` table, `src/artifact_identity.py`), enriched with
    the occurrence's own label/kind/owner when that occurrence can still be
    resolved. An empty list is a real, expected answer — most calls never
    produce an artifact at all — not a failure."""
    try:
        from sqlalchemy import text as sql_text
        from core.database import engine
        with engine.connect() as conn:
            rows = conn.execute(sql_text(
                "SELECT id, occurrence_id, version, state, format, byte_size, "
                "sha256, generator, created_at_iso FROM artifact_manifests "
                "WHERE call_id=:cid ORDER BY created_at_iso"
            ), {"cid": call_id}).mappings().all()
    except Exception:
        # Covers both "the table does not exist yet" (no artifact has ever
        # been manifested on this instance) and a transient DB error -- OBS-01
        # must never break a trace lookup for a call that simply made none.
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        entry: Dict[str, Any] = {
            "occurrence_id": row["occurrence_id"], "manifest_id": row["id"],
            "version": row["version"], "state": row["state"],
            "format": row["format"] or "", "byte_size": row["byte_size"],
            "sha256": row["sha256"] or "", "generator": row["generator"] or "",
            "created_at": row["created_at_iso"],
        }
        try:
            from src import artifact_identity
            occ = artifact_identity.occurrence(row["occurrence_id"])
            if occ is not None:
                entry["label"] = occ.label
                entry["kind"] = occ.kind
                entry["owner"] = occ.owner
        except Exception:  # noqa: BLE001 - the manifest row alone is still useful
            logger.debug("[trace_for_call] occurrence lookup failed for %s",
                        row["occurrence_id"], exc_info=True)
        out.append(entry)
    return out


def trace_for_call(call_id: str, *, session_id: Optional[str] = None) -> Dict[str, Any]:
    """OBS-01: reconstruct everything ONE tool call produced, keyed by the
    `call_id` its event, its artifact (if any) and its command_guard receipt
    (if any) all already carry.

    `session_id` narrows the event search to one session's persisted run log
    (`data/runs/<session_id>.jsonl`, plus that session's live in-memory
    buffer if a run is still going); omitted, every currently-live run and
    every persisted run log under `_runs_dir()` is scanned, newest first,
    bounded by `_TRACE_SCAN_MAX_FILES`. A `call_id` this function cannot
    find anywhere in that window is reported as not found — never guessed
    at from a partial match, never a fabricated result.

    Returns a plain dict, never raises:
    - ``call_id``: the id looked up.
    - ``events``: the raw event payloads (dicts, already carrying
      ``trace_id``/``step_id`` per `_observability_fields`) that named this
      call_id, in the order they were produced — typically
      ``tool_start`` -> zero or more ``tool_progress`` -> ``tool_output``.
    - ``artifacts``: see `_artifacts_for_call_id`.
    - ``receipt``: see `_receipt_for_call_id`, or ``None``.
    - ``found``: True iff at least ONE of the three turned up something —
      so a caller can tell "nothing ever happened under this id" apart from
      "the event is here but the artifact/receipt legitimately isn't".
    """
    call_id = str(call_id or "").strip()
    if not call_id:
        return {"call_id": "", "events": [], "artifacts": [], "receipt": None, "found": False}

    events: List[Dict[str, Any]] = []
    seen_raw: set = set()

    def _collect(raw_events) -> None:
        for ev in raw_events or []:
            if not isinstance(ev, str) or not ev.startswith("data: ") or call_id not in ev:
                continue
            if ev in seen_raw:
                continue
            try:
                payload = json.loads(ev[6:])
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict) or str(payload.get("call_id") or "") != call_id:
                continue
            seen_raw.add(ev)
            events.append(payload)

    # Live, still-buffered runs first -- the freshest state for a call that
    # just happened and has not been persisted (or persistence is off).
    if session_id:
        _run = _RUNS.get(session_id)
        if _run is not None:
            _collect(_run.buffer)
    else:
        for _run in list(_RUNS.values()):
            _collect(_run.buffer)

    # Persisted logs -- what survives after a run ends or the process
    # restarts; also covers a session whose run already finished.
    for path in _trace_log_paths(session_id):
        _collect(_read_log(path).get("events"))

    receipt = _receipt_for_call_id(call_id)
    artifacts = _artifacts_for_call_id(call_id)

    return {
        "call_id": call_id,
        "events": events,
        "artifacts": artifacts,
        "receipt": receipt,
        "found": bool(events or artifacts or receipt),
    }


_PEEK_TAIL_BYTES = 64 * 1024


def _peek_status(path: str) -> Optional[str]:
    """The log's last status line, read from its tail only — or None when
    the tail holds none (then the caller reads the whole log). A finished
    exam run left 17 MB of events; parsing every line of every such log just
    to learn it was finished made the 7006 take three minutes to start
    (26-09). Status lines are the only lines with a "status" key, and the
    last one wins, exactly as in `_read_log`."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - _PEEK_TAIL_BYTES))
            tail = f.read().decode("utf-8", errors="replace")
    except OSError:
        return "unreadable"
    lines = tail.splitlines()
    if size > _PEEK_TAIL_BYTES and lines:
        lines = lines[1:]  # the first one may be cut in half
    for line in reversed(lines):
        line = line.strip()
        if not line.startswith('{"status"'):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and "status" in obj:
            return str(obj["status"]) if obj["status"] is not None else None
    return None


def _recover_terminal_effects(path: str, info: Dict[str, Any], effects: List[Dict[str, Any]],
                              session_manager) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Commit an uncertainty notice before acknowledging a terminal journal.

    True permits normal retention; False preserves the journal for retry.
    Terminal generation status is never rewritten or registered as active.
    """
    run_id, sid = info.get("run_id"), info.get("session_id")
    if not run_id or not sid:
        return False, None
    canonical = sorted(effects, key=lambda item: json.dumps(item, sort_keys=True))
    digest = hashlib.sha256(json.dumps({"run_id": run_id, "status": info["status"],
                                       "effects": canonical}, sort_keys=True).encode()).hexdigest()
    receipt = info.get("effect_recovery") or {}
    if receipt.get("run_id") == run_id and receipt.get("digest") == digest:
        return True, None
    if session_manager is None:
        return False, None
    try:
        session = session_manager.get_session(sid)
        if session is None:
            purge_session_logs(sid)  # deletion remains authoritative
            return False, None
        persist = getattr(session_manager, "persist_recovered_message", None)
        if not callable(getattr(type(session_manager), "persist_recovered_message", None)):
            return False, None  # best-effort save_sessions cannot acknowledge a receipt
        from core.models import ChatMessage
        history = getattr(session, "history", None) or []
        existing = next((message for message in history
                         if getattr(message, "role", None) == "assistant"
                         and (getattr(message, "metadata", None) or {}).get("run_id") == run_id), None)
        metadata = dict(getattr(existing, "metadata", None) or {})
        retained = [dict(item) for item in metadata.get("unknown_effects", []) if isinstance(item, dict)]
        by_key = {item.get("idempotency_key") or (item.get("run_id"), item.get("call_id")): item
                  for item in retained}
        for effect in effects:
            item = dict(effect, run_id=run_id)
            key = item.get("idempotency_key") or (run_id, item.get("call_id"))
            by_key[key] = {**by_key.get(key, {}), **item}
        metadata.update(run_id=run_id, unknown_effects=list(by_key.values()),
                        terminal_effect_recovery={"terminal_status": info["status"], "digest": digest})
        content = existing.content if existing is not None else (
            "[The turn ended with unresolved tool effects.]\n" + _unknown_effects_note(effects))
        candidate = ChatMessage("assistant", content, metadata=metadata)
        if persist(sid, candidate) is not True:
            raise OSError("terminal effect recovery commit was not confirmed")
    except Exception as exc:
        logger.warning("[agent-run] terminal effect recovery preserved %s: %s", sid, exc)
        return False, None
    entry = {"session_id": sid, "run_id": run_id, "status": info["status"],
             "terminal_effects": True, "saved_message": True, "unknown_effects": list(by_key.values())}
    try:
        # A failed fsync must not leave an apparently acknowledged receipt in
        # the current process. SQLite is already committed, so retry is safe.
        with open(path, "r+", encoding="utf-8") as handle:
            handle.seek(0, os.SEEK_END)
            offset = handle.tell()
            try:
                handle.write(json.dumps({"effect_recovery": {"run_id": run_id, "digest": digest},
                                         "ts": time.time()}) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            except Exception:
                handle.seek(offset)
                handle.truncate()
                handle.flush()
                raise
    except Exception as exc:
        logger.warning("[agent-run] terminal effect receipt not confirmed for %s: %s", sid, exc)
        return False, entry
    _write_status_sidecar(path, info["status"])  # refresh cache; same terminal truth
    return True, entry


def recover_interrupted_runs(session_manager=None) -> List[Dict[str, Any]]:
    """Scan DATA_DIR/runs for logs left in 'running' state by a previous
    process. For each: save what the run had produced as a partial assistant
    message (unless the run had already saved one), mark the log
    'interrupted', and remember the session for the sidebar/toast. Also prunes
    finished logs older than `agent_runs_keep_hours` (default 48)."""
    d = _runs_dir()
    if not os.path.isdir(d):
        return []
    try:
        keep_h = float(_setting("agent_runs_keep_hours", 48) or 48)
    except (TypeError, ValueError):
        keep_h = 48.0
    now = time.time()
    recovered: List[Dict[str, Any]] = []
    running_logs = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        path = os.path.join(d, name)
        try:
            log_mtime = os.path.getmtime(path)
        except OSError:
            continue
        side_parts = _read_status_sidecar_parts(path)
        side = side_parts[0] if side_parts else None
        if side_parts and side_parts[1] and side in _TERMINAL_STATUSES:
            # A previous recovery read this exact log end to end and found no
            # effect needing a notice: do not open it again (it can be tens of
            # MB, and the first open of a changed file can stall for minutes).
            try:
                if now - log_mtime > keep_h * 3600:
                    os.remove(path)
                    if os.path.exists(_status_sidecar(path)):
                        os.remove(_status_sidecar(path))
            except OSError:
                pass
            continue
        peeked = side if side and side != "running" else _peek_status(path)
        if peeked == "unreadable":
            continue
        info = _read_log(path, for_recovery=True)
        status = info.get("status")
        if status in _TERMINAL_STATUSES:
            effects = _partial_from_events(info.get("events") or []).get("unknown_effects") or []
            if effects:
                acknowledged, entry = _recover_terminal_effects(path, info, effects, session_manager)
                if entry:
                    recovered.append(entry)
                if not acknowledged:
                    continue
            _write_status_sidecar(path, status, effects_scanned=True)
            try:
                if now - log_mtime > keep_h * 3600:
                    os.remove(path)
                    if os.path.exists(_status_sidecar(path)):
                        os.remove(_status_sidecar(path))
            except OSError:
                pass
            continue
        if status != "running":
            continue  # unreadable/inconclusive is not evidence of termination
        running_logs.append((path, info))
    running_logs.sort(key=lambda row: _log_order(row[1]))
    for path, info in running_logs:
        if os.path.basename(path).startswith("run-") and not info.get("session_id"):
            continue  # damaged new header cannot authorize a fabricated session
        sid = str(info.get("session_id") or os.path.basename(path)[:-6])
        if session_manager is not None:
            try:
                exists = session_manager.get_session(sid)
            except Exception as exc:
                logger.warning("[agent-run] session lookup failed for %s; preserving log: %s", sid, exc)
                continue
            if exists is None:
                # Missing is distinct from a lookup failure; never recreate it.
                purge_session_logs(sid)
                continue
        partial = _partial_from_events(info.get("events") or [])
        entry = {"session_id": sid, "run_id": info.get("run_id"), "ts": info.get("ts"),
                 "label": info.get("label") or "", "chars": len(partial["text"]),
                 "tool_calls": len(partial["tool_events"]), "saved_message": False}
        # A restart is not the model failing: the run was cut short, like a
        # Stop — `cancelled`, never an error (src/tool_outcome.py).
        interrupted_outcome = _outcome_of("interrupted")
        if interrupted_outcome:
            entry["outcome"] = interrupted_outcome
        prior = _INTERRUPTED.get(sid) or {}
        previous = [dict(effect, run_id=effect.get("run_id") or prior.get("run_id"))
                    for effect in prior.get("unknown_effects") or []]
        current = [dict(effect, run_id=info.get("run_id")) for effect in partial.get("unknown_effects") or []]
        _unknown_effects = previous + current
        if _unknown_effects:
            entry["unknown_effects"] = _unknown_effects
        if session_manager is not None and not partial["saved"]:
            sess = exists  # reuse successful lookup; transient DB errors never mean deleted
            if sess is not None:
                try:
                    from core.models import ChatMessage
                    history = getattr(sess, "history", None) or getattr(sess, "messages", None) or []
                    # A previous boot may have saved/marked an earlier run
                    # before crashing again. Carry its unresolved warnings.
                    for message in reversed(history):
                        if getattr(message, "role", None) != "assistant":
                            continue
                        previous_meta = getattr(message, "metadata", None) or {}
                        previous_effects = previous_meta.get("unknown_effects") or []
                        known = {effect.get("idempotency_key") for effect in _unknown_effects}
                        retained = [dict(effect, run_id=effect.get("run_id") or previous_meta.get("run_id"))
                                    for effect in previous_effects if effect.get("idempotency_key") not in known]
                        if retained:
                            _unknown_effects = retained + [dict(effect, run_id=effect.get("run_id") or info.get("run_id"))
                                                          for effect in _unknown_effects]
                            entry["unknown_effects"] = _unknown_effects
                        break
                    already_saved = any((getattr(m, "metadata", None) or {}).get("run_id") == info.get("run_id")
                                        for m in history if info.get("run_id"))
                    body = partial["text"].strip()
                    note = INTERRUPTED_NOTE
                    if _unknown_effects:
                        note = note + "\n" + _unknown_effects_note(_unknown_effects)
                    content = (body + "\n\n" if body else "") + note
                    meta: Dict[str, Any] = {"stopped": True, "interrupted": True, "run_id": info.get("run_id")}
                    if partial["tool_events"]:
                        meta["tool_events"] = partial["tool_events"]
                    if _unknown_effects:
                        meta["unknown_effects"] = _unknown_effects
                    if isinstance(partial.get("metrics"), dict):
                        meta.update({k: v for k, v in partial["metrics"].items() if k in ("model", "harness")})
                    persist_recovered = (getattr(session_manager, "persist_recovered_message", None)
                                         if callable(getattr(type(session_manager), "persist_recovered_message", None)) else None)
                    if callable(persist_recovered):
                        candidate = ChatMessage("assistant", content, metadata=meta)
                        if already_saved:
                            previous = next(m for m in history if (getattr(m, "metadata", None) or {}).get("run_id") == info.get("run_id"))
                            candidate = ChatMessage("assistant", previous.content, metadata=dict(previous.metadata or {}))
                            if _unknown_effects:
                                candidate.metadata["unknown_effects"] = _unknown_effects
                        if persist_recovered(sid, candidate) is not True:
                            raise OSError("recovery message commit was not confirmed")
                    else:
                        # Compatibility for older managers; production uses the
                        # confirmed transaction above, not save_sessions' no-op.
                        if not already_saved:
                            sess.add_message(ChatMessage("assistant", content, metadata=meta))
                        elif _unknown_effects:
                            for message in history:
                                if (getattr(message, "metadata", None) or {}).get("run_id") == info.get("run_id"):
                                    message.metadata["unknown_effects"] = _unknown_effects
                        session_manager.save_sessions()
                    entry["saved_message"] = True
                except Exception as e:
                    logger.warning("[agent-run] could not save interrupted run for %s: %s", sid, e)
                    continue  # leave running for a durable retry after store failure
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"status": "interrupted", "ts": now}) + "\n")
            _write_status_sidecar(path, "interrupted")
        except OSError:
            pass
        entry["runs"] = list(prior.get("runs") or []) + [{"run_id": entry["run_id"], "ts": entry["ts"]}]
        _INTERRUPTED[sid] = entry
        recovered.append(entry)
    if recovered:
        logger.warning("[agent-run] recovered interruptions or unresolved effects for %d run(s): %s",
                       len(recovered), ", ".join(r["session_id"] for r in recovered))
    return recovered


def interrupted_runs() -> List[Dict[str, Any]]:
    return list(_INTERRUPTED.values())


def acknowledge_interrupted(session_id: Optional[str] = None) -> int:
    if session_id is None:
        n = len(_INTERRUPTED)
        _INTERRUPTED.clear()
        return n
    return 1 if _INTERRUPTED.pop(session_id, None) is not None else 0
