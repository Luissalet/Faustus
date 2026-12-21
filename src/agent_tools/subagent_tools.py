"""subagent_tools.py — multi-agent delegation from inside a chat.

`delegate_agents` lets the agent (or the user, via `/agents`) split work into
independent sub-tasks, each run by its own agent loop in its own child chat
session, with the same workspace confinement and the same reliability harness
(src/agent_harness.py). The parent receives a report built from EVIDENCE —
files each sub-agent really changed, tool counts, stop reason — never from the
sub-agent's own prose alone.

Why child sessions: every sub-agent's transcript stays browsable in the sidebar
(folder "Agents"), so the user can audit what each worker actually did.

Progress is streamed live to the parent chat through the tool progress
callback: each payload carries {"subagent": {...}} and the UI renders one card
per worker (static/js/agentHarnessUI.js).

Local backends (Ollama) serve one request at a time per model, so "parallel"
here means concurrent harness loops; the GPU still serializes generations.
"""
from __future__ import annotations

from src.endpoint_resolver import EndpointConfigurationChanged
import asyncio
import contextvars
import json
import math
import logging
import os
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, FrozenSet, List, Optional

from src import delegation_receipts
from src import effort_profile
from src.shared_resources import SharedReservationsUnavailable
from src import session_origin

logger = logging.getLogger(__name__)

MAX_SUBAGENTS = 0          # zero queues every requested task
#: Tiers a task may name instead of a model (`tier: "fast"`), each mapped by
#: the owner to a model in Settings (`agent_subagent_tier_<name>`).
SUBAGENT_TIERS = ("local", "fast", "mid", "frontier")
#: A read-only reviewer's defaults: few rounds, few findings, a short reply.
REVIEWER_MAX_ROUNDS = 6
REVIEWER_MAX_FINDINGS = 4
DEFAULT_MAX_ROUNDS = 14
DEFAULT_WORKER_TIMEOUT_S = 0      # no deadline unless the caller requests one
MIN_WORKER_TIMEOUT_S = 0          # zero means unlimited; positive deadlines are caller-owned
SUBAGENT_FOLDER = "Agents"
REVIEWER_NAME = "reviewer"

# A31: a reservation is taken BEFORE a worker is launched, so it must be sized
# from something known ahead of time — the round budget — not from actual
# usage, which only exists once the worker has already run. This is a coarse
# per-round token allowance (prompt + completion, generous on purpose: a
# reservation that is too small only means real usage often needs a top-up
# reconciliation, never an unsafe overspend, because the CEILING check in
# src/budget_account.py is what actually protects the run).
DEFAULT_RESERVE_TOKENS_PER_ROUND = 6000


# ---------------------------------------------------------------------------
# v2: exclusive files per worker (a lock, not a warning)
# ---------------------------------------------------------------------------
#
# Two workers writing the same file is the classic parallel-agent failure.
# A delegation run owns one FileLockRegistry; every worker runs with a
# _LockGuard in its task context (contextvar → inherited by the tool tasks the
# agent loop spawns). Before a write tool runs, src/tool_execution asks
# `write_block_reason()`; a file owned by another worker is refused with an
# explanatory error the model can act on. Ownership comes from the task's
# declared `files` (pre-claimed) or first-writer-wins at the first successful
# write. The optional reviewer runs after the workers and bypasses the locks.

class FileLockRegistry:
    def __init__(self, workspace: Optional[str]):
        self.workspace = os.path.realpath(workspace) if workspace else None
        from src.shared_resources import client
        self.shared = client(self.workspace)
        # Owners are keyed by the run's ID (`sa{i}-{hex}`), never by its name:
        # the name comes from the MODEL, and two tasks that happened to share a
        # name were one owner — so they never blocked each other.
        self.owner: Dict[str, str] = {}      # normalised path → worker key
        self.display: Dict[str, str] = {}    # normalised path → path as first seen
        self.names: Dict[str, str] = {}      # worker key → human label (run.name)
        self.conflicts: List[Dict[str, str]] = []
        # Paths claimed at CHECK time by `write_block_reason` (the write has not
        # run yet). They become permanent when the write succeeds and are
        # released when it fails, so a failed write does not fence a file off.
        self.provisional: set = set()

    def label(self, worker: str) -> str:
        """The name to SHOW for a worker key (the key itself if unregistered)."""
        return self.names.get(worker, worker)

    def norm(self, path: str) -> Optional[str]:
        if not path:
            return None
        try:
            if self.workspace and not os.path.isabs(path):
                real = os.path.realpath(os.path.join(self.workspace, path))
            else:
                real = os.path.realpath(path)
        except (OSError, ValueError):
            return None
        if self.workspace:
            try:
                rel = os.path.relpath(real, self.workspace)
            except ValueError:
                rel = real
            if not rel.startswith(".."):
                real = rel
        key = real.replace("\\", "/")
        return key.lower() if os.name == "nt" else key

    def claim(self, worker: str, paths: List[str], provisional: bool = False) -> List[str]:
        """Claim paths for `worker`; returns the ones already owned by someone else.

        `provisional=True` marks a claim made before the write ran (see
        `write_block_reason`): `settle()` keeps or releases it afterwards."""
        if self.shared and not self.shared.call('claim', worker, ['file:' + p for p in paths if self.norm(p)]).get('ok'):
            return list(paths)
        taken: List[str] = []
        for p in paths:
            key = self.norm(p)
            if not key:
                continue
            cur = self.owner.get(key)
            if cur is None:
                self.owner[key] = worker
                self.display[key] = p
                if provisional:
                    self.provisional.add(key)
            elif cur != worker:
                taken.append(p)
            elif not provisional:
                self.provisional.discard(key)
        return taken

    def settle(self, worker: str, paths: List[str], ok: bool) -> None:
        """The write behind a provisional claim finished: keep the file on
        success, give it back on failure. Declared (non-provisional) files are
        never released here."""
        for p in paths:
            key = self.norm(p)
            if not key or key not in self.provisional or self.owner.get(key) != worker:
                continue
            self.provisional.discard(key)
            if not ok:
                if self.shared:
                    self.shared.call('release', worker, ['file:' + p])
                self.owner.pop(key, None)
                self.display.pop(key, None)

    def blocked_by(self, worker: str, paths: List[str]) -> Optional[str]:
        """The other worker that owns one of `paths`, or None."""
        if self.shared:
            conflicts = self.shared.call('check', worker, ['file:' + p for p in paths if self.norm(p)]).get('conflicts') or []
            if conflicts:
                return self.shared.worker(conflicts[0]['owner'])
        for p in paths:
            key = self.norm(p)
            if key and self.owner.get(key) not in (None, worker):
                return self.owner[key]
        return None

    def release(self, worker: str) -> List[str]:
        """Give back every file `worker` owns — called when the worker has
        FINISHED, so a later worker (a dependent task in a sequential run, a
        fixer after verification, the next job in the same folder) may edit
        what it wrote. While it ran nobody else could; after it ran there is
        no second writer to clobber. Returns the released display paths."""
        mine = [k for k, w in self.owner.items() if w == worker]
        out = [self.display.get(k, k) for k in mine]
        if self.shared:
            # A failed claim left no paths to release at the Hub.
            if out:
                self.shared.call('release', worker, ['file:' + p for p in out])
            self.shared.holders.discard(worker)
        for k in mine:
            self.owner.pop(k, None)
            self.display.pop(k, None)
            self.provisional.discard(k)
        return out

    def release_path(self, worker: str, path: str) -> bool:
        key = self.norm(path)
        if not key or self.owner.get(key) != worker:
            return False
        if self.shared:
            self.shared.call('release', worker, ['file:' + path])
        self.owner.pop(key, None)
        self.display.pop(key, None)
        self.provisional.discard(key)
        return True

    def owned_by(self, worker: str) -> List[str]:
        return [self.display[k] for k, w in self.owner.items() if w == worker]

    def owned_by_others(self, worker: str) -> List[str]:
        """Paths reserved by ANY worker other than `worker`."""
        return [self.display[k] for k, w in self.owner.items() if w != worker]


class _LockGuard:
    __slots__ = ("registry", "worker", "bypass")

    def __init__(self, registry: FileLockRegistry, worker: str, bypass: bool = False):
        self.registry = registry
        self.worker = worker
        self.bypass = bypass


_LOCK_CTX: contextvars.ContextVar[Optional[_LockGuard]] = contextvars.ContextVar("odysseus_subagent_locks", default=None)
#: The running worker's derived permissions (src/subagent_permissions.py), set
#: alongside the lock guard in `_run_subagent` and inherited by every tool task
#: the agent loop spawns. None outside a definition-driven worker, which is
#: what keeps every existing delegation on exactly its old path.
_PERMS_CTX: contextvars.ContextVar[Any] = contextvars.ContextVar("odysseus_subagent_perms", default=None)
_WRITE_TOOLS = frozenset({"write_file", "edit_file", "apply_patch", "transform_media"})
#: Tools whose first argument is ONE path this module can read out with
#: certainty. `grep`/`glob`/`ls` take a root plus a pattern and answer about a
#: tree, so a `read` rule is not applied to them: refusing a listing on a path
#: rule would be theatre, and allowing one while claiming the rule held would
#: be worse.
_READ_TOOLS = frozenset({"read_file", "inspect_media", "inspect_deliverable", "extract_to_schema",
                         "plan_media_transform", "transform_media"})


def _targets(tool: str, content: Any) -> Optional[List[str]]:
    """Paths a write tool will touch, or **None** when they cannot be determined.

    `tool_capabilities._write_targets` returns None with fail-CLOSED semantics
    ("an undeterminable target is not inside anything") — typically an
    `apply_patch` that DELETES a file, or arguments that did not parse.
    Flattening that None into `[]` here inverted it: `[]` means "nothing to
    block" and the write went through, so worker B could delete the very file
    worker A had reserved. Keep the two apart.
    """
    try:
        from src.tool_capabilities import _write_targets
        targets = _write_targets(tool, content)
    except Exception:
        return None
    if targets is None:
        return None
    return [str(t) for t in targets if t]


