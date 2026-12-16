"""src/code_graph/floorplan_jobs.py -- describe the whole repository in the background.

One floorplan run sends at most `max_labels` files to the model, so on a large
repository most files keep a deterministic line until somebody generates again.
This runs those passes on its own thread until nothing is pending. It adds no
second way of labelling: each pass is `floorplan.generate`, whose cache by file
hash is what makes the job resumable after a stop or a restart.

A pass that labels nothing while files are pending means the model is busy or
not loaded (`labels="auto"`) or is answering badly. The job waits longer each
time and gives up after a while, keeping what it has.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

from . import floorplan

logger = logging.getLogger(__name__)

PASS_LABELS = 120
_IDLE_WAITS_S = (5, 15, 30, 60, 120, 300, 300, 300, 600, 600)

_lock = threading.Lock()
_jobs: Dict[str, "_Job"] = {}


def _state_path(root: str, project_id: str) -> str:
    return floorplan._cache_path(root, project_id)[:-len(".json")] + ".job.json"


class _Job:
    def __init__(self, root: str, project_id: str, labels: str, labeler: Optional[Callable[[str], str]],
                 pass_labels: int, waits: tuple):
        self.root, self.project_id, self.labels, self.labeler = root, project_id, labels, labeler
        self.pass_labels, self.waits = pass_labels, waits
        self.stop = threading.Event()
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.state: Dict[str, Any] = {"state": "running", "labels": labels, "passes": 0, "labelled": 0, "pending": None,
                                      "files": None, "note": "", "started_at": now, "updated_at": now, "pid": os.getpid()}
        self.thread = threading.Thread(target=self._run, name="floorplan-complete", daemon=True)

    def save(self, **changes: Any) -> None:
        self.state.update(changes, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        path = _state_path(self.root, self.project_id)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as handle:
                json.dump(self.state, handle, ensure_ascii=False)
            os.replace(path + ".tmp", path)
        except OSError as exc:
            logger.warning("floorplan job: state not saved: %s", exc)

    def _run(self) -> None:
        idle = 0
        try:
            while not self.stop.is_set():
                result = floorplan.generate(self.root, project_id=self.project_id, labels=self.labels,
                                            max_labels=self.pass_labels, labeler=self.labeler, resolve=False)
                plan = result.get("plan") or {}
                stats = plan.get("stats") or {}
                done, pending = int(stats.get("labelled_now") or 0), int(stats.get("pending_labels") or 0)
                self.save(passes=self.state["passes"] + 1, labelled=self.state["labelled"] + done, pending=pending,
                          files=stats.get("files"), note=str(plan.get("label_note") or ""))
                if not pending:
                    return self.save(state="done", note="")
                idle = 0 if done else idle + 1
                if idle > len(self.waits):
                    return self.save(state="waiting", note=self.state["note"]
                                     or "the model answered without describing any file; start it again later")
                if idle and self.stop.wait(self.waits[idle - 1]):
                    break
            self.save(state="stopped")
        except Exception as exc:  # noqa: BLE001 - the reason belongs in the job, not in a lost thread
            logger.warning("floorplan job failed: %s", exc)
            self.save(state="failed", note=str(exc)[:300])


def _key(root: str, project_id: str) -> str:
    return floorplan.cache_key(root, project_id)


def start(root: str = "", *, project_id: str = "", labels: str = "model", pass_labels: int = PASS_LABELS,
          labeler: Optional[Callable[[str], str]] = None, resolve: bool = True, waits: tuple = _IDLE_WAITS_S) -> Dict[str, Any]:
    """Describe every pending file in the background. Asking again while it runs returns the same job."""
    resolved = floorplan._resolve_root(root) if resolve else os.path.abspath(root)
    mode = labels if labels in ("auto", "model") else "model"
    with _lock:
        job = _jobs.get(_key(resolved, project_id))
        if job is None or not job.thread.is_alive():
            job = _Job(resolved, project_id, mode, labeler, max(1, min(2000, int(pass_labels or PASS_LABELS))), waits)
            _jobs[_key(resolved, project_id)] = job
            job.save()
            job.thread.start()
    return _answer(resolved, dict(job.state))


def status(root: str = "", *, project_id: str = "", resolve: bool = True) -> Dict[str, Any]:
    """Where the background run stands; `interrupted` when the program closed while it ran."""
    resolved = floorplan._resolve_root(root) if resolve else os.path.abspath(root)
    job = _jobs.get(_key(resolved, project_id))
    if job is not None:
        return _answer(resolved, dict(job.state))
    try:
        with open(_state_path(resolved, project_id), "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return _answer(resolved, {"state": "idle", "pending": None, "passes": 0, "labelled": 0})
    if state.get("state") == "running" and state.get("pid") != os.getpid():
        state.update(state="interrupted", note="the program closed while it ran; start it again to go on from there")
    return _answer(resolved, state)


def stop(root: str = "", *, project_id: str = "", resolve: bool = True) -> Dict[str, Any]:
    """Stop after the pass in progress. What is already described stays."""
    resolved = floorplan._resolve_root(root) if resolve else os.path.abspath(root)
    job = _jobs.get(_key(resolved, project_id))
    if job is not None and job.thread.is_alive():
        job.stop.set()
        return _answer(resolved, {**job.state, "state": "stopping"})
    return status(resolved, project_id=project_id, resolve=False)


def _answer(root: str, state: Dict[str, Any]) -> Dict[str, Any]:
    state.pop("pid", None)
    pending = state.get("pending")
    text = f"Floorplan of {root}: {state['state']}"
    if state.get("passes"):
        text += f", {state.get('labelled', 0)} file(s) described in {state['passes']} pass(es)"
    if pending is not None:
        text += f", {pending} left"
    return {"output": text + "." + (f" {state['note']}" if state.get("note") else ""), "exit_code": 0, "root": root, "job": state}


__all__ = ["start", "status", "stop", "PASS_LABELS"]
