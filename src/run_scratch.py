"""Where the commands of a run leave their temporary files: outside the project they work on.

Until 22-12-2026 that folder was `.faustus-tmp/` inside the workspace, so `git status`, a listing or a packaged
project showed scratch files nobody had asked for. Each workspace now has a folder of its own in the system's
temporary directory, with one folder per run in it. The file tools accept paths there like those of the
workspace (`tool_execution._resolve_tool_path_in_roots`), so a script written with a file tool runs from the
shell and the other way round. Folders nobody has touched for a week go away.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

HOLDER = "faustus-runs"
KEEP_DAYS = 7
_PRUNE_EVERY_S = 6 * 3600
_last_prune = 0.0
_lock = threading.Lock()


def base_for(workspace: Optional[str], agent_dir: str) -> str:
    """The folder that holds this workspace's runs. Without a workspace, the agent's own data folder."""
    if not workspace:
        return os.path.join(os.path.abspath(agent_dir), ".faustus-tmp")
    real = os.path.normcase(os.path.realpath(workspace))
    name = hashlib.sha256(real.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return os.path.join(os.path.realpath(tempfile.gettempdir()), HOLDER, name)


def _newest(folder: str) -> float:
    newest = os.stat(folder).st_mtime
    for root, _dirs, files in os.walk(folder):
        for name in [".", *files]:
            try:
                newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
            except OSError:
                continue
    return newest


def prune(holder: Optional[str] = None, *, now: Optional[float] = None, keep_days: float = KEEP_DAYS) -> int:
    """Remove run folders where nothing has changed for `keep_days`. Returns how many went."""
    holder = holder or os.path.join(os.path.realpath(tempfile.gettempdir()), HOLDER)
    limit = (now or time.time()) - keep_days * 86400
    gone = 0
    try:
        workspaces = [entry.path for entry in os.scandir(holder) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return 0
    for workspace in workspaces:
        try:
            runs = [entry.path for entry in os.scandir(workspace) if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for run in runs:
            try:
                if _newest(run) < limit:
                    shutil.rmtree(run)
                    gone += 1
            except OSError as error:
                logger.debug("[run-scratch] %s stays: %s", run, error)
        try:
            os.rmdir(workspace)  # only when nothing is left in it
        except OSError:
            pass
    return gone


def prune_in_background() -> None:
    """At most one pass every few hours, never in the way of the command that asked for its folder."""
    global _last_prune
    with _lock:
        if _last_prune and time.monotonic() - _last_prune < _PRUNE_EVERY_S:
            return
        _last_prune = time.monotonic() or 0.001
    threading.Thread(target=prune, name="run-scratch-prune", daemon=True).start()