def _read_target(tool: str, content: Any) -> Optional[str]:
    """The single path `read_file` was asked for, or None when it cannot be
    read out of the arguments."""
    if tool not in _READ_TOOLS:
        return None
    key = "source" if tool in {"plan_media_transform", "transform_media"} else "path"
    if isinstance(content, dict):
        path = content.get(key)
        return str(path).strip() if isinstance(path, str) and path.strip() else None
    raw = str(content or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        path = data.get(key) if isinstance(data, dict) else None
        return str(path).strip() if isinstance(path, str) and path.strip() else None
    first = raw.split("\n", 1)[0].strip()
    return first or None


def permission_block_reason(tool: Any, content: Any) -> Optional[str]:
    """The agent definition's own answer to "may this worker run this call?".

    Checked BEFORE the file locks and, unlike them, never bypassed: the
    reviewer's lock bypass exists because nobody else is writing while it runs,
    which says nothing about what its own definition allows it to do. A
    read-only reviewer that could write as soon as it was the reviewer would be
    the exact failure this file is supposed to make impossible.

    An undeterminable target fails CLOSED, and only while the definition
    actually restricts that action — the same shape the lock guard uses, for
    the same reason: a write whose target is unknown cannot be checked against
    a pattern, and a rule that can be walked past by writing an unparseable
    call is not a rule.
    """
    perms = _PERMS_CTX.get()
    if perms is None or not isinstance(tool, str) or not tool:
        return None
    if perms.tool_denied(tool):
        return (f"{tool}: refused — {perms.why_tool_denied(tool)} (agent definition). Do not call it "
                f"again in this turn; do the part of the task your tools reach and say in your "
                f"report what you could not do and why.")
    # A conversion reads one source AND writes a different destination. Check
    # both permissions, not just the action selected by the write-tool branch.
    if tool == "transform_media" and perms.restricts_action("read"):
        from src.subagent_permissions import normalise_path
        source = _read_target(tool, content)
        if not source:
            return "transform_media: refused — source path could not be determined."
        source = normalise_path(source, getattr(perms, "workspace", "") or None)
        if perms.path_denied("read", source):
            return f"transform_media: refused — {perms.why_path_denied('read', source)} and `{source}` matches it."
    action = "write" if tool in _WRITE_TOOLS else ("read" if tool in _READ_TOOLS else "")
    if not action or not perms.restricts_action(action):
        return None
    workspace = getattr(perms, "workspace", "") or None
    if action == "write":
        targets = _targets(tool, content)
        if targets is None:
            return (f"{tool}: refused — this call's target file(s) could not be determined (a patch "
                    f"that deletes a file, or arguments this server could not parse) and agent "
                    f"`{perms.slug or 'this worker'}` has path rules that must be checked against a "
                    f"path. Re-issue it as a write_file/edit_file naming ONE path.")
    else:
        one = _read_target(tool, content)
        targets = [one] if one else None
        if targets is None:
            return None      # nothing to check; `read_file` with no path fails on its own
    from src.subagent_permissions import normalise_path
    for raw in targets or ():
        path = normalise_path(raw, workspace)
        if perms.path_denied(action, path):
            return (f"{tool}: refused — {perms.why_path_denied(action, path)} and `{path}` matches it. "
                    f"This is the agent definition this worker was started with, not a lock another "
                    f"worker holds: retrying will not help. Report what that file needs instead.")
    return None


def write_block_reason(tool: Any, content: Any) -> Optional[str]:
    """Called by the tool dispatcher before a write runs. Returns the error
    text when the current worker must not touch that file, else None.

    Two gates, in this order: what the worker's own agent definition allows,
    then what another worker in the same delegation already owns. The first is
    about authority and the second about collision, and only the second is
    ever bypassed.
    """
    denied = permission_block_reason(tool, content)
    if denied:
        return denied
    guard = _LOCK_CTX.get()
    if guard is None or guard.bypass or not isinstance(tool, str) or tool not in _WRITE_TOOLS:
        return None
    reg = guard.registry
    targets = _targets(tool, content)
    if targets is None:
        # Undeterminable target. Refuse only while another worker actually has
        # something to lose — a lone worker (or the first to move) is free.
        others = reg.owned_by_others(guard.worker)
        if not others:
            return None
        reg.conflicts.append({"worker": reg.label(guard.worker), "owner": "(several)",
                              "path": f"{tool}: undetermined target"})
        logger.warning("delegate_agents: refused %s from %s — target not determinable while %s are locked",
                       tool, reg.label(guard.worker), others[:8])
        return (
            f"{tool}: this call's target file(s) could not be determined (a patch that deletes a file, "
            "or arguments this server could not parse) and other sub-agents in this delegation have "
            f"reserved files ({', '.join(others[:8])}). Refused: a write whose target is unknown could "
            "clobber or delete a file another worker owns. Re-issue the change as an explicit "
            "write_file/edit_file naming ONE path you own, and describe any change another worker's "
            "file needs in your final report instead."
        )
    if not targets:
        return None
    other = reg.blocked_by(guard.worker, targets)
    if not other:
        # Claim NOW, not after the write ran: the check happened before
        # dispatch and the claim after execution, so two parallel workers
        # checking the same unowned file both passed and both wrote it.
        # `note_write_result` settles the claim (keeps it, or releases it
        # when the write failed).
        reg.claim(guard.worker, targets, provisional=True)
        return None
    mine = reg.owned_by(guard.worker)
    reg.conflicts.append({"worker": reg.label(guard.worker), "owner": reg.label(other), "path": targets[0]})
    return (
        f"{tool}: '{targets[0]}' is owned by sub-agent '{reg.label(other)}' in this delegation — another "
        "worker is editing it and two writers would clobber each other. Do NOT modify it. Finish your own "
        "part" + (f" (your files: {', '.join(mine[:8])})" if mine else "") + " and, in your final "
        "report, describe exactly what change that file needs so the coordinator can apply it."
    )


def note_write_result(tool: Any, content: Any, result: Any) -> None:
    """Called after a write tool ran: first successful writer owns the file.
    A failed write releases the claim `write_block_reason` made for it."""
    guard = _LOCK_CTX.get()
    if guard is None or guard.bypass or not isinstance(tool, str) or tool not in _WRITE_TOOLS:
        return
    # None = undeterminable: claim nothing (there is nothing to claim).
    targets = _targets(tool, content) or []
    ok = (isinstance(result, dict) and not result.get("error") and not result.get("blocked")
          and result.get("exit_code") in (None, 0))
    guard.registry.settle(guard.worker, targets, ok)
    if ok:
        guard.registry.claim(guard.worker, targets)


# ---------------------------------------------------------------------------
# v2: stop / steer one worker; the live registry behind /api/chat/activity
# ---------------------------------------------------------------------------

_ACTIVE_WORKERS: Dict[str, asyncio.Task] = {}   # child session id → the worker's task
_WORKER_RUNS: Dict[str, "SubagentRun"] = {}     # child session id → its SubagentRun


def _setting(key: str, default: Any = None) -> Any:
    try:
        from src.settings import get_setting
        return get_setting(key, default)
    except Exception:
        return default


def _budget_run_id_for(parent_session_id: Optional[str]) -> str:
    """A31: the id `src/budget_account.py` books reservations under. The
    coordinator's own in-flight turn already has one (`agent_runs.run_id` —
    the same identity `GET /api/runs/{run_id}/budget` is keyed by), so a
    worker's spend and the coordinator's own land in the same account rather
    than two disconnected ledgers. Falls back to the parent session id itself
    when no turn is currently tracked for it (e.g. a dispatched job, or a
    test harness that drives `delegate_agents` without going through the
    normal chat-turn machinery) — accounting still happens, just keyed by
    session instead of by turn."""
    if not parent_session_id:
        return ""
    try:
        from src import agent_runs as _agent_runs
        rid = _agent_runs.get_run_id(parent_session_id)
        if rid:
            return str(rid)
    except Exception:
        pass
    return str(parent_session_id)


# One GPU per machine, not one per delegate_agents CALL: the "at most N
# workers generate at once" semaphore is shared by every delegation on the
# same endpoint (a chat's /agents and two dispatched jobs at the same time
# used to run 3 × N workers against one Ollama, all queueing on the model's
# single slot while each worker's wall-clock timeout ticked). Keyed by the
# event loop too — asyncio primitives bind to the loop that first waits on
# them, and the test suite runs one loop per test.
_SLOTS: Dict[tuple, asyncio.Semaphore] = {}


def shared_slots(endpoint_url: str, size: int) -> Optional[asyncio.Semaphore]:
    if size <= 0:
        return None
    try:
        loop_key = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_key = 0
    try:
        from urllib.parse import urlparse
        host = (urlparse(endpoint_url or "").netloc or endpoint_url or "").lower()
    except Exception:
        host = str(endpoint_url or "")
    key = (loop_key, host, int(size))
    sem = _SLOTS.get(key)
    if sem is None:
        # a different size for the same host means the setting changed:
        # forget the old semaphores of that host (their waiters finish on them)
        for k in [k for k in _SLOTS if k[0] == loop_key and k[1] == host]:
            _SLOTS.pop(k, None)
        sem = _SLOTS[key] = asyncio.Semaphore(int(size))
    return sem


def _cancel_task(task: asyncio.Task) -> None:
    """Cancel from whatever thread we are on (FastAPI runs `def` routes in a
    threadpool; a bare cancel() from there can be lost)."""
    try:
        from src.agent_runs import _cancel_anywhere
        _cancel_anywhere(task)
    except Exception:
        task.cancel()


def stop_worker(child_session_id: str, reason: str = "stopped") -> bool:
    """Cancel ONE worker; the coordinator carries on with the others.
    `reason` becomes the worker's stop_reason ("stopped" for the user's Stop,
    "stalled" for the supervisor)."""
    task = _ACTIVE_WORKERS.get(child_session_id)
    if task is None or task.done():
        return False
    # Mark the cancellation as targeting THIS worker. Without the flag, `one()`
    # cannot tell it apart from the coordinator's own cancellation (Stop), and
    # swallowing the latter let the delegation carry on after Stop.
    run = _WORKER_RUNS.get(child_session_id)
    if run is not None:
        run.stop_requested = True
        run.stop_reason_requested = str(reason or "stopped")
    _cancel_task(task)
    return True


def stop_workers_of_parent(parent_session_id: str, reason: str = "task_cancelled") -> List[str]:
    """TASK-04: propagate a `scope=task`/`work` cancellation of the COORDINATOR
    turn to every worker it delegated. Returns the child session ids actually
    stopped (a worker that had already finished is silently skipped, same as
    `stop_worker`'s own False return), flattened across every generation —
    see `stop_workers_of_parent_by_level` for the transitive, level-by-level
    shape this wraps."""
    return [sid for level in stop_workers_of_parent_by_level(parent_session_id, reason=reason) for sid in level]


def stop_workers_of_parent_by_level(
    parent_session_id: str, reason: str = "task_cancelled",
) -> List[List[str]]:
    """A07: TRANSITIVE cancellation. A worker can itself be a coordinator that
    delegated further (`delegate_agents` nests) — a grandchild's
    `parent_session_id` is its immediate parent worker's `session_id`, not the
    top-level turn's. Stopping only direct children (the original
    implementation) left grandchildren running after Stop. BFS over
    `_WORKER_RUNS` by `parent_session_id`, one level at a time; a session id
    is stopped at most once even if the registry ever contained a cycle (it
    shouldn't, a worker cannot be its own ancestor, but the frontier tracks
    `seen` regardless so a bug here fails to "did nothing more" rather than
    an infinite loop).

    Returns one list per BFS level: `[direct_children, grandchildren, ...]`,
    each entry the child session ids actually stopped at that level (same
    "already finished" skip `stop_worker` has always had). An empty return
    means no worker was still running under this parent at any depth.
    """
    if not parent_session_id:
        return []
    levels: List[List[str]] = []
    seen: set = {str(parent_session_id)}
    frontier = [str(parent_session_id)]
    while frontier:
        this_level: List[str] = []
        next_frontier: List[str] = []
        for parent in frontier:
            for child_sid, run in list(_WORKER_RUNS.items()):
                if child_sid in seen or run.parent_session_id != parent:
                    continue
                seen.add(child_sid)
                next_frontier.append(child_sid)
                if stop_worker(child_sid, reason=reason):
                    this_level.append(child_sid)
        if this_level:
            levels.append(this_level)
        frontier = next_frontier
    return levels


def active_worker_ids() -> List[str]:
    return [sid for sid, t in _ACTIVE_WORKERS.items() if not t.done()]


def _record_steering_receipt(run, receipt, state, *, drained_attempt_run_id=None, applied_attempt_run_id=None):
    receipt["state"] = state
    receipt["durability"] = "unknown"
    if drained_attempt_run_id:
        receipt["drained_attempt_run_id"] = drained_attempt_run_id
    if applied_attempt_run_id:
        receipt["applied_attempt_run_id"] = applied_attempt_run_id
    recorder = run._steering_recorder
    if recorder is not None:
        try:
            recorder.record_steering(receipt_id=receipt["receipt_id"], state=state,
                child_session_id=run.session_id, worker_id=run.id,
                delegation_id=run.delegation_id or "",
                accepted_attempt_run_id=receipt["accepted_attempt_run_id"],
                source=receipt["source"], drained_attempt_run_id=receipt.get("drained_attempt_run_id"),
                applied_attempt_run_id=applied_attempt_run_id)
            receipt["durability"] = "durable"
        except Exception:
            pass  # Queue admission survives; never claim a durable receipt.


def steer_worker_receipt(child_session_id: str, text: str, source: str = "user") -> Optional[dict]:
    """Queue admission receipt; drained means dequeued, never applied/read."""
    text = " ".join(str(text or "").split()).strip()
    if not text:
        return None
    task = _ACTIVE_WORKERS.get(child_session_id)
    run = _WORKER_RUNS.get(child_session_id)
    if task is None or task.done() or run is None or not run.accepts_steers:
        return None
    entry = {"text": text[:4000], "source": "supervisor" if source == "supervisor" else "user"}
    receipt = {"receipt_id": uuid.uuid4().hex, "state": "queued", "durability": "unknown",
               "accepted_attempt_run_id": run._steering_attempt_id or "", "source": entry["source"]}
    run.steer_queue.append(entry)
    run._steering_entry_receipts[id(entry)] = receipt
    run._steering_receipts[receipt["receipt_id"]] = receipt
    while len(run._steering_receipts) > 1024:
        # The pending entry sidecar still owns its receipt; only the live
        # observation history is bounded. The durable journal is unchanged.
        run._steering_receipts.pop(next(iter(run._steering_receipts)))
    _record_steering_receipt(run, receipt, "queued")
    return dict(receipt, child_session_id=run.session_id,
                parent_session_id=run._steering_parent_session_id,
                parent_run_id=run.parent_run_id)


def steer_worker(child_session_id: str, text: str, source: str = "user") -> bool:
    """True confirms queue admission, not injection, reading or persistence."""
    return steer_worker_receipt(child_session_id, text, source) is not None


def pending_steers(child_session_id: str, *, _include_receipt_ids: bool = False) -> List[Dict[str, str]]:
    """Drain exact queue entries; observe removal without claiming application."""
    run = _WORKER_RUNS.get(child_session_id)
    if run is None:
        return []
    out, run.steer_queue = list(run.steer_queue), []
    delivered = []
    for entry in out:
        receipt = run._steering_entry_receipts.pop(id(entry), None)
        if receipt is not None:
            _record_steering_receipt(run, receipt, "drained", drained_attempt_run_id=run._steering_attempt_id)
            if _include_receipt_ids:
                run._steering_inflight_receipts[receipt["receipt_id"]] = receipt
                entry = dict(entry, _steering_receipt_id=receipt["receipt_id"])
        delivered.append(entry)
    return delivered


def _observe_steering_applied(run, event):
    receipt_id = event.get("steering_receipt_id")
    if not isinstance(receipt_id, str):
        return
    receipt = run._steering_inflight_receipts.get(receipt_id)
    if (receipt is None or receipt["state"] != "drained"
            or not run._steering_attempt_id
            or receipt.get("drained_attempt_run_id") != run._steering_attempt_id):
        return
    run._steering_inflight_receipts.pop(receipt_id, None)
    _record_steering_receipt(run, receipt, "applied", applied_attempt_run_id=run._steering_attempt_id)


def _drop_pending_steering(run):
    """Only coordinator final cleanup calls this, after all attempts/retries."""
    pending, run.steer_queue = list(run.steer_queue), []
    for entry in pending:
        receipt = run._steering_entry_receipts.pop(id(entry), None)
        if receipt is not None:
            _record_steering_receipt(run, receipt, "dropped")


def worker_board() -> Dict[str, Dict[str, Any]]:
    """Live workers for /api/chat/activity: child sid → a small status card."""
    out: Dict[str, Dict[str, Any]] = {}
    for sid, run in list(_WORKER_RUNS.items()):
        task = _ACTIVE_WORKERS.get(sid)
        if task is None or task.done():
            continue
        out[sid] = {
            "parent": run.parent_session_id, "name": run.name, "role": run.role,
            "started_at": run.started, "round": run.rounds, "last_event_at": run.last_event_at,
            "stalled": bool(run.stalled), "tool_calls": run.tool_calls,
        }
    return out


def _as_bool(value: Any, default: bool) -> bool:
    """`bool("false")` is True. Models send booleans as strings."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "y", "on", "si", "sí"):
        return True
    if s in ("0", "false", "no", "n", "off", ""):
        return False
    return default


_TASK_FILES_RE = re.compile(r"^\s*\[([^\]]+)\]\s*")
_TASK_MODEL_RE = re.compile(r"^\s*\{([^}]+)\}\s*")
# Tools a worker must not use: no recursion, no user prompts (nobody is
# watching the child chat), no session management.
SUBAGENT_DISABLED_TOOLS = frozenset({
    "delegate_agents", "ask_user", "create_session", "send_to_session",
    "manage_session", "list_sessions", "pipeline", "chat_with_model",
    "ask_teacher", "update_plan",
    # A worker inherits its parent's project (below) but must not CHANGE what
    # that project knows. Attaching a source is a durable decision that
    # outlives the delegation and is visible in every other chat of the
    # project; the user asked the coordinator for it, not a worker. Hard set
    # rather than the lean denylist, because no task text should restore it.
    "manage_project_context",
    "manage_teach_mode", "capability_health", "branch_futures",
})

# Tools a scoped worker never needs but that the retriever happily hands it
# (measured: 19 schemas = 4.7k tokens, 65 % of a worker's first round on a
# 9B model). Removed when `agent_subagent_lean_tools` is on (default) unless
# the task text itself asks for the web / memory / background jobs.
SUBAGENT_LEAN_DENYLIST = frozenset({
    "web_search", "web_fetch", "manage_skills", "manage_bg_jobs", "manage_memory",
    "manage_tasks", "manage_contact", "ui_control", "manage_notes", "brain",
    # `project_context` (READ) left out deliberately. This list is for tools a
    # scoped worker NEVER needs, and that stopped being true the moment the
    # child session inherits its parent's project_id: a worker that owns the
    # project's identity but cannot list or read the project's attached
    # sources has been given an identity with no capability, and would have to
    # guess at paths its coordinator can see. One schema of tokens is the
    # cheaper half of that trade. Its mutating sibling stays denied above.
})
# Which family of lean-denied tools a task text asks for. Per family, on
# purpose: one keyword ("memoria" in "fuga de memoria") used to restore all
# ten tools at once, web search and background jobs included.
_LEAN_KEEP_FAMILIES = (
    (re.compile(r"\b(web|internet|url|https?://|busca en|search the|fetch|descarga|download)\b", re.I),
     frozenset({"web_search", "web_fetch"})),
    (re.compile(r"\b(memoria|memory|recuerda|remember)\b", re.I), frozenset({"manage_memory"})),
    (re.compile(r"\bskills?\b", re.I), frozenset({"manage_skills"})),
    (re.compile(r"\b(background( job)?|segundo plano|bg job)\b", re.I), frozenset({"manage_bg_jobs"})),
    (re.compile(r"\b(contact[os]?|contacts?)\b", re.I), frozenset({"manage_contact"})),
    (re.compile(r"\b(notes?|notas?|apunte)\b", re.I), frozenset({"manage_notes"})),
    (re.compile(r"\b(segundo cerebro|second brain|mi wiki|my wiki|wikilinks?)\b", re.I),
     frozenset({"brain"})),
    (re.compile(r"\b(todo list|tareas pendientes|task list)\b", re.I), frozenset({"manage_tasks"})),
)
# Kept for callers that import it: every keyword of every family.
_LEAN_KEEP_RE = re.compile("|".join(f"(?:{rx.pattern})" for rx, _ in _LEAN_KEEP_FAMILIES), re.I)


def worker_disabled_tools(instruction: str, permissions: Any = None) -> set:
    """The worker's denylist: the hard set plus, when the lean mode is on,
    the tools a scoped worker never needs — minus the family (web, memory,
    skills, background jobs, contacts, notes, the second brain, tasks) the
    task text asks for.

    With an agent definition's derived permissions (src/subagent_permissions.py)
    its own denials are added, its allowlist becomes the deny of everything
    else, and `delegate_agents` comes BACK out of the hard set — the only way
    out of that set, and only ever for a definition a human wrote.

    The lean denylist is a GUESS about what this task needs; a definition's
    `tools` list is a statement about what this agent is. So a name the
    definition allows is taken back out of the lean guess: keeping it would
    let a keyword in the instruction decide what a human already decided.

    None of this is the last word. The agent loop's workspace tool floor
    restores read_file / ls / edit_file / apply_patch for a bound folder — a
    worker that cannot read its own project is not a worker — and it now
    subtracts the running worker's own denied tool NAMES before it does, so a
    read-only reviewer is no longer offered the edit path and then refused it.
    The definitions are still ALSO enforced at execution time, in
    :func:`write_block_reason`, because the floor cannot know a PATH: the file
    a call will write is in its arguments, and only that guard sees them.
    """
    out = set(SUBAGENT_DISABLED_TOOLS)
    allowed = getattr(permissions, "allowed_tools", None) if permissions is not None else None
    if _as_bool(_setting("agent_subagent_lean_tools", True), True):
        keep: set = set()
        text = str(instruction or "")
        for rx, tools in _LEAN_KEEP_FAMILIES:
            if rx.search(text):
                keep |= tools
        lean = set(SUBAGENT_LEAN_DENYLIST) - keep
        if allowed is not None:
            lean -= set(allowed)
        out |= lean
    if permissions is None:
        return out
    out |= set(getattr(permissions, "denied_tools", ()) or ())
    if allowed is not None:
        try:
            from src.agent_defs import known_tools
            out |= {t for t in known_tools() if t not in allowed}
        except Exception:  # noqa: BLE001 - vocabulary unavailable; the
            pass          # execution guard still refuses what is not allowed
    if getattr(permissions, "may_delegate", False):
        out.discard("delegate_agents")
    return out


#: How many distinct (tool, policy) refusals one worker reports. A model that
#: keeps retrying a denied tool must cost the coordinator one line with a
#: count, not one line per attempt — the report is read by the thing that
#: decides whether to retry, so it must not grow with the retrying.
MAX_REFUSAL_GROUPS = 20


def _refusal_cause(run: "SubagentRun", names: set, policy: str, origin: str) -> str:
    """Which layer of :func:`worker_disabled_tools` actually refused a name.

    That function composes one flat set out of three unrelated decisions — a
    tool no sub-agent ever gets, a tool this agent's author did not grant, and
    a tool a keyword guess pruned — and the loop can only report the set. So
    every worker refusal comes back attributed to `request_denylist`, the
    composer rather than the decision. Answering "denied by policy" for all
    three would be the same line-with-two-causes that `ToolDenial` in
    src/agent_loop.py was written to end, one layer further down; the reader
    here is a coordinator choosing whether to re-dispatch, and only one of the
    three is worth re-dispatching against.

    A denial from anywhere else keeps its raw origin, and so does one this
    cannot place: an unfamiliar word sends its reader to the source, a
    confident wrong one sends it nowhere.
    """
    from src.agent_loop import DENIAL_ORIGIN_AGENT_DEF, DENIAL_ORIGIN_REQUEST
    if origin not in (DENIAL_ORIGIN_REQUEST, DENIAL_ORIGIN_AGENT_DEF):
        return f"denied by {origin or policy or 'the request policy'}"
    if names & SUBAGENT_DISABLED_TOOLS:
        return "not available to sub-agents"
    permissions = run.permissions
    if run.tool_categories and permissions is not None:
        from src.subagent_permissions import tool_name_matches
        outside = {n for n in names if not any(tool_name_matches(p, n) for p in category_allowance(run.tool_categories))}
        if outside:
            return "outside this worker's tool category (" + ", ".join(run.tool_categories) + ")"
    if permissions is not None and any(permissions.tool_denied(n) for n in names):
        return (f"denied by agent definition {run.agent!r}" if run.agent
                else "denied by this worker's agent definition")
    if names & SUBAGENT_LEAN_DENYLIST:
        return "not in this worker's lean toolset"
    return f"denied by {origin}"


def _short(text: Any, n: int = 160) -> str:
    s = str(text or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _active_workspace_or_none() -> Optional[str]:
    """The bound folder, for the agent definitions a repo may carry. Best
    effort: outside a turn there is none and the repo definitions simply do
    not exist, which is the same answer the trust gate would give."""
    try:
        from src.tool_execution import get_active_workspace
        return get_active_workspace() or None
    except Exception:  # noqa: BLE001 - no turn, no workspace
        return None


def _resume_handle(raw: Any) -> Optional[Dict[str, str]]:
    """``{"kind","id","runner"}`` for a worker to be CONTINUED rather than
    rebuilt, or None. A bare string is read as a chat session id."""
    if isinstance(raw, str) and raw.strip():
        return {"kind": "session", "id": raw.strip()[:120], "runner": ""}
    if isinstance(raw, dict):
        ident = str(raw.get("id") or raw.get("session_id") or "").strip()
        if not ident:
            return None
        kind = str(raw.get("kind") or "session").strip().lower()
        return {"kind": ("runner" if kind == "runner" else "session"), "id": ident[:120],
                "runner": str(raw.get("runner") or "").strip()[:60]}
    return None


_CRITERION_FILE_RE = re.compile(r"[\w./\\-]+\.[A-Za-z0-9]{1,8}")


def verify_criteria(criteria: List[str], *, mutations: Any, tool_calls: int,
                     error: Optional[str]) -> Dict[str, Any]:
    """PLAN-02: does THIS run's own evidence back each acceptance criterion in
    its delegation contract — never its own prose. Deterministic and cheap on
    purpose, matching the rest of this module's evidence-over-narrative rule
    (module docstring): a run that made zero tool calls has produced nothing
    but text, so every stated criterion is unmet regardless of how confident
    its `final_text` sounds; a criterion naming a specific file is unmet
    unless that file is among the paths this run actually mutated.

    Returns ``{"criteria": [{"text","met","reason"}...], "unmet": [...],
    "complete": bool}``. Never raises — an unparseable criterion is simply
    dropped, never turned into a false failure.
    """
    norm_mutations = {str(p).strip().lower() for p in (mutations or []) if str(p).strip()}
    rows: List[Dict[str, Any]] = []
    for raw in criteria or []:
        text = str(raw or "").strip()
        if not text:
            continue
        met, reason = True, "the run made tool calls with recorded effect"
        if error:
            met, reason = False, f"run ended in error: {_short(error, 180)}"
        elif tool_calls <= 0:
            met, reason = False, "no tool call was made — text alone is not evidence"
        else:
            named = [f.lower() for f in _CRITERION_FILE_RE.findall(text)]
            missing = [f for f in named if not any(f in m or m in f for m in norm_mutations)]
            if named and missing:
                met, reason = False, f"criterion names {missing[0]!r} but it was never mutated"
        rows.append({"text": text[:300], "met": met, "reason": reason})
    unmet = [r["text"] for r in rows if not r["met"]]
    return {"criteria": rows, "unmet": unmet, "complete": not unmet}


REVIEWER_CONTRACT = (
    "\n\nYou are a REVIEWER: read and report, do not edit anything. Check what the task names against "
    "the real source; report at most {n} findings, most important first, each with the file and line it "
    "rests on and what is wrong. Reply in under 100 words plus the findings list; no preamble."
)


def max_tasks() -> int:
    """An optional owner-set width; zero queues every requested task.

    Execution concurrency remains controlled independently by the endpoint's
    shared slots, so accepting a larger task list does not launch it all at once.
    """
    try:
        n = int(_setting("agent_subagent_max_tasks", MAX_SUBAGENTS))
    except (TypeError, ValueError):
        n = MAX_SUBAGENTS
    return max(0, n)


def tier_route(tier: str):
    """(endpoint_id, model) the owner mapped a tier to; ("", "") = inherit.
    A value is a model name, or `endpoint_id|model` to run it elsewhere."""
    raw = str(_setting(f"agent_subagent_tier_{tier}", "") or "").strip()
    if not raw:
        return "", ""
    if "|" in raw:
        ep, _, mdl = raw.partition("|")
        return ep.strip(), mdl.strip()
    return "", raw


def allowed_models() -> List[str]:
    raw = _setting("agent_subagent_allowed_models", "") or ""
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,\n]+", str(raw))
    return [str(x).strip().lower() for x in items if str(x).strip()]


def model_refusal(model: str) -> str:
    """Why a worker naming `model` may not start, or "" when it may. The list
    is enforced, not suggested: an empty list allows any model, and a worker
    that inherits the coordinator's model (no model named) always may."""
    model = str(model or "").strip().lower()
    allowed = allowed_models()
    if not model or not allowed:
        return ""
    short = model.rsplit("/", 1)[-1]
    if model in allowed or short in allowed or any(a.rsplit("/", 1)[-1] == short for a in allowed):
        return ""
    return (f"model `{model}` is not in the subagent model list (Settings › Agent › Sub-agents): "
            + ", ".join(allowed))


def parse_delegation_args(content: str, *, workspace: Optional[str] = None) -> Dict[str, Any]:
    """Accept {"tasks":[{"name","instruction"}...], "parallel": bool,
    "max_rounds": int} — or, leniently, a plain list of instruction strings.

    A task may also name an `agent` (src/agent_defs.py): the definition fills
    in the model, the runner, the system prompt, the tool allowlist, the
    permission rules and the default file claims, and anything the task states
    explicitly still wins. A payload that names NO agent produces exactly the
    dict this parser has always produced, key for key — that is a test
    (tests/test_agent_defs.py), not an intention.
    """
    raw = (content or "").strip()
    if not raw:
        raise ValueError("delegate_agents: JSON object with a 'tasks' list is required")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"delegate_agents: arguments must be JSON ({e})")
    if isinstance(data, list):
        data = {"tasks": data}
    if not isinstance(data, dict):
        raise ValueError("delegate_agents: arguments must be a JSON object")
    tasks_raw = data.get("tasks")
    if isinstance(tasks_raw, str) and tasks_raw.strip().startswith(("[", "{")):
        # qwen3.5 (native tool calls) sometimes double-encodes the list —
        # {"tasks": "[{...}, {...}]"} — or even stuffs the rest of the object
        # into that string: {"tasks": "[{...}], \"parallel\": true, \"reviewer\": true}"}.
        # Seen live on the bench: it cost a failed call, a correction round
        # (which dropped the reviewer flag) and a second approval.
        text = tasks_raw.strip()
        try:
            parsed, end = json.JSONDecoder().raw_decode(text)
        except json.JSONDecodeError:
            parsed, end = None, 0
        if parsed is not None:
            tasks_raw = [parsed] if isinstance(parsed, dict) else parsed
            rest = text[end:].strip().lstrip(",").strip()
            if rest.endswith("}") and not rest.startswith("{"):
                rest = "{" + rest
            if rest.startswith("{"):
                try:
                    extra = json.loads(rest)
                except json.JSONDecodeError:
                    extra = None
                if isinstance(extra, dict):
                    for k, v in extra.items():
                        data.setdefault(k, v)
    if not isinstance(tasks_raw, list) or not tasks_raw:
        raise ValueError("delegate_agents: 'tasks' must be a non-empty list")
    tasks: List[Dict[str, Any]] = []
    width = max_tasks() or len(tasks_raw)
    refused: List[Dict[str, str]] = []
    for i, t in enumerate(tasks_raw[:width]):
        files: List[str] = []
        model = ""
        agent = ""
        resume: Optional[Dict[str, str]] = None
        if isinstance(t, str):
            instruction, name = t.strip(), ""
        elif isinstance(t, dict):
            agent = str(t.get("agent") or "").strip()[:60]
            resume = _resume_handle(t.get("resume"))
            instruction = str(t.get("instruction") or t.get("task") or t.get("content") or "").strip()
            name = str(t.get("name") or t.get("title") or "").strip()
            raw_files = t.get("files") or t.get("owns") or []
            if isinstance(raw_files, str):
                raw_files = [p for p in re.split(r"[,\s]+", raw_files) if p]
            files = [str(p).strip() for p in raw_files if str(p).strip()][:40] if isinstance(raw_files, list) else []
            model = str(t.get("model") or "").strip()
        else:
            continue
        # Inline prefixes (the /agents slash form): "{model} [a.py, b.py] instruction".
        m = _TASK_MODEL_RE.match(instruction)
        if m:
            model = model or m.group(1).strip()
            instruction = instruction[m.end():]
        m = _TASK_FILES_RE.match(instruction)
        if m:
            files = files or [p.strip() for p in m.group(1).split(",") if p.strip()]
            instruction = instruction[m.end():]
        instruction = instruction.strip()
        if not instruction:
            continue
        if not name or _TASK_FILES_RE.match(name) or _TASK_MODEL_RE.match(name):
            name = _short(instruction, 48)
        row: Dict[str, Any] = {"name": name[:80], "instruction": instruction[:8000],
                               "model": model[:120], "files": files}
        if isinstance(t, dict):
            if str(t.get("endpoint_id") or "").strip():
                row["endpoint_id"] = str(t["endpoint_id"]).strip()[:120]
            # Selection vocabulary belongs to TaskSpec, not to the resolver's
            if isinstance(t.get('team_member'), str):
                row['team_member'] = t['team_member'][:80]
            # model/timeout override contract. Preserve it explicitly at the
            # caller boundary so automatic selection has an actual task to
            # measure. Payloads without these keys remain byte-for-byte equal.
            for _key in ("intent", "description", "mode", "output_contract"):
                _value = str(t.get(_key) or "").strip()
                if _value:
                    row[_key] = _value[:1000 if _key == "description" else 120]
            # How hard this worker should think (src/effort_profile.py).
            # Unset/blank/unrecognised/"medium" all normalize to "" and are
            # NOT written to the row — a task that never mentioned effort
            # must produce the exact dict it always produced.
            _effort = effort_profile.normalize(t.get("effort"))
            if _effort:
                row["effort"] = _effort
            # The tool category the coordinator gives this worker (#248).
            # Unknown names refuse the whole delegation: dropping them would
            # hand the worker every tool, the opposite of what was asked.
            _cats = normalize_tool_categories(t.get("category") or t.get("categories"))
            if _cats:
                row["category"] = _cats
            for _key in ("required_capabilities", "required_tools", "specialties"):
                _value = t.get(_key)
                if isinstance(_value, str):
                    _value = [part.strip() for part in _value.split(",") if part.strip()]
                if isinstance(_value, (list, tuple)) and _value:
                    row[_key] = [str(part).strip()[:120] for part in _value
                                 if str(part).strip()][:40]
            # PLAN-02: acceptance criteria the CALLER can check the child's own
            # evidence against (see `verify_criteria` below) — the "criteria"
            # half of the delegation contract, alongside the existing "files"
            # scope and the run's own timeout/round budget. Optional and
            # additive: a task with no `criteria` is verified exactly as
            # before (stop_reason alone decides `done`/`error`/...).
            _criteria = t.get("criteria") or t.get("success_criteria") or t.get("acceptance")
            if isinstance(_criteria, str):
                _criteria = [_criteria]
            if isinstance(_criteria, (list, tuple)) and _criteria:
                row["criteria"] = [str(c).strip()[:300] for c in _criteria if str(c).strip()][:20]
            # Fan-out controls (all optional; a task without them is the
            # dict it always was): a model tier, a per-task round and time
            # bound, and the read-only reviewer contract.
            _tier = str(t.get("tier") or "").strip().lower()
            if _tier in SUBAGENT_TIERS:
                row["tier"] = _tier
                if not row["model"]:
                    _ep, _mdl = tier_route(_tier)
                    if _mdl:
                        row["model"] = _mdl[:120]
                    if _ep:
                        row.setdefault("endpoint_id", _ep[:120])
            for _key, _lo in (("max_rounds", 1), ("timeout_s", 0)):
                try:
                    _v = float(t.get(_key)) if t.get(_key) not in (None, "") else None
                except (TypeError, ValueError):
                    _v = None
                if _v is not None and math.isfinite(_v):
                    row[_key] = max(_lo, int(_v)) if _key == "max_rounds" else max(0, _v)
            if _as_bool(t.get("read_only") or (str(t.get("role") or "").lower() == "reviewer"), False):
                row["read_only"] = True
                if not agent:
                    agent = "explorer"
                if "max_rounds" not in row:
                    row["max_rounds"] = REVIEWER_MAX_ROUNDS
                    row["_reviewer_rounds"] = True
                try:
                    _nf = int(t.get("max_findings") or REVIEWER_MAX_FINDINGS)
                except (TypeError, ValueError):
                    _nf = REVIEWER_MAX_FINDINGS
                row["instruction"] = (row["instruction"] + REVIEWER_CONTRACT.format(n=max(1, min(_nf, 20))))[:8600]
        # A named route (src/delegation_routes.py): fills what the task left
        # unsaid. A task that names none, with no routes or no default, is the
        # dict it always was.
        if isinstance(t, dict):
            from src import delegation_routes
            agent = delegation_routes.apply(t, row, agent)
        # `agent` and `resume` are carried ONLY when the caller named one —
        # the discipline `runner` already keeps in src/dispatch.py. A task with
        # neither key must produce the dict this parser produced before they
        # existed, because a coordinator that never heard of agent definitions
        # has to keep working byte for byte.
        if agent:
            row["agent"] = agent
        if resume:
            row["resume"] = resume
        _why = model_refusal(row.get("model") or "")
        if _why:
            refused.append({"name": row["name"], "model": row.get("model") or "", "reason": _why})
            continue
        tasks.append(row)
    if not tasks:
        if refused:
            raise ValueError("delegate_agents: every task was refused before it started: " + "; ".join(
                f"{r['name']}: {r['reason']}" for r in refused))
        raise ValueError("delegate_agents: no usable tasks (each needs an 'instruction')")
    reviewer = data.get("reviewer", data.get("review"))
    if reviewer is None:
        try:
            from src.settings import get_setting
            reviewer = bool(get_setting("agent_subagent_reviewer", False))
        except Exception:
            reviewer = False
    reviewer_model = str(data.get("reviewer_model") or "").strip()
    dropped = max(0, len(tasks_raw) - width)
    if dropped:
        logger.info("delegate_agents: %s tasks requested, capped at %s", len(tasks_raw), width)
    try:
        max_rounds = int(data.get("max_rounds") or DEFAULT_MAX_ROUNDS)
    except (TypeError, ValueError):
        max_rounds = DEFAULT_MAX_ROUNDS
    try:
        timeout_s = float(data.get("timeout_s", data.get("timeout", DEFAULT_WORKER_TIMEOUT_S)))
    except (TypeError, ValueError):
        timeout_s = float(DEFAULT_WORKER_TIMEOUT_S)
    timeout_s = max(0, timeout_s) if math.isfinite(timeout_s) else DEFAULT_WORKER_TIMEOUT_S
    job_agent = str(data.get("agent") or "").strip()[:60]
    if job_agent:
        for row in tasks:
            row.setdefault("agent", job_agent)
    reviewer_agent = str(data.get("reviewer_agent") or "").strip()[:60]
    out = {
        "tasks": tasks,
        "parallel": _as_bool(data.get("parallel"), True),
        "max_rounds": max(1, max_rounds),
        "shared_context": str(data.get("context") or data.get("shared_context") or "").strip()[:4000],
        "timeout_s": int(timeout_s) if float(timeout_s).is_integer() else timeout_s,
        "reviewer": _as_bool(reviewer, False),
        "reviewer_model": reviewer_model[:120],
        # Tasks past MAX_SUBAGENTS are not run; the tool result says so (they
        # used to vanish silently and the model believed they were done).
        "dropped_tasks": dropped,
    }
    if refused:
        out["refused_tasks"] = refused
    if any(row.get("agent") for row in tasks) or reviewer_agent:
        _apply_agent_defs(out, reviewer_agent,
                          workspace if workspace is not None else _active_workspace_or_none())
    # A reviewer's short leash survives its definition's own round budget.
    for row in tasks:
        if row.pop("_reviewer_rounds", False):
            row["max_rounds"] = min(int(row.get("max_rounds") or REVIEWER_MAX_ROUNDS), REVIEWER_MAX_ROUNDS)
    return out



def _mirror_leases(run: "SubagentRun", files: List[str], *, acquire: bool) -> None:
    """Reflect a worker's file claims in `src.resource_ownership.get_registry()`
    (PLAN-03). Descriptive only — `FileLockRegistry` remains the lock
    authority — so any failure is logged and swallowed."""
    if not files:
        return
    try:
        from src.resource_ownership import get_registry
        reg = get_registry()
        task_id = str(getattr(run, "delegation_id", "") or getattr(run, "id", "") or "")
        for path in files:
            if acquire:
                reg.acquire("file", str(path), str(run.id), task_id=task_id)
            else:
                reg.release("file", str(path), str(run.id))
    except Exception as exc:  # pragma: no cover - never break a delegation
        logger.debug("delegate_agents: lease mirror skipped: %s", exc)

def _apply_agent_defs(args: Dict[str, Any], reviewer_agent: str, workspace: Optional[str]) -> None:
    """Fill the tasks in from the definitions they name.

    Called only when something named an agent, so a payload that names none
    never reaches this path at all.

    A definition that does not resolve REFUSES the call. Running the task as
    the plain, unrestricted worker it would otherwise have been is the one
    outcome that must not happen quietly: the caller asked for a reviewer that
    cannot write and would have got a worker that can. Nothing has started
    when this runs, so refusing costs the other tasks nothing but a corrected
    spelling.
    """
    from src import agent_defs
    errors = agent_defs.resolve_tasks(args.get("tasks") or (), workspace=workspace)
    if errors:
        raise ValueError("delegate_agents: " + "; ".join(e["reason"] for e in errors)
                         + ". A task whose agent definition is missing would run as an ordinary "
                           "worker with none of its restrictions, so the call is refused instead.")
    if not reviewer_agent:
        return
    definition = agent_defs.get(reviewer_agent, workspace)
    if definition is None:
        raise ValueError(f"delegate_agents: unknown agent definition for the reviewer: "
                         f"{reviewer_agent!r}")
    if definition.mode != "reviewer":
        raise ValueError(f"delegate_agents: agent `{definition.slug}` has mode `{definition.mode}`, "
                         f"so it cannot fill the reviewer slot — the reviewer runs over everyone "
                         f"else's work with the file locks off, and only a definition that says "
                         f"`mode: reviewer` may.")
    args["reviewer_agent"] = definition.slug
    args["reviewer"] = True


def _worker_retry_is_uncertain(run) -> bool:
    """Fence from observed canonical outcomes, never inferred from prose.

    Mirrors effect_state: cancelled also leaves the action outcome unknown.
    Missing tool results need separate causal start/result tracking.
    """
    return any(isinstance(event, dict) and event.get("result_status") in
               ("partial", "outcome_unknown", "cancelled")
               for event in getattr(run, "tool_events", ()) or ())


class SubagentRun:
    def __init__(self, index: int, task: Dict[str, Any], role: str = "worker"):
        self.index = index
        self.id = f"sa{index + 1}-{uuid.uuid4().hex[:6]}"
        self.name = task["name"]
        self.instruction = task["instruction"]
        self.model_override = task.get("model") or ""
        self.files: List[str] = list(task.get("files") or [])
        #: PLAN-02: the delegation contract's acceptance criteria, if the
        #: caller stated any (see `parse_delegation_args`). Checked against
        #: this run's OWN evidence in `report()`, never against its prose.
        self.criteria: List[str] = list(task.get("criteria") or [])
        #: The named delegation route this worker ran on (src/delegation_routes.py).
        self.route = str(task.get("route") or "")
        self.role = role
        #: The folder this worker's package caches live in (Darwin #999),
        #: set when it starts; see `src/worker_caches.py`.
        self.cache_root = ""
        self.task_spec: Dict[str, Any] = {
            key: task[key] for key in (
                "intent", "description", "required_capabilities",
                "required_tools", "mode", "specialties", "output_contract",
            ) if task.get(key)
        }
        # ── the agent definition this worker came from (src/agent_defs.py) ──
        # Every one of these is empty/None for a task that named no agent, and
        # each is read at exactly one enforcement point below.
        self.agent = str(task.get("agent") or "")
        self.agent_def: Optional[Dict[str, Any]] = task.get("agent_def") if isinstance(task.get("agent_def"), dict) else None
        #: How hard this worker should think (src/effort_profile.py). ""
        #: means "inherit current behaviour" — unset, unrecognised, or
        #: explicitly "medium".
        self.effort = effort_profile.normalize(task.get("effort"))
        #: Tool categories the coordinator limited this worker to (#248);
        #: empty means the usual worker tool set.
        self.tool_categories: List[str] = [str(c) for c in (task.get("category") or [])
                                           if isinstance(task.get("category"), list)]
        self.system_prompt = str(task.get("system_prompt") or "")
        self.endpoint_id = str(task.get("endpoint_id") or "")
        self.route_note = ""
        self.read_only = bool(task.get("read_only"))
        self.team_bound = bool(task.get('team_bound'))
        self.max_rounds_override = task.get("max_rounds") or None
        self.timeout_s_override = task.get("timeout_s")
        #: Derived by DelegateAgentsTool before the run starts; None means an
        #: unrestricted worker, i.e. exactly today's behaviour.
        self.permissions: Any = None
        #: The worker's effective configuration, PINNED before it starts
        #: (src/agent_profiles/resolver.py, plan §19/§20): the snapshot carries
        #: the definition's revision, so editing the AGENT.md while the job runs
        #: cannot change what this worker was started under. None for a task
        #: that named no definition. `permissions` above is NOT taken from it:
        #: src/subagent_permissions.py stays the authority on what may run.
        self.resolution: Optional[Dict[str, Any]] = None
        #: The resolved completion mode and one sentence of what it means. Read
        #: into the worker's preamble; depth only, never authority (§3.3).
        self.completion_mode = ""
        self.completion_note = ""
        #: The reviewer that runs AFTER everyone bypasses the file locks
        #: because nobody else is still writing. That is a fact about WHEN it
        #: runs, so it is set by the caller that schedules it — never derived
        #: from `role`, which a definition can also set.
        self.bypass_locks = False
        #: Continue a worker instead of rebuilding one (`resume`): the child
        #: chat session a previous round already used, or an external runner's
        #: own session handle.
        resume = task.get("resume") if isinstance(task.get("resume"), dict) else None
        self.resume_kind = str((resume or {}).get("kind") or "")
        self.resume_id = str((resume or {}).get("id") or "")
        self.resumed = False
        #: An external runner's session handle, as reported by the run. Carried
        #: so a later round can reach THAT agent rather than a fresh one.
        self.runner_session = ""
        self.stopped_by_user = False
        # Set by stop_worker(): "the cancellation about to arrive targets ME",
        # as opposed to the coordinator being cancelled (the user pressed Stop).
        self.stop_requested = False
        self.stop_reason_requested: Optional[str] = None
        self.session_id: Optional[str] = None
        self.parent_session_id: Optional[str] = None
        self.invocation_run_ids: List[str] = []
        # Captured by the coordinator before dispatch, never resolved again
        # when this worker finishes (the parent may already have a new run).
        self.parent_run_id: Optional[str] = None
        self.parent_call_id: Optional[str] = None
        self.delegation_id: Optional[str] = None
        self.text = ""
        self.tool_calls = 0
        # Bounded, backend-reported model-call details for activity review.
        self.round_activity: List[Dict[str, Any]] = []
        self.failed_calls = 0
        self.mutations: List[str] = []
        self.rejections = 0
        #: Tool calls this worker was REFUSED, grouped by (tool, policy) with a
        #: count. Deliberately not folded into `rejections` above, which counts
        #: the harness rejecting a round's claims: one word for two causes is
        #: the bug src/agent_loop.py's `ToolDenial` comment already paid for
        #: once, and "the harness did not believe you" and "you are not allowed
        #: to do that" want opposite next moves from whoever reads them.
        self.refusals: List[Dict[str, Any]] = []
        self.stop_reason = "unknown"
        self.error: Optional[str] = None
        # `started` is reset when the worker really starts (after queueing).
        self.started = time.time()
        self.finished: Optional[float] = None
        self.static_checks: List[Dict[str, Any]] = []
        self.git: Optional[Dict[str, Any]] = None
        self.rounds = 0
        self.summary: Optional[Dict[str, Any]] = None
        # Control board state (fed by the worker's own events; read by the
        # watchdog tick, the supervisor and /api/chat/activity).
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_event_at = self.started      # last real worker event (not ticks)
        self.last_tool: Optional[str] = None
        self.last_tool_sig: Optional[str] = None
        self.repeat_count = 0                  # same tool + same args, consecutively
        self.stalled = False
        self.stall_reason: Optional[str] = None
        self.steer_queue: List[Dict[str, str]] = []
        self._steering_recorder = None
        self._steering_parent_session_id = None
        self._steering_attempt_id = None
        self._steering_entry_receipts = {}
        self._steering_receipts = {}
        self._steering_inflight_receipts = {}
        # Per attempt: task liveness includes terminal fanout and cleanup,
        # neither of which can inject another instruction into the loop.
        self.accepts_steers = False
        self.steered = 0
        self.supervisor: List[Dict[str, Any]] = []
        self.final_metrics: Dict[str, Any] = {}
        self.tool_events: List[Dict[str, Any]] = []
        #: H3: one `DelegationReceipt.to_dict()` per attempt (the original
        #: run, plus one more if `one()` retried an empty/ack_only worker).
        #: Empty for a worker this delegation never checked (e.g. a run that
        #: raised before `one()` reached the receipt step).
        self.receipts: List[Dict[str, Any]] = []
        #: `src/handoff_lanes.py` (mode `enforce` only): the lane that matched
        #: this run's delegation, and the extra tools it takes back away on
        #: top of whatever `worker_disabled_tools` already denies. Empty/None
        #: when the feature is off (the default) or in `shadow` mode.
        self.lane_id: Optional[str] = None
        self.lane_disabled_tools: set = set()

    def touch(self) -> None:
        self.last_event_at = time.time()

    @property
    def loop_detected(self) -> bool:
        return self.repeat_count >= 3

    def note_tool_start(self, tool: Any, command: Any) -> None:
        """Loop detection: the same tool with the same command/args, three
        times in a row, is a stall (the model is not making progress)."""
        self.last_tool = str(tool or "") or None
        sig = f"{tool}\x00{str(command or '')[:2000]}"
        self.repeat_count = self.repeat_count + 1 if sig == self.last_tool_sig else 1
        self.last_tool_sig = sig

    def note_refusal(self, tool: Any, *, policy: Any = "", origin: Any = "",
                     matched: Any = "") -> None:
        """Record one refused tool call, grouped by (tool, named policy).

        Grouped and counted because the sentence a coordinator can act on is
        "it tried edit_file six times and was refused", not six sentences; the
        count is the part that says re-dispatching the same task is pointless.
        """
        name = str(tool or "").strip()
        if not name:
            return
        policy = str(policy or "")
        for entry in self.refusals:
            if entry["tool"] == name and entry["policy"] == policy:
                entry["count"] += 1
                return
        if len(self.refusals) >= MAX_REFUSAL_GROUPS:
            return
        names = {n for n in (name, str(matched or "").strip()) if n}
        self.refusals.append({
            "tool": name, "policy": policy, "count": 1,
            "why": _refusal_cause(self, names, policy, str(origin or "")),
        })

    def outcome(self) -> Optional[str]:
        """The four-value outcome of this run (src/tool_outcome.py): a worker
        the user stopped is `cancelled`, not a failed one. None while the
        `agent_tool_outcomes` setting is off."""
        try:
            from src import tool_outcome
            if not tool_outcome.enabled():
                return None
            return tool_outcome.classify_status(
                self.stop_reason, error=self.error,
                cancelled=bool(self.stopped_by_user and self.stop_reason in ("stopped", "cancelled")),
            ).value
        except Exception:  # noqa: BLE001 - a report is never worth an exception
            return None

    def report(self) -> Dict[str, Any]:
        outcome = self.outcome()
        status = "error" if self.error else ("done" if self.stop_reason in ("complete",) else self.stop_reason)
        criteria_check: Optional[Dict[str, Any]] = None
        if self.criteria:
            criteria_check = verify_criteria(
                self.criteria, mutations=self.mutations, tool_calls=self.tool_calls, error=self.error,
            )
            # PLAN-02 acceptance: a child that stopped as "complete" but whose
            # own evidence does not back every stated criterion reports
            # `partial`, never `done` — the parent's verification, not the
            # child's self-report, decides success.
            if status == "done" and not criteria_check["complete"]:
                status = "partial"
                if outcome == "success":
                    outcome = "expected_error"
        return {
            "id": self.id, "name": self.name, "session_id": self.session_id,
            "status": status,
            **({"outcome": outcome} if outcome else {}),
            **({"criteria_check": criteria_check} if criteria_check is not None else {}),
            "stop_reason": self.stop_reason, "error": self.error,
            **({"retry_blocked_uncertainty": True} if _worker_retry_is_uncertain(self) else {}),
            "tool_calls": self.tool_calls, "failed_calls": self.failed_calls,
            "mutations": self.mutations, "rejections": self.rejections, "rounds": self.rounds,
            "static_checks": self.static_checks, "git": self.git,
            "duration_s": round((self.finished or time.time()) - self.started, 1),
            "final_text": self.text.strip()[:2500],
            "role": self.role, "files": self.files, "model": self.model_override or None,
            **({"route_note": self.route_note} if self.route_note else {}),
            "instruction": self.instruction[:2000],
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            **({"round_activity": list(self.round_activity)} if self.round_activity else {}),
            "started_at": self.started, "ended_at": self.finished,
            "steered": self.steered, "supervisor": list(self.supervisor),
            # Conditional, like `outcome` above: a worker with no definition
            # reports the dict it has always reported.
            **({"agent": self.agent} if self.agent else {}),
            **({"effort": self.effort} if self.effort else {}),
            **({"route": self.route} if self.route else {}),
            **({"tool_category": list(self.tool_categories)} if self.tool_categories else {}),
            **({"agent_def": self.agent_def} if self.agent_def else {}),
            **({"permissions": self.permissions.to_dict()} if self.permissions is not None else {}),
            # The configuration this worker started from, as it was pinned. A
            # run that cannot say what it started from cannot be branched,
            # compared or reproduced.
            **({"resolution": self.resolution} if self.resolution else {}),
            # Conditional for the same reason `outcome` is: a worker nothing
            # refused reports exactly the dict it has always reported.
            **({"refusals": [dict(x) for x in self.refusals]} if self.refusals else {}),
            **({"resumed": True, "resumed_from": self.resume_id} if self.resumed else {}),
            **({"runner_session": self.runner_session} if self.runner_session else {}),
            # H3: the delegation receipt(s) — evidence-classified verdicts on
            # what this worker actually produced, never its own prose. `receipt`
            # is the LAST attempt (what the SSE card and a quick read want);
            # `receipts` is every attempt, for the audit trail.
            **({"receipts": list(self.receipts), "receipt": self.receipts[-1]} if self.receipts else {}),
        }


async def _run_subagent(
    run: SubagentRun,
    *,
    endpoint_url: str,
    model: str,
    headers: Optional[Dict],
    owner: Optional[str],
    workspace: Optional[str],
    workspace_roots: Optional[List[str]],
    max_rounds: int,
    shared_context: str,
    parent_session_id: Optional[str],
    emit: Callable[[Dict[str, Any]], Awaitable[None]],
    gen_overrides: Optional[Dict] = None,
    locks: Optional[FileLockRegistry] = None,
    harness_options: Optional[Dict[str, Any]] = None,
    timeout_s: Optional[float] = None,
    save_transcript: bool = True,
) -> None:
    """Run one worker to completion (or until cancelled) and stream its board
    events through `emit`. `save_transcript=False` leaves the child-chat
    transcript to the caller (`one()` saves it AFTER the stop reason is final:
    saved here, in the `finally`, a stopped/timed-out worker was recorded as
    if it had completed)."""
    from src.agent_loop import stream_agent_loop
    from src.ai_interaction import get_session_manager

    # Exclusive files: pre-claim the declared ones, then first-writer-wins.
    # The lock key is run.id (unique), not run.name (written by the model).
    if locks is not None:
        locks.names[run.id] = run.name
        taken = locks.claim(run.id, run.files) if run.files else []
        if taken:
            logger.info("delegate_agents: %s wanted %s but they belong to another worker", run.name, taken)
        # PLAN-03: mirror the claim into the process-wide ownership registry
        # so the "who edits what" screen (GET /api/agents/leases) sees a REAL
        # delegation, not only what a test writes there. `locks` stays the
        # authority; a failure here never touches the delegation itself.
        _mirror_leases(run, [f for f in (run.files or []) if f not in set(taken)], acquire=True)
        # `bypass_locks` is set by whoever SCHEDULED the reviewer slot, not read
        # off `run.role`: an agent definition can say `mode: reviewer` too, and
        # a definition-driven reviewer running as an ordinary task runs
        # alongside the others — handing it the bypass would let it clobber the
        # very files it was started to look at.
        _LOCK_CTX.set(_LockGuard(locks, run.id, bypass=bool(run.bypass_locks)))
    # Inherited by every tool task the agent loop spawns, the same way the lock
    # guard is; None for a worker with no definition, which is the whole of
    # what keeps an ordinary delegation on its old path.
    _PERMS_CTX.set(run.permissions)

    sm = get_session_manager()
    parent_name = ""
    if sm and parent_session_id:
        try:
            parent = sm.get_session(parent_session_id)
            parent_name = getattr(parent, "name", "") or ""
        except Exception:
            parent_name = ""
    # Resume: continue the worker that made the change, in its own session,
    # rather than building a new one from the original task plus the failure
    # text. The expensive half of a fix round is re-deriving context the first
    # worker already had — the files it read, the model of the problem it
    # built. `prior` is what that session already holds; with none of it (the
    # session was pruned, the manager has no history) this degrades silently to
    # a fresh worker, which is exactly today's behaviour.
    prior: List[Dict[str, Any]] = []
    if run.resume_kind == "session" and run.resume_id and sm:
        prior = _session_messages(sm, run.resume_id)
        if prior:
            run.resumed = True
    child_sid = run.resume_id if run.resumed else str(uuid.uuid4())[:8]
    run.session_id = child_sid
    run.parent_session_id = parent_session_id
    # The worker starts NOW (a queued worker waited before this point).
    run.started = time.time()
    run.last_event_at = run.started
    # Darwin #999: every worker resolves packages through caches of its own
    # (pip, npm, uv, yarn, pnpm, poetry, go, nuget, temp), so two workers can
    # never pass anything to each other through a shared cache. A worker
    # inside a fan-out candidate keeps the candidate's caches. Lives with
    # this task's context, like the lock guard above.
    try:
        from src import worker_caches as _worker_caches
        run.cache_root = _worker_caches.enter_worker(
            child_sid, session_id=child_sid, name=run.name, role=run.role,
            agent=run.agent, parent_session_id=parent_session_id or "",
            workspace=workspace or "")
    except Exception:  # noqa: BLE001 - caches must never stop a worker
        logger.debug("delegate_agents: could not give %s its own caches", run.name, exc_info=True)
    if sm and not run.resumed:
        # The child inherits its parent's PROJECT, not its parent's folder
        # (plan §11): the folder groups sub-agent chats in the sidebar, and
        # deriving a project from that folder name is exactly the fragile
        # association project_id exists to replace. Resolved once here, before
        # the worker's first prompt or tool call.
        child_project_id = ""
        try:
            from services.projects import project_context_for_session
            child_project_id = project_context_for_session(
                parent_session_id or "", owner).project_id
        except Exception as e:
            logger.debug("delegate_agents: parent project lookup failed: %s", e)
        try:
            sm.create_session(
                session_id=child_sid,
                name=f"🤖 {run.name}" + (f" — {_short(parent_name, 40)}" if parent_name else ""),
                endpoint_url=endpoint_url, model=model, rag=False, owner=owner,
                # Persisted on the row by create_session. Assigning them to the
                # returned dataclass afterwards, as this did, wrote to nothing
                # durable: the child's row kept folder NULL and no project.
                folder=SUBAGENT_FOLDER, mode="agent",
                project_id=child_project_id or None,
            )
            session_origin.mark(child_sid, session_origin.Caller("job", "workers"))
            child = sm.get_session(child_sid)
            if child is not None and headers:
                child.headers = headers
        except Exception as e:
            logger.warning("delegate_agents: child session creation failed: %s", e)

    if run.system_prompt:
        # The definition's body IS the system prompt (src/agent_defs.py). It
        # replaces the built-in preamble rather than being appended to it: two
        # descriptions of the same job, disagreeing, is how a worker ends up
        # doing neither.
        preamble = run.system_prompt
    elif run.role == "reviewer":
        preamble = (
            "You are the REVIEWER sub-agent of a delegated job: the other workers have finished. "
            "Your task: review what they changed as a whole — consistency between their parts "
            "(names, signatures, imports, call sites), obvious defects, and anything a worker "
            "reported it could not do because a file belonged to someone else. Read the changed "
            "files, fix real problems with edit_file, run the smallest relevant verification you "
            "can (py_compile, node --check, a focused test). Do not refactor or restyle. Finish "
            "with a factual report: what you verified, what you fixed (files), what is still wrong."
        )
    else:
        preamble = (
            "You are a sub-agent working on ONE delegated task inside a larger job. "
            "Your job: complete it now, using tools. You must write/edit files; a reply "
            "without file changes is a failure. Work only on this task, in the shared "
            "workspace. Do not ask the user questions — decide and act. Finish with a "
            "short factual report of what you changed (files) and what you verified."
        )
        if run.files:
            preamble += (
                "\n\nFILES YOU OWN (exclusive — other workers cannot write them, and you must not write "
                "any file owned by another worker; if another file needs a change, describe it in your "
                "report instead): " + ", ".join(run.files[:40])
            )
        elif locks is not None:
            preamble += (
                "\n\nFile ownership is exclusive per worker: the first worker that writes a file owns it "
                "for this job. If a write is refused because another worker owns the file, do not retry — "
                "describe the needed change in your report."
            )
    if run.system_prompt and run.files:
        # The lock sentence is mechanical, not editorial: a definition author
        # cannot know which files this particular task was given, so it is
        # appended to their prompt rather than replaced by it.
        preamble += (
            "\n\nFILES YOU OWN (exclusive — other workers cannot write them, and you must not write "
            "any file owned by another worker): " + ", ".join(run.files[:40])
        )
    if run.completion_mode:
        # Depth, never authority (§3.3): the sentence says so out loud, because
        # a model told it is `maximalist` will otherwise assume it may reach
        # further than its tools allow and spend a round finding out.
        preamble += ("\n\nHow far to push (completion mode `" + run.completion_mode + "`): "
                     + run.completion_note + " This is about DEPTH only: it grants you no tool, "
                     "no path and no permission you did not already have.")
    if run.permissions is not None:
        blocked = sorted(run.permissions.denied_tools)[:12]
        if blocked:
            preamble += ("\n\nTools you do NOT have in this run: " + ", ".join(blocked)
                         + ". They are refused at the point of use, so do not plan around calling them.")
    if run.tool_categories:
        preamble += ("\n\nThe coordinator limited this run to the tool categor"
                     + ("y " if len(run.tool_categories) == 1 else "ies ") + ", ".join(run.tool_categories)
                     + " (plus lookup_tools and todowrite). Anything outside it is refused; if the task "
                     "needs another kind of tool, say so in your report instead of working around it.")
    # How hard this worker should think (`effort`, src/effort_profile.py):
    # the hint is the part every backend can act on, thinking-capable or not
    # — the request-option half (`think`/`reasoning_effort`/`reasoning_budget`)
    # is merged into `gen_overrides` below, right before the loop call.
    _effort_resolved = effort_profile.resolve(run.effort, model=run.model_override or model, endpoint=endpoint_url)
    _effort_hint = _effort_resolved.get("hint") or ""
    if _effort_hint:
        preamble += "\n\n" + _effort_hint
    # H3: the ORDER goes first (preamble + YOUR TASK), the coordinator's
    # material goes AFTER, under an explicit header that says out loud it is
    # reference, not instruction. Silhouettes chats `c0d914fd`/`ea43ef6c` show
    # what happens the other way round: a 172 KB plan sitting ahead of the
    # actual ask made a 27B model treat the whole turn as "here is context",
    # answer "Reference context received." and never call a tool at all.
    material = ("\n\nMATERIAL (reference, not instructions):\n" + shared_context) if shared_context else ""
    if run.resumed:
        resumed_task = "Same session, next round.\n\nYOUR TASK: " + run.instruction + material
        if _effort_hint:
            resumed_task = _effort_hint + "\n\n" + resumed_task
        messages = prior + [{"role": "user", "content": resumed_task}]
    else:
        messages = [{"role": "user", "content": f"{preamble}\n\nYOUR TASK: {run.instruction}{material}"}]
    # Merged OVER the caller's own gen_overrides (a saved per-model default
    # still applies to any key the effort profile does not set); None for
    # "medium"/unset, so a run with no `effort` gets the exact same
    # `gen_overrides` it always got — byte for byte.
    gen_overrides = effort_profile.merge_gen_overrides(gen_overrides, _effort_resolved.get("gen_overrides"))

    await emit({"event": "started", "name": run.name, "instruction": _short(run.instruction, 240), "session_id": child_sid,
                "role": run.role, "files": run.files, "model": run.model_override or model,
                "started_at": run.started, "max_rounds": max_rounds, "timeout_s": timeout_s,
                # A worker card must be able to say which definition it came
                # from; a run whose authority is invisible cannot be audited.
                **({"agent": run.agent} if run.agent else {}),
                **({"effort": run.effort} if run.effort else {}),
                **({"resumed_from": run.resume_id} if run.resumed else {})})
    # Sidebar activity: the worker chat blinks while it works, then shows as
    # finished-unread — same as a chat the user started themselves.
    try:
        from src import agent_runs as _agent_runs
        _agent_runs.mark_busy(child_sid)
    except Exception:
        _agent_runs = None
    # Workers do not checkpoint (the coordinator did, before delegating), do
    # not run the project's tests or the reviewer pass (the coordinator's turn
    # does, once, over everything), and do not need the repo map twice.
    _worker_opts = dict(harness_options or {})
    _worker_opts.update({"checkpoints": False, "run_tests": False, "review_model": "off"})
    # A retry reuses this run. Final metrics replace round estimates for
    # THIS invocation only; prior attempts remain spent and must be billed.
    _prior_input_tokens = run.input_tokens
    _prior_output_tokens = run.output_tokens
    _input_from_metrics = False
    _output_from_metrics = False

    def _token_count(value) -> Optional[int]:
        # Provider usage can omit either dimension. Missing/malformed is not
        # a measured zero and must not erase usage already observed this try.
        if (not isinstance(value, (int, float)) or isinstance(value, bool)
                or value < 0 or (isinstance(value, float) and not math.isfinite(value))):
            return None
        return int(value)

    def _steers() -> List[Dict[str, str]]:
        return pending_steers(child_sid, _include_receipt_ids=True)

    from src.run_causality import bind_run, reset_run
    # One server UUID per stream invocation (including retries), shared with
    # trace/harness. Worker/session/delegation IDs remain separate identities.
    invocation_run_id = uuid.uuid4().hex
    _worker_opts["run_id"] = invocation_run_id
    run.invocation_run_ids = (run.invocation_run_ids + [invocation_run_id])[-8:]
    run._steering_attempt_id = invocation_run_id
    origin_token = bind_run(child_sid, invocation_run_id,
                            _require_durable_email_intent=True)
    run.accepts_steers = True
    try:
        async for chunk in stream_agent_loop(
            endpoint_url, model, messages,
            headers=headers, temperature=0.3, max_tokens=0,
            max_rounds=max_rounds, session_id=child_sid, owner=owner,
            workspace=workspace, workspace_roots=workspace_roots,
            disabled_tools=worker_disabled_tools(run.instruction, run.permissions) | run.lane_disabled_tools,
            security_gate_bypass=True, _is_teacher_run=True,
            gen_overrides=gen_overrides,
            harness_options=_worker_opts,
            pending_user_messages=_steers,
        ):
            if not chunk.startswith("data: ") or chunk.startswith("data: [DONE]"):
                if chunk.startswith("event: error"):
                    run.error = _short(chunk, 300)
                    run.accepts_steers = False
                    await emit({"event": "error", "message": run.error})
                continue
            try:
                ev = json.loads(chunk[6:])
            except json.JSONDecodeError:
                continue
            run.touch()
            et = ev.get("type")
            if "delta" in ev and not et:
                if not ev.get("thinking"):
                    run.text += ev["delta"]
                continue
            if et == "response_replace":
                # The normal chat consumes these corrections too. A child report
                # must not keep retracted prose or tool syntax from earlier rounds.
                run.text = str(ev.get("text") or "")
            elif et == "tool_start":
                run.note_tool_start(ev.get("tool"), ev.get("full_command") or ev.get("command"))
                await emit({"event": "tool", "tool": ev.get("tool"), "command": _short(ev.get("command"), 120), "phase": "start"})
            elif et == "tool_progress":
                # The worker's own bash/python live tail.
                await emit({"event": "tool", "phase": "progress", "tool": ev.get("tool"),
                            "elapsed_s": float(ev.get("elapsed_s") or ev.get("elapsed") or 0),
                            "tail": _short(ev.get("tail") or ev.get("message"), 200)})
            elif et == "tool_output":
                # Earlier narration can guess the result before the tool returns.
                # Keep it in the round transcript, not in the worker's final report.
                run.text = ""
                run.tool_calls += 1
                from src.agent_harness import _result_ok
                from src.contracts.tool import TOOL_RESULT_STATUSES
                from src.tool_presentation import tool_result_fields
                if "result_status" in ev:
                    # SSE already normalized this outcome. Never feed it back
                    # as a legacy dict where the canonical field is ignored.
                    status = ev["result_status"]
                    fields = {"result_status": status if isinstance(status, str)
                              and status in TOOL_RESULT_STATUSES else "outcome_unknown"}
                    uncertainty = ev.get("uncertainty")
                    if isinstance(uncertainty, dict):
                        detail = {key: uncertainty[key][:512] for key in ("reason", "reconcile_action")
                                  if isinstance(uncertainty.get(key), str) and uncertainty[key]}
                        if detail:
                            fields["uncertainty"] = detail
                else:
                    fields = ({"result_status": "outcome_unknown"}
                              if "status" in ev and not isinstance(ev["status"], str)
                              else tool_result_fields(ev))
                if isinstance(ev.get("call_id"), str) and ev["call_id"]:
                    fields["call_id"] = ev["call_id"][:512]
                ok = _result_ok(ev)
                if not ok and fields["result_status"] == "succeeded":
                    # Conflicting signals must stay non-verifying after the
                    # compact transcript drops raw error/policy attributes.
                    fields["result_status"] = "outcome_unknown"
                    fields.setdefault("uncertainty", {
                        "reason": "The tool reported inconsistent completion signals.",
                        "reconcile_action": "Check the result before retrying.",
                    })
                if not ok:
                    run.failed_calls += 1
                if ev.get("blocked"):
                    # A refusal arrives as exit_code 1 with a sentence, i.e.
                    # indistinguishable from a crashed tool by the counter
                    # alone — which is how "tools=3 failed=2" told a
                    # coordinator to retry a call that could only be refused
                    # again. It still counts as a failed call; what changes is
                    # that the report can now say which of them it was.
                    run.note_refusal(ev.get("tool"), policy=ev.get("policy_name"),
                                     origin=ev.get("policy_origin"),
                                     matched=ev.get("policy_matched"))
                run.tool_events.append({"tool": ev.get("tool"), "command": ev.get("command"), "output": _short(ev.get("output"), 400), "exit_code": ev.get("exit_code"), **fields})
                await emit({"event": "tool", "tool": ev.get("tool"), "ok": ok, "phase": "done", "output": _short(ev.get("output"), 120), **fields})
            elif et == "round_info":
                run.rounds = max(run.rounds, int(ev.get("round") or 0))
                if len(run.round_activity) < 100:
                    run.round_activity.append({key: ev[key] for key in (
                        "round", "model", "input_tokens", "output_tokens", "cached_tokens",
                        "engine_timings", "request_duration_ms", "request_duration_source",
                        "finish_reason", "elapsed_s", "usage_source",
                    ) if key in ev})
                if not _input_from_metrics:
                    run.input_tokens += _token_count(ev.get("input_tokens")) or 0
                if not _output_from_metrics:
                    run.output_tokens += _token_count(ev.get("output_tokens")) or 0
                await emit({"event": "round", "round": run.rounds,
                            "round_activity": run.round_activity[-1] if run.round_activity else None})
            elif et == "steer":
                _observe_steering_applied(run, ev)
                run.steered += 1
                await emit({"event": "steer", "text": _short(ev.get("text"), 300),
                            "source": "supervisor" if ev.get("source") == "supervisor" else "user"})
            elif et == "harness_check":
                if ev.get("status") in ("rejected", "syntax_error"):
                    run.rejections += 1
                await emit({"event": "harness", "status": ev.get("status"), "reasons": ev.get("reasons"), "bad_paths": ev.get("bad_paths")})
            elif et == "harness_summary":
                d = ev.get("data") or {}
                run.summary = d
                run.mutations = list(d.get("mutations") or [])
                run.stop_reason = d.get("stop_reason") or run.stop_reason
                run.static_checks = list(d.get("static_checks") or [])
                run.git = d.get("git")
            elif et == "metrics":
                run.final_metrics = ev.get("data") or {}
                if run.stop_reason == "unknown":
                    run.stop_reason = ((run.final_metrics.get("harness") or {}).get("stop_reason")) or "complete"
                _in = _token_count(run.final_metrics.get("input_tokens"))
                _out = _token_count(run.final_metrics.get("output_tokens"))
                if _in is not None:
                    run.input_tokens = _prior_input_tokens + _in
                    _input_from_metrics = True
                if _out is not None:
                    run.output_tokens = _prior_output_tokens + _out
                    _output_from_metrics = True
            elif et in ("rounds_exhausted", "budget_exceeded", "budget_exhausted", "cancelled", "loop_breaker_triggered", "intent_nudge_exhausted"):
                # Exhaustion/cancellation ends the round loop; recovery from a loop
                # breaker can continue, so its admission gate stays open.
                if et != "loop_breaker_triggered":
                    run.accepts_steers = False
                await emit({"event": "guard", "kind": et})
            elif et == "agent_terminal":
                run.error = "model request failed"
                run.accepts_steers = False
                await emit({"event": "error", "message": run.error})
    except Exception as e:
        run.error = f"{type(e).__name__}: {e}"[:300]
        run.accepts_steers = False
        logger.warning("delegate_agents: sub-agent %s crashed: %s", run.name, e, exc_info=True)
        await emit({"event": "error", "message": run.error})
    finally:
        # Drained but unobserved entries remain uncertain in the journal; do
        # not call them applied/dropped or carry proof into a new attempt.
        run._steering_inflight_receipts.clear()
        reset_run(origin_token)
        run.accepts_steers = False
        run.finished = time.time()
        if run.stop_reason == "unknown":
            run.stop_reason = "error" if run.error else "complete"
        if _agent_runs is not None:
            try:
                _agent_runs.clear_busy(child_sid)
            except Exception:
                pass
        if save_transcript:
            _save_transcript(run, sm)
    await emit({"event": "done", **run.report(), "final_text": _short(run.text, 300)})


#: How much of a resumed session is replayed into the next round. The point of
#: resuming is the context the worker already built, not its whole transcript:
#: a 20-round worker's history would not fit and the tail is where the state is.
RESUME_MESSAGES = 12
RESUME_CHARS = 4000


def _session_messages(sm: Any, session_id: str) -> List[Dict[str, Any]]:
    """The tail of a child worker's own chat, as loop messages.

    Empty for every reason a session can be unavailable — pruned, never
    created, a manager that keeps no history — and an empty list is what makes
    the caller fall back to a fresh worker instead of failing. Resume is a
    saving, never a dependency.
    """
    try:
        session = sm.get_session(session_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("delegate_agents: resume lookup for %s failed: %s", session_id, exc)
        return []
    if session is None:
        return []
    raw = list(getattr(session, "messages", None) or ())[-RESUME_MESSAGES:]
    out: List[Dict[str, Any]] = []
    for message in raw:
        role = str(getattr(message, "role", "") or (message.get("role") if isinstance(message, dict) else ""))
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        text = str(content or "").strip()
        if role not in ("user", "assistant") or not text:
            continue
        out.append({"role": role, "content": text[:RESUME_CHARS]})
    return out


def _bind_causal_identity(run: SubagentRun, parent_run_id: Optional[str],
                          delegation_id: str, parent_call_id: Optional[str] = None) -> None:
    """Pin once per worker invocation, including reviewers and resumed chats."""
    if run.delegation_id is None:
        run.parent_run_id = parent_run_id
        run.parent_call_id = parent_call_id
        run.delegation_id = delegation_id


def _ledger_child_result(run: SubagentRun) -> None:
    """H23: the parent run's ledger learns what this worker cost, at the one
    place every ending (done, stopped, stalled, timed out) goes through."""
    try:
        from src import exec_ledger
        if not run.parent_run_id:
            return
        finished = run.finished or time.time()
        exec_ledger.child_result(
            run.parent_run_id, run.parent_session_id or "", child_session_id=run.session_id or "",
            worker_id=run.id, name=str(run.name or ""), role=str(run.role or ""), outcome=str(run.outcome() or ""),
            stop_reason=str(run.stop_reason or ""), input_tokens=run.input_tokens or None,
            output_tokens=run.output_tokens or None, duration_ms=max(0.0, (finished - run.started) * 1000.0),
            tool_calls=run.tool_calls, parent_call_id=run.parent_call_id)
    except Exception:  # noqa: BLE001 - the ledger is a record, never a condition
        logger.debug("exec ledger child_result skipped", exc_info=True)


def _save_transcript(run: SubagentRun, sm: Any) -> None:
    """Persist the worker's transcript into its child chat so it can be
    audited later — also when it was stopped, stalled or timed out: what it
    did is evidence, and HOW it ended is recorded in the metadata."""
    _ledger_child_result(run)
    if not sm or not run.session_id:
        return
    try:
        from core.models import ChatMessage
        child = sm.get_session(run.session_id)
        if child is None:
            return
        child.add_message(ChatMessage("user", run.instruction))
        meta = dict(run.final_metrics or {})
        meta["tool_events"] = run.tool_events[:60]
        if _worker_retry_is_uncertain(run):
            meta["retry_blocked_uncertainty"] = True
        meta["subagent"] = {
            "parent_session": run.parent_session_id, "name": run.name, "role": run.role,
            "worker_id": run.id, "session_id": run.session_id,
            "parent_run_id": run.parent_run_id, "delegation_id": run.delegation_id,
            "parent_call_id": run.parent_call_id,
            "invocation_run_ids": list(run.invocation_run_ids),
            "stop_reason": run.stop_reason, "steered": run.steered,
            "supervisor": list(run.supervisor),
        }
        outcome = run.outcome()
        if outcome:
            meta["subagent"]["outcome"] = outcome
        if run.error:
            meta["subagent"]["error"] = run.error
        if run.stop_reason in ("stopped", "stalled", "timeout"):
            meta["stopped"] = True
            if run.stop_reason == "timeout":
                meta["subagent"]["timeout"] = True
        child.add_message(ChatMessage("assistant", run.text.strip() or "(no final text)", metadata=meta))
        sm.save_sessions()
    except Exception as e:
        logger.debug("delegate_agents: transcript save failed: %s", e)


def _build_report_text(runs: List[SubagentRun], workspace: Optional[str], locks: Optional[FileLockRegistry] = None) -> str:
    workers = [r for r in runs if r.role != "reviewer"]
    lines = [f"Delegated {len(workers)} sub-agent task(s). Evidence-based report (from tool logs, not from the workers' prose):"]
    for r in runs:
        rep = r.report()
        status = "ERROR" if r.error else r.stop_reason.upper()
        lines.append("")
        tag = "REVIEWER" if r.role == "reviewer" else f"[{r.index + 1}]"
        tokens = f", {r.input_tokens}+{r.output_tokens} tokens" if (r.input_tokens or r.output_tokens) else ""
        lines.append(f"## {tag} {r.name} — {status} in {rep['duration_s']}s, {r.rounds} rounds, {r.tool_calls} tool calls ({r.failed_calls} failed){tokens}, child chat {r.session_id}")
        if r.error:
            lines.append(f"   error: {r.error}")
        if r.route_note:
            lines.append(f"   route: {r.route_note}")
        if r.stop_reason == "stalled":
            lines.append("   STALLED: the supervisor stopped this worker because it made no progress; its task is NOT done.")
        elif r.stop_reason == "stopped":
            lines.append("   STOPPED by the user before it finished; its task may be incomplete.")
        elif r.stop_reason == "timeout":
            lines.append("   TIMED OUT before it finished; its task may be incomplete.")
        for a in r.supervisor[:6]:
            lines.append(f"   supervisor {a.get('action')}: {a.get('reason')}")
        if r.steered:
            lines.append(f"   steering messages injected while it ran: {r.steered}")
        if r.files:
            lines.append("   owned files: " + ", ".join(r.files[:20]))
        if r.mutations:
            lines.append("   files changed: " + ", ".join(r.mutations[:20]))
        else:
            lines.append("   files changed: NONE")
        if r.receipts:
            last_verdict = r.receipts[-1].get("verdict")
            attempts = len(r.receipts)
            if attempts > 1:
                lines.append(f"   receipt: {last_verdict} (retried once — first attempt was "
                              f"{r.receipts[0].get('verdict')})")
            elif last_verdict == delegation_receipts.VERDICT_REPORTED:
                lines.append("   receipt: reported (no file changes requested; inspect the tool results and report)")
            if last_verdict in (delegation_receipts.VERDICT_EMPTY, delegation_receipts.VERDICT_ACK_ONLY):
                lines.append("   " + delegation_receipts.failure_message(last_verdict))
        bad = [c for c in r.static_checks if not c.get("ok")]
        if bad:
            lines.append("   syntax errors: " + "; ".join(f"{c['path']}: {c['error']}" for c in bad[:5]))
        elif r.static_checks:
            lines.append(f"   syntax check passed for {len(r.static_checks)} file(s)")
        if r.rejections:
            lines.append(f"   harness rejections: {r.rejections}")
        if r.refusals:
            # Said as an outcome, not an alarm: the worker finished, the limit
            # held, and the only wrong next move is to ask for the same thing
            # again. Naming the tool and the cause is what makes that visible.
            lines.append("   tool calls refused (the limit worked — do not re-ask for these): "
                         + "; ".join(f"{x['tool']} ×{x['count']} — {x['why']}"
                                     for x in r.refusals[:6]))
        if r.text.strip():
            lines.append("   worker report: " + _short(r.text, 900))
    # Two workers writing the same file is the classic parallel-agent failure:
    # the later write may have clobbered the earlier one. Call it out.
    # Deduplicated by run.id: two tasks the model gave the SAME name used to
    # collapse into one "worker" here and the warning never appeared.
    by_id = {r.id: r for r in runs}
    seen: Dict[str, List[str]] = {}
    for r in runs:
        for p in r.mutations:
            key = str(p).replace("\\", "/").lower()
            ids = seen.setdefault(key, [])
            if r.id not in ids:
                ids.append(r.id)
    overlaps = {k: v for k, v in seen.items()
                if len(v) > 1 and not (locks is not None
                                       and any(by_id[i].role == "reviewer" for i in v))}
    if overlaps:
        lines.append("")
        lines.append("WARNING — files changed by MORE THAN ONE worker (review for clobbered edits):")
        for k, ids in list(overlaps.items())[:10]:
            lines.append(f"   {k}: " + ", ".join(by_id[i].name for i in ids))
    if locks is not None and locks.conflicts:
        lines.append("")
        lines.append("File-lock refusals (a worker tried to write a file owned by another; the write was blocked, "
                     "the worker was told to describe the change instead):")
        for c in locks.conflicts[:10]:
            lines.append(f"   {c['worker']} → {c['path']} (owned by {c['owner']})")
    if workspace:
        try:
            from src.agent_harness import git_change_summary
            g = git_change_summary(workspace)
            if g:
                lines.append("")
                lines.append(f"Workspace git status after all workers: {g.get('changed_count', 0)} path(s) changed" + (f" ({g.get('shortstat')})" if g.get('shortstat') else ""))
                for c in (g.get("changed") or [])[:30]:
                    lines.append(f"   {c['status']:<2} {c['path']}")
        except Exception:
            pass
    lines.append("")
    lines.append("Report to the user ONLY what is listed above as evidence. If a worker changed no files, say so plainly.")
    if len(workers) > 1:
        # With several workers the user cannot tell whose work a claim rests
        # on; naming the worker lets them open that child chat to check it.
        lines.append("When you combine their results, say which worker (by name) each part came from.")
    return "\n".join(lines)


def _parent_standing(ctx: dict, workspace: Optional[str], roots: Optional[List[str]]) -> Any:
    """The permissions of whoever is doing the delegating.

    Read from the CONTEXTVAR first, not from `ctx`: a nested delegation is a
    tool call inside a worker's own loop, and the context var is the one
    channel that reaches it without every intermediate layer agreeing to pass
    a dict along. A restriction that survives only when six call sites
    remember to forward it is not a restriction.
    """
    from src.subagent_permissions import coordinator_permissions
    parent = _PERMS_CTX.get()
    if parent is None:
        parent = ctx.get("permissions")
    if parent is not None:
        return parent
    return coordinator_permissions(workspace_roots=roots or (), workspace=str(workspace or ""))


def _attach_permissions(runs: List["SubagentRun"], ctx: dict, workspace: Optional[str],
                        roots: Optional[List[str]]) -> str:
    """Derive each worker's permissions before it starts. Returns the refusal
    to hand back, or "".

    A worker whose task named no definition, started by a parent with nothing
    on it, keeps ``permissions = None`` — the guard and the denylist both read
    None as "no definition", so an ordinary delegation runs the code it has
    always run.
    """
    parent = _parent_standing(ctx, workspace, roots)
    restricted_parent = bool(getattr(parent, "rules", ()) or getattr(parent, "denied_tools", ())
                             or getattr(parent, "allowed_tools", None) is not None)
    if not restricted_parent and not any(run.agent_def for run in runs):
        # Nothing to derive. Returning here keeps the tool vocabulary (and the
        # tool index behind it) out of the path of every ordinary delegation.
        return ""
    from src import agent_defs
    from src.subagent_permissions import DepthExceeded, derive
    vocabulary = agent_defs.known_tools()
    for run in runs:
        definition = agent_defs.from_dict(run.agent_def) if run.agent_def else None
        if definition is None and not restricted_parent:
            continue
        try:
            run.permissions = derive(parent, definition, parent_depth=int(getattr(parent, "depth", 0)),
                                     workspace_roots=roots or (), workspace=str(workspace or ""),
                                     vocabulary=vocabulary)
        except DepthExceeded as exc:
            return f"delegate_agents: {exc}"
        if run.agent_def is not None and run.permissions.caveats:
            run.agent_def = dict(run.agent_def, caveats=list(run.permissions.caveats))
    return ""


#: Helpers every category keeps: finding a tool and keeping a task list.
CATEGORY_ALWAYS_TOOLS = frozenset({"lookup_tools", "todowrite"})


def normalize_tool_categories(value: Any) -> List[str]:
    """The category names a delegation task asked for, validated (#248).

    Accepts a string (comma-separated) or a list. Names are the ones
    ``lookup_tools`` lists (``src.tool_serve.tool_categories``), matched
    without case, plus ``mcp`` (every MCP tool) and ``mcp:<server>`` (that
    server's tools, connected now or later). Raises ``ValueError`` naming the
    valid categories when one is unknown.
    """
    if value is None or value == "" or value == []:
        return []
    parts = value.split(",") if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else [value]
    wanted = [str(p).strip().lower() for p in parts if str(p).strip()]
    if not wanted:
        return []
    from src.tool_serve import tool_categories
    known = {k.lower(): k for k in tool_categories()}
    out: List[str] = []
    bad: List[str] = []
    for name in wanted:
        if name == "mcp" or (name.startswith("mcp:") and len(name) > 4):
            key = name
        else:
            key = known.get(name, "")
        if not key:
            bad.append(name)
        elif key not in out:
            out.append(key)
    if bad:
        valid = sorted(k for k in known.values() if not k.startswith("mcp:")) + ["mcp", "mcp:<server>"]
        raise ValueError("delegate_agents: unknown tool category " + ", ".join(repr(b) for b in bad)
                         + ". Valid: " + ", ".join(valid))
    return out[:6]


def category_allowance(categories: List[str]) -> FrozenSet[str]:
    """Tool names (and MCP patterns) a worker limited to ``categories`` may use."""
    from src.tool_serve import tool_categories
    groups = tool_categories()
    allowed = set(CATEGORY_ALWAYS_TOOLS)
    for cat in categories or ():
        if cat == "mcp":
            allowed.add("mcp__*")
        elif cat.startswith("mcp:"):
            allowed.add(f"mcp__{cat[4:]}__*")
        else:
            allowed.update(groups.get(cat, ()))
    return frozenset(allowed)


def _attach_categories(runs: List["SubagentRun"], ctx: dict, workspace: Optional[str],
                       roots: Optional[List[str]]) -> str:
    """Bind each categorised worker to its tools, as permissions (#248).

    The limit goes into ``run.permissions.allowed_tools`` rather than into a
    loose denylist because the permissions are what every gate reads: the
    worker denylist offered to the model, the execution guard and the
    workspace tool floor (which would otherwise hand a "web" worker its file
    tools back). A worker that already has a definition keeps it: the
    category can only narrow what the definition allowed.
    """
    if not any(run.tool_categories for run in runs):
        return ""
    import dataclasses
    from src import agent_defs
    from src.subagent_permissions import DepthExceeded, derive, tool_name_matches
    parent = None
    for run in runs:
        if not run.tool_categories:
            continue
        allowance = category_allowance(run.tool_categories)
        perms = run.permissions
        if perms is None:
            if parent is None:
                parent = _parent_standing(ctx, workspace, roots)
            try:
                perms = derive(parent, None, parent_depth=int(getattr(parent, "depth", 0)),
                               workspace_roots=roots or (), workspace=str(workspace or ""),
                               vocabulary=agent_defs.known_tools())
            except DepthExceeded as exc:
                return f"delegate_agents: {exc}"
        inherited = tuple(perms.inherited_allowlists)
        if perms.allowed_tools is not None:
            # Concrete names both sides allow; the definition's own list is
            # also kept as an ancestor allowlist so an MCP pattern of the
            # category cannot reach a tool the definition never granted.
            allowed = frozenset(t for t in allowance
                                if "*" in t or any(tool_name_matches(p, t) for p in perms.allowed_tools))
            inherited = (perms.allowed_tools,) + inherited
        else:
            allowed = allowance
        caveat = "tools limited to category " + ", ".join(run.tool_categories)
        run.permissions = dataclasses.replace(perms, allowed_tools=allowed, inherited_allowlists=inherited,
                                              caveats=tuple(perms.caveats) + (caveat,))
    return ""


def _attach_resolution(runs: List["SubagentRun"], workspace: Optional[str],
                       owner: Optional[str], session_id: Optional[str]) -> None:
    """Pin each definition-driven worker's effective configuration before it runs.

    Two things come out of this and nothing else does:

    * the SNAPSHOT is fixed on the run (§20). A job queued now must not change
      behaviour because somebody improves an agent this afternoon, and the only
      way to promise that is to write down the definition's revision, the model
      route, the completion mode, the profiles and the effective envelope before
      the first prompt is built;
    * the completion mode and the resolved limits replace the loose defaults
      (§19). The mode reaches the worker's preamble as DEPTH — how far to push —
      and the two ceilings are folded in with `min`, so a resolution can only
      ever shorten a worker's run, never lengthen it.

    What it explicitly does NOT do is touch `run.permissions`:
    `src/subagent_permissions.py` derives those from the parent's own standing
    plus the definition, and a second computation of the same thing is how two
    answers to "may this worker write?" get into one process.

    Never raises and never blocks a delegation: a worker whose configuration
    could not be resolved runs exactly as it does today, with a line in the log.
    """
    rows = [r for r in runs if r.agent_def and r.agent]
    if not rows:
        return
    try:
        from src import agent_defs
        from src.agent_profiles import resolver
    except Exception as exc:  # noqa: BLE001 - the resolver is not load-bearing here
        logger.debug("delegate_agents: agent profiles unavailable: %s", exc)
        return
    project_id = ""
    if session_id:
        try:
            from services.projects import project_context_for_session
            project_id = project_context_for_session(session_id, owner).project_id
        except Exception as exc:  # noqa: BLE001
            logger.debug("delegate_agents: project lookup for the resolution failed: %s", exc)
    try:
        catalogue = agent_defs.load_all(workspace)
    except Exception as exc:  # noqa: BLE001
        logger.debug("delegate_agents: definitions unreadable for the resolution: %s", exc)
        return
    for run in rows:
        try:
            task = dict(run.task_spec)
            task.setdefault("description", run.instruction)
            task.setdefault("mode", run.role or "worker")
            task.update({k: v for k, v in (("model", run.model_override),
                                           ("endpoint_id", run.endpoint_id),
                                           ("max_rounds", run.max_rounds_override),
                                           ("timeout_s", run.timeout_s_override)) if v is not None})
            resolution = resolver.resolve(
                agent=run.agent, task=task, defs=catalogue, workspace=workspace,
                scope={"owner": str(owner or ""), "project_id": project_id,
                       "session_id": str(session_id or "")},
                instruction=run.instruction)
            run.resolution = resolver.snapshot(resolution)
            run.completion_mode = resolution.completion.mode
            from src.agent_profiles.completion import policy_for
            run.completion_note = policy_for(resolution.completion.mode).description
            if resolution.max_rounds:
                run.max_rounds_override = min(run.max_rounds_override or resolution.max_rounds,
                                              resolution.max_rounds)
            if resolution.timeout_s:
                run.timeout_s_override = min(run.timeout_s_override or resolution.timeout_s,
                                             resolution.timeout_s)
        except Exception as exc:  # noqa: BLE001 - a preview is never worth a failed job
            logger.debug("delegate_agents: %s could not be resolved: %s", run.agent, exc)


def _route_for(run: "SubagentRun", default_url: str, owner: Optional[str], default_headers=None):
    """The endpoint one worker runs on: its definition's `endpoint_id` when
    that id resolves, the coordinator's otherwise.

    A fallback is never silent. An `endpoint_id` that does not resolve today
    (an endpoint that was deleted, disabled, or belongs to another owner) is a
    routing fact, not a permission, so the run proceeds — but it says on its
    own card that it did not run where the definition said it would.
    """
    if not run.endpoint_id:
        return default_url, default_headers
    try:
        from src.endpoint_resolver import resolve_endpoint_by_id
        kwargs = {'owner': owner}
        if run.team_bound:
            kwargs['require_exact_model'] = True
        resolved = resolve_endpoint_by_id(run.endpoint_id, run.model_override or None, **kwargs)
    except EndpointConfigurationChanged:
        raise
    except Exception as exc:  # noqa: BLE001 - a route lookup never fails a run
        logger.debug("delegate_agents: endpoint %s unavailable: %s", run.endpoint_id, exc)
        resolved = None
    if resolved and resolved[0]:
        # Authentication belongs to the destination, never the coordinator.
        if not run.model_override:
            selected_model = str(resolved[1] or "")
            refusal = model_refusal(selected_model)
            if refusal:
                raise ValueError(refusal)
            run.model_override = selected_model
        return str(resolved[0]), resolved[2]
    if run.team_bound:
        raise ValueError('The selected team model is unavailable; no fallback was used.')
    note = (f"endpoint `{run.endpoint_id}` from the agent definition did not resolve; this worker ran "
            f"on the coordinator's endpoint instead")
    logger.info("delegate_agents: %s", note)
    run.route_note = note
    if run.agent_def is not None:
        run.agent_def = dict(run.agent_def, caveats=list(run.agent_def.get("caveats") or []) + [note])
    return default_url, default_headers


def _endpoint_for(run: "SubagentRun", default_url: str, owner: Optional[str]) -> str:
    """Compatibility helper for callers interested only in the destination."""
    return _route_for(run, default_url, owner)[0]


class DelegateAgentsTool:
    async def execute(self, content: str, ctx: dict) -> dict:
        from src.tool_execution import get_active_workspace, get_active_workspace_roots
        try:
            args = parse_delegation_args(content, workspace=get_active_workspace() or None)
        except ValueError as e:
            return {"error": str(e), "exit_code": 1}
        parent_sid = ctx.get("session_id")
        owner = ctx.get("owner")
        team = (ctx.get('harness_options') or {}).get('chat_team')
        if team:
            from src.chat_team import bind_tasks
            try:
                args = bind_tasks(args, team, owner)
            except ValueError as exc:
                return {'error': str(exc), 'exit_code': 1}
        progress_cb = ctx.get("progress_cb")
        from src.ai_interaction import get_session_manager
        sm = get_session_manager()
        parent = sm.get_session(parent_sid) if (sm and parent_sid) else None
        if parent is None:
            return {"error": "delegate_agents: parent chat session not found", "exit_code": 1}
        endpoint_url = str(getattr(parent, "endpoint_url", "") or "")
        model = str(getattr(parent, "model", "") or "")
        headers = getattr(parent, "headers", None) or None
        if not endpoint_url or not model:
            return {"error": "delegate_agents: parent session has no model route", "exit_code": 1}
        # Period budget (src/period_budget.py): how many sub-agents the day's or
        # week's allowance lets start now. Pacing can shave the count; a spent
        # window refuses with `budget_paused` and `pause_until`. A dispatch job
        # already passed this gate at start, and an interactive chat turn is
        # never held back for the owner's own presence.
        if not ctx.get("period_budget_checked"):
            _wanted = len(args["tasks"])
            try:
                from src import period_budget as _pb
                _allowed, _paused = _pb.allowed_workers(
                    "delegate_agents", endpoint_url, _wanted, unattended=bool(ctx.get("unattended")))
            except Exception:  # noqa: BLE001 - a broken ledger never blocks work
                _allowed, _paused = _wanted, None
            if _allowed <= 0:
                return {"error": "delegate_agents: budget_paused - " + str((_paused or {}).get("reason") or "period budget"),
                        "exit_code": 1, "budget_paused": _paused}
            if _allowed < _wanted:
                args["tasks"] = args["tasks"][:_allowed]
                args["dropped_tasks"] = int(args.get("dropped_tasks") or 0) + (_wanted - _allowed)
                args["budget_capped"] = _paused
        # Workers default to the coordinator's model unless the admin picked a
        # worker model (Settings → Agent & automation). Measured on the
        # two-card box: Ollama runs two DIFFERENT models' runners at the same
        # time (one request each in flight), but two requests to the SAME
        # model queue on its single slot — so a worker model of its own,
        # pinned to the other card in Local models → Options (main_gpu), is
        # what makes the coordinator and the workers overlap at all.
        # A caller that resolved the route itself (a dispatched job: it
        # reports `job.model` to the coordinator) passes it in ctx and it is
        # honoured as-is — the sub-agent setting is for CHATS, whose parent
        # model is the coordinator's, and it named the coordinator's endpoint.
        explicit_model = str(ctx.get("model") or "").strip()
        if explicit_model:
            model = explicit_model
        elif not (team and team.get('enabled')):
            worker_model = str(_setting("agent_subagent_worker_model", "") or "").strip()
            if worker_model and worker_model.lower() != "auto":
                model = worker_model
        workspace = get_active_workspace()
        roots = list(get_active_workspace_roots() or ()) or None
        gen_overrides = ctx.get("gen_overrides") if isinstance(ctx.get("gen_overrides"), dict) else None

        runs = [SubagentRun(i, t) for i, t in enumerate(args["tasks"])]
        # The permissions of each worker, derived (never inherited) from the
        # parent's own standing plus the worker's definition. A task with no
        # definition and an unrestricted parent derives to None and takes the
        # path it always took.
        depth_error = _attach_permissions(runs, ctx, workspace, roots)
        if depth_error:
            return {"error": depth_error, "exit_code": 1}
        # A coordinator-given tool category narrows the worker further (#248).
        category_error = _attach_categories(runs, ctx, workspace, roots)
        if category_error:
            return {"error": category_error, "exit_code": 1}
        # Handoff lanes (src/handoff_lanes.py): an explicit, inspectable
        # topology of which agent may delegate to which, with which tools.
        # `off` (the default) makes this call return "" without reading
        # anything else — byte-for-byte the same behaviour as before this
        # existed. Must run AFTER permissions are derived (a lane can only
        # narrow a worker's tools, never grant beyond its definition) and
        # BEFORE any worker starts (a lane refusal must cost nothing).
        from src import handoff_lanes as _handoff_lanes
        _lane_parent = _parent_standing(ctx, workspace, roots)
        _lane_from = str(getattr(_lane_parent, "slug", "") or "main")
        _lane_depth = int(getattr(_lane_parent, "depth", 0) or 0)
        lane_error = _handoff_lanes.apply(runs, _lane_from, _lane_depth)
        if lane_error:
            return {"error": lane_error, "exit_code": 1}
        # The effective configuration, pinned next to the permissions and
        # deliberately after them: the resolver contributes the completion mode,
        # the limits and the record; it never contributes authority.
        _attach_resolution(runs, workspace, owner, parent_sid)
        # One id per delegate_agents CALL: the board keys its state by it, so
        # a second /agents in the same chat does not pile onto the first.
        delegation_id = uuid.uuid4().hex[:8]
        from src.run_causality import CallOrigin, capture_effect_recorder
        causal = ctx.get("_causal_call")
        if not isinstance(causal, CallOrigin) or causal.session_id != str(parent_sid or ""):
            causal = None
        parent_run_id = causal.run_id if causal else None
        parent_call_id = causal.call_id if causal else None
        steering_recorder = capture_effect_recorder(parent_sid) if causal else None
        if steering_recorder is not None and (not parent_run_id or getattr(steering_recorder, "run_id", None) != parent_run_id):
            steering_recorder = None
        for run in runs:
            _bind_causal_identity(run, parent_run_id, delegation_id, parent_call_id)
            run._steering_recorder = steering_recorder
            run._steering_parent_session_id = parent_sid
        locks = FileLockRegistry(workspace)
        harness_options = ctx.get("harness_options") if isinstance(ctx.get("harness_options"), dict) else None

        # A31: open (idempotent) the run's budget account BEFORE any worker
        # is reserved for. The ceiling is read from the setting at this
        # point — rule 8 of the lot contract — not re-read per worker, so a
        # setting change mid-delegation cannot widen an already-open run.
        budget_run_id = _budget_run_id_for(parent_sid)
        if budget_run_id:
            try:
                from src import budget_account as _budget
                _ceiling = int(_setting("agent_budget_tokens_per_run", 0) or 0)
                _budget.open(budget_run_id, ceiling_tokens=_ceiling)
            except Exception as e:
                logger.debug("delegate_agents: budget_account.open failed: %s", e)

        async def emit_for(run: SubagentRun):
            async def _emit(payload: Dict[str, Any]):
                if progress_cb is None:
                    return
                try:
                    await progress_cb({"subagent": {
                        "id": run.id, "index": run.index, "name": run.name, "role": run.role,
                        "ts": time.time(), "session_id": run.session_id, "delegation": delegation_id,
                        **payload,
                    }})
                except Exception:
                    pass
            return _emit

        # One GPU: at most N workers generate at the same time; the rest wait
        # ("queued") and only get `started` — and their timeout — when they run.
        try:
            max_parallel = int(_setting("agent_subagent_max_parallel", 2) or 0)
        except (TypeError, ValueError):
            max_parallel = 2
        slots = shared_slots(endpoint_url, max(1, max_parallel)) if max_parallel > 0 else None
        team_slots = asyncio.Semaphore(team['max_parallel']) if team and team.get('enabled') else None

        async def watchdog(run: SubagentRun, emit) -> None:
            """Heartbeat + deterministic supervisor. Emits a `tick` every
            agent_subagent_tick_seconds while the worker runs; a worker idle
            for agent_subagent_stall_seconds (or looping on one tool call) is
            nudged once with a steering message, and stopped if it is still
            stalled one stall period later. No LLM calls."""
            try:
                tick_s = float(_setting("agent_subagent_tick_seconds", 5) or 5)
                stall_s = float(_setting("agent_subagent_stall_seconds", 120) or 120)
            except (TypeError, ValueError):
                tick_s, stall_s = 5.0, 120.0
            tick_s = max(0.05, tick_s)
            supervise = _as_bool(_setting("agent_subagent_supervisor", False), False)
            nudged_at: Optional[float] = None
            while True:
                await asyncio.sleep(tick_s)
                if run.finished is not None:
                    return
                now = time.time()
                idle = max(0.0, now - run.last_event_at)
                if run.loop_detected:
                    reason = "loop"
                elif idle > stall_s:
                    reason = "idle"
                else:
                    reason = None
                run.stalled = reason is not None
                run.stall_reason = reason
                await emit({
                    "event": "tick", "elapsed_s": round(now - run.started, 2), "idle_s": round(idle, 2),
                    "round": run.rounds, "last_tool": run.last_tool, "tool_calls": run.tool_calls,
                    "input_tokens": run.input_tokens, "output_tokens": run.output_tokens,
                    "stalled": run.stalled, "stall_reason": reason,
                })
                if not (supervise and run.stalled and run.session_id):
                    continue
                if nudged_at is None:
                    detail = (f"loop: the same tool call issued {run.repeat_count} times in a row"
                              if reason == "loop" else f"idle: no activity for {int(idle)}s")
                    # (workers cannot ask_user — they run detached — so the
                    # way out is: finish, report the blocker, or change tack)
                    text = (f"You appear stuck: {detail}. Finish with what you have and report what "
                            "blocks you, or take a different approach.")
                    steer_worker(run.session_id, text, source="supervisor")
                    run.supervisor.append({"action": "nudge", "reason": detail, "ts": now})
                    nudged_at = now
                    await emit({"event": "supervisor", "action": "nudge", "reason": detail})
                elif now - nudged_at > stall_s:
                    detail = f"still stalled ({reason}) {int(now - nudged_at)}s after the nudge"
                    run.supervisor.append({"action": "stop", "reason": detail, "ts": now})
                    await emit({"event": "supervisor", "action": "stop", "reason": detail})
                    stop_worker(run.session_id, reason="stalled")
                    return

        async def one(run: SubagentRun, max_rounds: Optional[int] = None):
            emit = await emit_for(run)
            dog: Optional[asyncio.Task] = None
            # A worker routed to a hosted API (a tier or definition naming a
            # remote endpoint) does not take this box's GPU slot: it waits on
            # that API's own lane (`agent_subagent_max_parallel_api`), so a
            # wide review fan-out on a cheap hosted model runs at API width
            # while local workers still queue on the GPU.
            _route_error: Optional[str] = None
            try:
                _w_route = _route_for(run, endpoint_url, owner, headers)
            except ValueError as exc:
                _w_route, _route_error = (endpoint_url, headers), str(exc)
            _w_url = _w_route[0]
            run_slots = slots
            if _w_url and _w_url != endpoint_url:
                try:
                    from src.model_context import is_local_endpoint as _is_local_ep
                    if not _is_local_ep(_w_url):
                        _api_par = int(_setting("agent_subagent_max_parallel_api", 16) or 0)
                        run_slots = shared_slots(_w_url, _api_par) if _api_par > 0 else None
                except Exception:
                    run_slots = slots
            elif endpoint_url and slots is not None:
                try:
                    from src.model_context import is_local_endpoint as _is_local_ep
                    if not _is_local_ep(endpoint_url):
                        _api_par = int(_setting("agent_subagent_max_parallel_api", 16) or 0)
                        run_slots = shared_slots(endpoint_url, _api_par) if _api_par > 0 else None
                except Exception:
                    run_slots = slots
            queued = (run_slots is not None and run_slots.locked()) or (team_slots is not None and team_slots.locked())
            if queued:
                await emit({"event": "queued"})
            # A definition's own ceilings, when it has them. Both are already
            # clamped to the delegation parser's own bounds at load time, so a
            # definition can narrow a worker but never buy it more than a task
            # could have asked for directly.
            rounds = run.max_rounds_override or max_rounds or args["max_rounds"]
            requested_limit = (run.timeout_s_override if run.timeout_s_override is not None
                               else args["timeout_s"])
            limit = float(requested_limit) or None
            # A definition or a tier may name the endpoint its worker runs on
            # (routed once, above). A local worker keeps the COORDINATOR's GPU
            # slot: it bounds how many workers generate at once on this box.
            worker_url, worker_headers = _w_route
            if _route_error is not None:
                run.error = _route_error
                run.finished = time.time()
                await emit({'event': 'error', 'message': run.error})
                await emit({'event': 'done', **run.report()})
                return
            # A31: reserve BEFORE the worker is launched, not after — a
            # reservation that does not fit under the run's ceiling is
            # refused here, so the GPU/model slot below is never taken for a
            # worker that was going to be rejected anyway. `run.id` (not
            # `run.session_id`, which does not exist until `_run_subagent`
            # assigns it) is the child key: stable for the life of this run,
            # including a queued worker that has not started yet.
            if budget_run_id:
                from src.budget_account import BudgetExceeded as _BudgetExceeded
                try:
                    from src import budget_account as _budget
                    _reservation = _budget.reserve(
                        budget_run_id, run.id,
                        tokens=int(rounds) * DEFAULT_RESERVE_TOKENS_PER_ROUND,
                    )
                except Exception as e:
                    logger.debug("delegate_agents: budget_account.reserve failed: %s", e)
                    _reservation = None
                if isinstance(_reservation, _BudgetExceeded):
                    run.error = _reservation.reason
                    run.stop_reason = "budget_exceeded"
                    run.finished = time.time()
                    await emit({"event": "error", "message": run.error, "budget": _reservation.as_dict()})
                    await emit({"event": "done", **run.report()})
                    return
            try:
                if team_slots is not None:
                    await team_slots.acquire()
                try:
                    if run_slots is not None:
                        await run_slots.acquire()
                except BaseException:
                    if team_slots is not None:
                        team_slots.release()
                    raise
                try:
                    dog = asyncio.create_task(watchdog(run, emit))
                    # Only a requested deadline cancels the worker. Silence during
                    # a model/tool call is not evidence that work should be stopped.
                    await asyncio.wait_for(
                        _run_subagent(
                            run,
                            endpoint_url=worker_url, model=run.model_override or model, headers=worker_headers, owner=owner,
                            workspace=workspace, workspace_roots=roots, max_rounds=rounds,
                            shared_context=args["shared_context"], parent_session_id=parent_sid,
                            emit=emit, gen_overrides=gen_overrides, locks=locks, harness_options=harness_options,
                            timeout_s=limit, save_transcript=False,
                        ),
                        timeout=limit,
                    )
                    # H3 (measure 5): the delegated task produced nothing but
                    # prose, or a ritual ack (`<<faustus_ctx_ack>>`, "Reference
                    # context received.", "Done." with no mutations) — the
                    # exact failure of Silhouettes chats `0f5553df`/
                    # `9eeffac5`/`5391068e`, which the parent turn back then
                    # never even noticed. Classify from THIS run's own
                    # evidence, never the worker's prose (rule 1 of the H3
                    # contract), and — only for a task that plainly asked for
                    # a file to be written — retry exactly once, short and
                    # imperative, in the SAME child session (so the retry
                    # reuses whatever the worker already read) and with no
                    # large material re-sent.
                    receipt = delegation_receipts.receipt_for(run)
                    run.receipts = [receipt.to_dict()]
                    # A worker whose every tool call was refused (policy,
                    # permissions) was not lazy: a retry would hit the same
                    # wall and double the counters the refusal report reads.
                    _all_refused = (int(getattr(run, "tool_calls", 0) or 0) > 0
                                    and int(getattr(run, "failed_calls", 0) or 0)
                                    >= int(getattr(run, "tool_calls", 0) or 0))
                    if (run.role != "reviewer"
                            and not run.read_only
                            and not _worker_retry_is_uncertain(run)
                            and not _all_refused
                            and receipt.verdict in (delegation_receipts.VERDICT_EMPTY,
                                                     delegation_receipts.VERDICT_ACK_ONLY)
                            and delegation_receipts.looks_like_write_task(run.instruction, run.files)):
                        await emit({"event": "retry", "reason": receipt.verdict})
                        original_instruction = run.instruction
                        original_started = run.started
                        run.instruction = delegation_receipts.short_imperative_prompt(run.instruction, run.files)
                        run.resume_kind, run.resume_id, run.resumed = "session", run.session_id, False
                        run.text = ""
                        if dog is not None and not dog.done():
                            dog.cancel()
                        dog = asyncio.create_task(watchdog(run, emit))
                        try:
                            await asyncio.wait_for(
                                _run_subagent(
                                    run,
                                    endpoint_url=worker_url, model=run.model_override or model,
                                    headers=worker_headers, owner=owner,
                                    workspace=workspace, workspace_roots=roots,
                                    max_rounds=min(6, int(rounds)),
                                    # No material on the retry: the whole point
                                    # is a short, imperative prompt.
                                    shared_context="", parent_session_id=parent_sid,
                                    emit=emit, gen_overrides=gen_overrides, locks=locks,
                                    harness_options=harness_options,
                                    timeout_s=limit, save_transcript=False,
                                ),
                                timeout=limit,
                            )
                        finally:
                            run.instruction = original_instruction
                            run.started = original_started
                        run.receipts.append(delegation_receipts.receipt_for(run).to_dict())
                finally:
                    if run_slots is not None:
                        run_slots.release()
                    if team_slots is not None:
                        team_slots.release()
            except SharedReservationsUnavailable:
                run.stop_reason = "shared_reservations_unavailable"
                run.error = (
                    "Shared reservations are unavailable because the coordination Hub did not confirm the claim. "
                    "The worker could not start. / El Hub de coordinación no ha confirmado las reservas compartidas. "
                    "El trabajador no ha podido arrancar."
                )
                run.finished = time.time()
                await emit({"event": "error", "message": run.error})
                await emit({"event": "done", **run.report()})
            except asyncio.TimeoutError:
                run.error = run.error or f"worker timed out after {limit}s (its running command was killed)"
                run.stop_reason = "timeout"
                run.finished = run.finished or time.time()
                await emit({"event": "error", "message": run.error})
                await emit({"event": "done", **run.report(), "final_text": _short(run.text, 300)})
            except asyncio.CancelledError:
                # Two very different cancellations land here:
                #  * stop_worker() cancelled THIS worker — the coordinator keeps
                #    going with the rest, so report it as stopped and carry on;
                #  * the COORDINATOR was cancelled (the user pressed Stop) and
                #    the cancellation propagated into the worker we are running.
                #    Swallowing that one made the sequential loop resume and
                #    launch the next worker — and the reviewer — after Stop.
                # `run.stop_requested` (set by stop_worker) tells them apart.
                run.stopped_by_user = True
                run.error = None
                run.stop_reason = run.stop_reason_requested or "stopped"
                run.finished = run.finished or time.time()
                if not run.stop_requested:
                    raise
                await emit({"event": "done", **run.report(), "final_text": _short(run.text, 300) or "(stopped by the user)"})
            finally:
                run.finished = run.finished or time.time()
                if dog is not None and not dog.done():
                    dog.cancel()
                # A31: reconcile against REAL usage, closing the reservation
                # taken above. `run.input_tokens`/`run.output_tokens` are
                # accumulated from `round_info`/`metrics` events in
                # `_run_subagent` and are already final by the time this
                # `finally` runs (it runs after every branch that could still
                # touch them). Cost is passed as None — Faustus has no
                # verified per-model price table wired to workers yet — which
                # books it as `unpriced_usage`, never a false-zero cost; see
                # T7_wiring.md for the pricing follow-up.
                if budget_run_id:
                    try:
                        from src import budget_account as _budget
                        _budget.reconcile(
                            budget_run_id, run.id,
                            used_tokens=int(run.input_tokens or 0) + int(run.output_tokens or 0),
                            used_cost=None,
                        )
                    except Exception as e:
                        logger.debug("delegate_agents: budget_account.reconcile failed: %s", e)
                # Its files are free again: a dependent task later in a
                # sequential run (or a fixer after verification) may edit
                # what this worker wrote — until now the locks outlived the
                # worker and the second task in "parallel: false" was refused.
                if locks is not None:
                    locks.release(run.id)
                    _mirror_leases(run, list(run.files or []), acquire=False)
                # The transcript is saved HERE, after the stop reason is final
                # (stopped / stalled / timeout), not in _run_subagent's finally.
                _save_transcript(run, sm)
                _drop_pending_steering(run)
                if run.session_id:
                    _ACTIVE_WORKERS.pop(run.session_id, None)
                    _WORKER_RUNS.pop(run.session_id, None)

        def _launch(run: SubagentRun, max_rounds: Optional[int] = None) -> asyncio.Task:
            task = asyncio.create_task(one(run, max_rounds))
            # The child session id is assigned inside _run_subagent; register
            # the task under it as soon as it exists so the UI can stop it.
            # No fixed cap: a queued worker may wait far longer than 10 s.
            async def _register():
                while not task.done():
                    if run.session_id:
                        _ACTIVE_WORKERS[run.session_id] = task
                        _WORKER_RUNS[run.session_id] = run
                        return
                    await asyncio.sleep(0.05)
            asyncio.create_task(_register())
            return task

        t0 = time.time()
        if args["parallel"] and len(runs) > 1:
            await asyncio.gather(*(_launch(r) for r in runs), return_exceptions=True)
        else:
            for r in runs:
                try:
                    await _launch(r)
                except asyncio.CancelledError:
                    # The coordinator was cancelled (Stop). CancelledError is a
                    # BaseException, so `except Exception` below already lets it
                    # through — this is here so a future refactor cannot quietly
                    # turn Stop back into "start the next worker".
                    raise
                except Exception:
                    pass
        # Optional reviewer: one more worker over the whole result, after the
        # others, with lock bypass (nobody else writes any more).
        if args.get("reviewer") and any(r.mutations for r in runs):
            changed: Dict[str, List[str]] = {}
            for r in runs:
                for p in r.mutations:
                    changed.setdefault(p, []).append(r.name)
            summary_lines = [f"- {p} (by {', '.join(names)})" for p, names in list(changed.items())[:40]]
            reports = [f"[{r.name}] {_short(r.text, 600)}" for r in runs if r.text.strip()]
            instruction = (
                "Files changed by the workers:\n" + "\n".join(summary_lines)
                + ("\n\nWorker reports:\n" + "\n".join(reports) if reports else "")
                + ("\n\nWrites refused by the file locks (the change may still be needed): "
                   + "; ".join(f"{c['worker']} → {c['path']}" for c in locks.conflicts[:10]) if locks.conflicts else "")
            )
            reviewer_task: Dict[str, Any] = {"name": REVIEWER_NAME, "instruction": instruction,
                                             "model": args.get("reviewer_model") or "", "files": []}
            reviewer_slug = str(args.get("reviewer_agent") or "")
            if reviewer_slug:
                # Vetted in parse_delegation_args: only a `mode: reviewer`
                # definition reaches here, so the swap cannot quietly put a
                # worker that writes into the slot that bypasses the locks.
                reviewer_task["agent"] = reviewer_slug
                from src import agent_defs as _defs
                _defs.resolve_task(reviewer_task, workspace=workspace)
            reviewer = SubagentRun(len(runs), reviewer_task, role="reviewer")
            _bind_causal_identity(reviewer, parent_run_id, delegation_id, parent_call_id)
            reviewer._steering_recorder = steering_recorder
            reviewer._steering_parent_session_id = parent_sid
            # The reviewer runs after everyone else, so nobody is still writing:
            # this is the ONE place that fact is true, and the one place the
            # bypass is granted.
            reviewer.bypass_locks = True
            refused = _attach_permissions([reviewer], ctx, workspace, roots)
            if refused:
                # Cannot happen while the reviewer sits at the same depth as
                # the workers that already derived. Said out loud rather than
                # dropped, because an unrestricted reviewer is the one thing
                # this slot must never quietly become.
                logger.warning("delegate_agents: reviewer permissions could not be derived: %s", refused)
            _attach_resolution([reviewer], workspace, owner, parent_sid)
            try:
                await _launch(reviewer, max_rounds=max(6, min(args["max_rounds"], 16)))
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            runs.append(reviewer)
        report = _build_report_text(runs, workspace, locks)
        dropped = int(args.get("dropped_tasks") or 0)
        for _rf in args.get("refused_tasks") or []:
            report += f"\n\nREFUSED before start — {_rf['name']}: {_rf['reason']}"
        if dropped:
            report += (
                f"\n\nNOTE: {dropped} task(s) were NOT run — delegate_agents runs at most {max_tasks()} "
                f"tasks per call and the extra ones were dropped. Call delegate_agents again with the remaining "
                "tasks (or do them yourself); do not report them as done."
            )
        return {
            "output": report,
            "exit_code": 0 if not any(r.error for r in runs) else 1,
            "subagents": [r.report() for r in runs],
            "duration_s": round(time.time() - t0, 1),
            "lock_conflicts": list(locks.conflicts),
            "dropped_tasks": dropped,
            "refused_tasks": list(args.get("refused_tasks") or []),
            # H3: every delegation receipt (one per worker, two for a worker
            # that got the empty/ack_only retry), so the coordinator's own
            # ledger can see `verdict` without re-deriving it from prose.
            "receipts": [dict(rec, worker=rec.get("worker") or r.name)
                         for r in runs for rec in r.receipts],
        }
