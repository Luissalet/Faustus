"""Subprocess helpers every app re-wrote six times: no console window, UTF-8 output, killing a whole process tree,
finding an executable on a Windows machine, and showing a file in the file manager.

Standard library only (``psutil`` is used for the process tree when it is installed, never required).

* :func:`run` — a bounded ``subprocess.run``: argument list only, ``stdin`` closed unless ``input`` is given, output decoded
  as UTF-8 with ``errors="replace"``, the **tree** killed on timeout or when ``cancel`` (a ``threading.Event``) is set.
* :func:`run_streaming` — feed every output line to a callback while the command runs (ffmpeg ``-progress``, yt-dlp, pip…).
* :func:`popen` — ``subprocess.Popen`` with the same defaults; ``detached=True`` for a server that must outlive the app,
  ``low_priority=True`` for background work.
* :func:`kill_tree`, :func:`request_stop` — stop verified process trees on Windows and process groups on POSIX.
* :func:`find_exe`, :func:`exe_candidates` — where a program lives: explicit path, environment variables, PATH
  (``.exe``/``.com`` only on Windows), WinGet links, WindowsApps, Program Files, ``$HOARD_HOME/bin``.
* :func:`reveal_in_file_manager` — ``explorer /select,`` as an argument **list** (never a string with quotes in it).
* :func:`build_env` — the environment child processes get (UTF-8 for Python children).

Every child is started with ``CREATE_NO_WINDOW`` on Windows (a console flashing for each call was the bug in 13 call sites) and
in its own process group / session, so :func:`kill_tree` reaches the grandchildren (yt-dlp -> ffmpeg).
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from ._process import popen_hidden, run_hidden
from .errors import HoardLinkError
from .launch import hoard_home, process_created

__all__ = [
    "Cancelled", "IS_WIN", "no_window_kwargs", "build_env", "popen", "run", "run_streaming", "kill_tree", "request_stop",
    "pid_alive", "exe_candidates", "find_exe", "which", "resolve_value", "exe_in_dir", "reveal_command", "reveal_in_file_manager", "tail_lines",
]

log = logging.getLogger("hoard_link.proc")

IS_WIN = sys.platform.startswith("win")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_BELOW_NORMAL = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
_BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
_POLL_S = 0.1


class Cancelled(HoardLinkError):
    """The caller's ``cancel`` event was set; the process tree has been killed. ``partial`` may carry what had been produced."""

    def __init__(self, message: str = "Cancelled.", partial: Any = None):
        super().__init__(message)
        self.partial = partial


# ---------------------------------------------------------------- basics --

def no_window_kwargs() -> dict[str, Any]:
    """``{"creationflags": CREATE_NO_WINDOW}`` on Windows, ``{}`` elsewhere."""
    return {"creationflags": _CREATE_NO_WINDOW} if IS_WIN else {}


def _argv(args: Sequence[Any]) -> list[str]:
    if isinstance(args, (str, bytes)):
        raise TypeError("pass the command as a list of arguments, never as one string (no shell is involved)")
    return [os.fspath(a) if isinstance(a, os.PathLike) else str(a) for a in args]


def build_env(base: Optional[dict[str, str]] = None, **extra: Any) -> dict[str, str]:
    """``base`` (default: a copy of ``os.environ``) plus ``extra`` (``None`` removes a key), with UTF-8 forced for Python children
    (``PYTHONUTF8=1``, ``PYTHONIOENCODING=utf-8``) so a non-ASCII file name never raises ``UnicodeDecodeError`` under cp1252."""
    env = dict(os.environ if base is None else base)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for key, value in extra.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def tail_lines(text: str, n: int = 12, limit: int = 1200) -> str:
    """The last ``n`` non-empty lines of ``text`` (at most ``limit`` characters): the useful end of an error log."""
    lines = [ln.rstrip() for ln in str(text or "").splitlines() if ln.strip()]
    return "\n".join(lines[-n:])[-limit:]


# ---------------------------------------------------------------- popen --

def popen(args: Sequence[Any], *, detached: bool = False, low_priority: bool = False, **kw: Any) -> subprocess.Popen:
    """``subprocess.Popen`` with the family's defaults.

    * ``stdin`` is closed unless you pass one; text mode (``text=True`` / ``encoding=``) decodes as UTF-8 with ``errors="replace"``.
    * Windows: ``CREATE_NO_WINDOW`` always and ``CREATE_NEW_PROCESS_GROUP`` (so Ctrl+Break can address the child). POSIX: a new session (the child leads its own process group, :func:`kill_tree` kills the group).
    * ``detached=True``: the child must outlive this process — stdio goes to the null device, ``close_fds``, and on Windows
      ``CREATE_BREAKAWAY_FROM_JOB`` is tried first (a Task Manager "end tree" then does not take it down).
    * ``low_priority=True``: below-normal priority (``BELOW_NORMAL_PRIORITY_CLASS`` / ``nice 10``).
    """
    argv = _argv(args)
    kw = dict(kw)
    # Match the wrapper's UTF-8 text protocol on Windows Python children too.
    # Explicit caller environments remain authoritative.
    if kw.get("env") is None:
        kw["env"] = build_env()
    kw.setdefault("stdin", subprocess.DEVNULL)
    if kw.get("text") or kw.get("universal_newlines") or kw.get("encoding"):
        kw.setdefault("encoding", "utf-8")
        kw.setdefault("errors", "replace")
    if detached:
        kw.setdefault("stdout", subprocess.DEVNULL)
        kw.setdefault("stderr", subprocess.DEVNULL)
        kw.setdefault("close_fds", True)
    if not IS_WIN:
        kw.setdefault("start_new_session", True)
        proc = popen_hidden(argv, **kw)
        if low_priority:
            try:
                os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
            except (OSError, AttributeError):
                pass
        return proc
    flags = int(kw.pop("creationflags", 0)) | _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    if low_priority:
        flags |= _BELOW_NORMAL
    if detached:
        try:
            return popen_hidden(argv, creationflags=flags | _BREAKAWAY, **kw)
        except OSError:
            pass  # the parent's job does not allow breakaway
    return popen_hidden(argv, creationflags=flags, **kw)


# ---------------------------------------------------------------- killing --

def pid_alive(pid: int) -> bool:
    """True while ``pid`` is a running process (a zombie awaiting its parent counts as gone)."""
    if pid <= 0:
        return False
    if IS_WIN:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        k32.OpenProcess.restype = wintypes.HANDLE
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


class _WindowsProcesses:
    """Open handles pin process identities across enumeration, waiting and termination."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class ProcessEntry(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        self.ctypes = ctypes
        self.filetime = wintypes.FILETIME
        self.entry = ProcessEntry
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        self.kernel = k32

        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessId.argtypes = [wintypes.HANDLE]
        k32.GetProcessId.restype = wintypes.DWORD
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        k32.Process32NextW.argtypes = k32.Process32FirstW.argtypes

    def open(self, pid: int) -> int:
        # PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
        handle = self.kernel.OpenProcess(0x00101001, False, pid)
        if not handle:
            error = self.ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: no process with this PID
                raise ProcessLookupError(pid)
            raise self.ctypes.WinError(error)
        return handle

    def pid(self, handle: int) -> int:
        return self.kernel.GetProcessId(handle)

    def close(self, handle: int) -> None:
        self.kernel.CloseHandle(handle)

    def alive(self, handle: int) -> bool:
        return self.kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT

    def created(self, handle: int) -> int:
        times = [self.filetime() for _ in range(4)]
        if not self.kernel.GetProcessTimes(handle, *(self.ctypes.byref(t) for t in times)):
            raise self.ctypes.WinError()
        created = times[0]
        return (created.dwHighDateTime << 32) | created.dwLowDateTime

    def parents(self) -> dict[int, int]:
        snapshot = self.kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if snapshot == self.ctypes.c_void_p(-1).value:
            raise self.ctypes.WinError()
        try:
            entry = self.entry()
            entry.dwSize = self.ctypes.sizeof(entry)
            row = self.ctypes.byref(entry)
            parents = {}
            found = self.kernel.Process32FirstW(snapshot, row)
            while found:
                parents[entry.th32ProcessID] = entry.th32ParentProcessID
                found = self.kernel.Process32NextW(snapshot, row)
            if self.ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise self.ctypes.WinError()
            return parents
        finally:
            self.close(snapshot)

    def terminate(self, handle: int) -> None:
        self.kernel.TerminateProcess(handle, 1)


def _windows_tree(processes: _WindowsProcesses, pid: int, root: int, created: int,
                  handles: ExitStack, previous: tuple[tuple[int, int], ...] = ()) -> list[tuple[int, int]]:
    """Extend the pinned family using links that still hold after opening both handles."""
    children: dict[int, list[int]] = {}
    for child, parent in processes.parents().items():
        children.setdefault(parent, []).append(child)

    verified = {pid: root}
    verified.update(previous)
    family = [(pid, root, created, 0)]
    family.extend((child, handle, processes.created(handle), 0)
                  for child, handle in previous if child != pid)
    known_count = len(family)
    opened = set(verified)
    for parent, _, parent_created, _ in family:
        for child in children.get(parent, ()):
            if child in opened:
                continue
            try:
                handle = processes.open(child)
                handles.callback(processes.close, handle)
                child_created = processes.created(handle)
            except OSError:
                continue
            if child_created > parent_created and processes.alive(handle):
                family.append((child, handle, child_created, parent))
                opened.add(child)

    if len(family) == known_count:
        return list(verified.items())
    parents = processes.parents()
    for child, handle, _, parent in family[known_count:]:
        if parent in verified and parents.get(child) == parent:
            verified[child] = handle
    return list(verified.items())


def _windows_creation_matches(ticks: int, expected: float) -> bool:
    """Match both persisted FILETIME conversions without a time tolerance."""
    epoch_ticks = 116_444_736_000_000_000
    # psutil subtracts in integer ticks and casts to a C double before dividing.
    bridge_time = float(ticks - epoch_ticks) / 10_000_000
    launcher_time = ticks / 10_000_000 - 11_644_473_600
    return expected in (bridge_time, launcher_time)


def _windows_kill_tree(pid: int, created_at: Optional[float], *, root: Optional[int], grace_s: float, force: bool) -> bool:
    if pid <= 0:
        return False

    processes = _WindowsProcesses()
    borrowed = root is not None
    with ExitStack() as handles:
        if root is None:
            try:
                root = processes.open(pid)
            except ProcessLookupError:
                return True
            except OSError:
                return False
            handles.callback(processes.close, root)
        elif processes.pid(root) != pid:
            return False

        try:
            if not processes.alive(root):
                return True
            created = processes.created(root)
            if not borrowed and (created_at is None or not 0 < created_at < float("inf")):
                return False
            if created_at is not None and not _windows_creation_matches(created, created_at):
                return True  # The recorded process is gone; this handle belongs to its replacement.
            family = _windows_tree(processes, pid, root, created, handles)
        except OSError:
            return False

        def survivors() -> list[tuple[int, int]]:
            return [(child, handle) for child, handle in reversed(family) if processes.alive(handle)]

        def wait(seconds: float) -> list[tuple[int, int]]:
            deadline = time.monotonic() + seconds
            while remaining := survivors():
                if time.monotonic() >= deadline:
                    break
                time.sleep(_POLL_S)
            return remaining

        complete = True
        if grace_s > 0:
            remaining = survivors()
            if remaining:
                command = ["taskkill"]
                for child, _ in remaining:
                    command.extend(["/PID", str(child)])
                try:
                    run_hidden(command, capture_output=True, timeout=20, stdin=subprocess.DEVNULL, **no_window_kwargs())
                except (OSError, subprocess.SubprocessError):
                    pass
            wait(grace_s)
            # Pinned handles still identify the original parents if they exited during grace.
            try:
                family = _windows_tree(processes, pid, root, created, handles, tuple(family))
            except OSError:
                complete = False
            remaining = survivors()
            if not force:
                return complete and not remaining
        else:
            remaining = survivors()

        for _, handle in remaining:
            processes.terminate(handle)
        return not wait(3.0) and complete


def _children_pids(pid: int) -> list[int]:
    """Descendants of ``pid`` (psutil when installed, else /proc on Linux, else none)."""
    try:
        import psutil  # type: ignore

        return [c.pid for c in psutil.Process(pid).children(recursive=True)]
    except Exception:  # noqa: BLE001 - not installed, no such process, access denied
        pass
    parents: dict[int, list[int]] = {}
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                stat = Path(f"/proc/{entry}/stat").read_text()
                ppid = int(stat.rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            parents.setdefault(ppid, []).append(int(entry))
    except OSError:
        return []
    out: list[int] = []
    queue = [pid]
    while queue:
        for child in parents.get(queue.pop(), []):
            out.append(child)
            queue.append(child)
    return out


def _signal_tree(pid: int, sig: int) -> None:
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError):
        pgid = -1
    if pgid == pid and pgid != os.getpgrp():  # the child leads its own group: the signal reaches every descendant in it
        try:
            os.killpg(pgid, sig)
            return
        except (ProcessLookupError, PermissionError):
            pass
    victims = _children_pids(pid) + [pid]
    for victim in reversed(victims):
        try:
            os.kill(victim, sig)
        except (ProcessLookupError, PermissionError):
            pass


def kill_tree(target: "int | subprocess.Popen", *, created_at: Optional[float] = None,
              grace_s: float = 5.0, force: bool = True) -> bool:
    """Stop a process and its descendants. Return True when the verified family is gone.

    On Windows a PID requires its recorded creation time (Unix seconds), or pass the
    original Popen, whose handle pins the root. Only verified descendants are signalled.
    POSIX uses the process group where available. Zero grace goes straight to forced stop.
    """
    proc = target if hasattr(target, "pid") else None
    pid = int(target.pid if proc is not None else target)  # type: ignore[union-attr, arg-type]

    if IS_WIN:
        if proc is not None and proc.poll() is not None:
            return True
        root = getattr(proc, "_handle", None)  # subprocess holds this Windows handle until the Popen is released.
        if proc is not None and root is None:
            return False
        stopped = _windows_kill_tree(pid, created_at, root=root, grace_s=grace_s, force=force)
        if proc is not None:
            proc.poll()
        return stopped

    def alive() -> bool:
        if proc is not None:
            return proc.poll() is None
        return process_created(pid) == created_at if created_at else pid_alive(pid)

    def wait(seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while alive():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    if not alive():
        return True
    polite = grace_s > 0
    _signal_tree(pid, signal.SIGTERM if polite else signal.SIGKILL)
    if wait(grace_s if polite else 2.0):
        return True
    if force and polite and alive():
        _signal_tree(pid, signal.SIGKILL)
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass
        return wait(3.0)
    return not alive()


def request_stop(proc: subprocess.Popen) -> None:
    """Ask politely so the program can save its work: ``CTRL_BREAK_EVENT`` on Windows (the child was started by :func:`popen`,
    so it has its own process group), ``SIGTERM`` to the group on POSIX."""
    try:
        if IS_WIN:
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
        else:
            _signal_tree(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError, ValueError):
        pass


# ---------------------------------------------------------------- run --

def _drain(proc: subprocess.Popen) -> tuple[Any, Any]:
    try:
        return proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:  # a grandchild still holds the pipes
        kill_tree(proc, grace_s=0)
        try:
            return proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            return ("" if getattr(proc, "text_mode", True) else b""), ""


def run(args: Sequence[Any], *, timeout: Optional[float] = None, cwd: Any = None, env: Optional[dict[str, str]] = None,
        input: Any = None, check: bool = False, text: bool = True, cancel: Optional[threading.Event] = None,
        grace_s: float = 2.0) -> subprocess.CompletedProcess:
    """Run a command to the end and capture its output.

    ``text=True`` (default) decodes stdout/stderr as UTF-8 with ``errors="replace"``; ``text=False`` returns bytes. ``stdin`` is
    closed unless ``input`` is given. On ``timeout`` the process **tree** is killed and :class:`subprocess.TimeoutExpired` is
    raised (with the output so far); when ``cancel`` is set it is killed and :class:`Cancelled` is raised. A command that cannot
    be started raises ``OSError`` (``FileNotFoundError``); ``check=True`` raises ``CalledProcessError`` on a non-zero exit.
    """
    argv = _argv(args)
    kw: dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "cwd": os.fspath(cwd) if cwd else None, "env": env}
    if text:
        kw["text"] = True
    if input is not None:
        kw["stdin"] = subprocess.PIPE
    proc = popen(argv, **kw)
    deadline = time.monotonic() + timeout if timeout else None
    pending = input
    try:
        while True:
            slice_s: Optional[float] = None
            if cancel is not None:
                slice_s = _POLL_S
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout or 0)
                slice_s = left if slice_s is None else min(slice_s, left)
            try:
                out, err = proc.communicate(pending, timeout=slice_s)
                break
            except subprocess.TimeoutExpired:
                pending = None
                if cancel is not None and cancel.is_set():
                    raise Cancelled() from None
                if deadline is not None and time.monotonic() >= deadline:
                    raise
    except (subprocess.TimeoutExpired, Cancelled) as stop:
        kill_tree(proc, grace_s=grace_s)
        out, err = _drain(proc)
        if isinstance(stop, subprocess.TimeoutExpired):
            raise subprocess.TimeoutExpired(argv, timeout or 0, output=out, stderr=err) from None
        stop.partial = out
        raise
    except BaseException:
        kill_tree(proc, grace_s=0)
        raise
    done = subprocess.CompletedProcess(argv, proc.returncode, out, err)
    if check and done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, argv, output=out, stderr=err)
    return done


def run_streaming(args: Sequence[Any], on_line: Callable[[str], None], *, stderr_line: Optional[Callable[[str], None]] = None,
                  timeout: Optional[float] = None, cancel: Optional[threading.Event] = None, cwd: Any = None,
                  env: Optional[dict[str, str]] = None, grace_s: float = 2.0, low_priority: bool = False) -> int:
    """Run a command and hand every stdout line to ``on_line`` (a ``\\r`` also ends a line, so progress meters stream).

    ``stderr_line`` gets the stderr lines; without it stderr is merged into stdout. Returns the exit code. Callback errors are
    swallowed (a broken parser must not stop the reader). On ``timeout`` the tree is killed and ``TimeoutExpired`` is raised; when
    ``cancel`` is set it is killed and :class:`Cancelled` is raised. The reader threads are always joined before returning.
    """
    argv = _argv(args)
    kw: dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE if stderr_line else subprocess.STDOUT,
                          "cwd": os.fspath(cwd) if cwd else None, "env": env, "text": True, "bufsize": 1}
    proc = popen(argv, low_priority=low_priority, **kw)

    def reader(stream: Any, callback: Callable[[str], None]) -> None:
        try:
            for raw in iter(stream.readline, ""):
                line = raw.rstrip("\r\n")
                try:
                    callback(line)
                except Exception:  # noqa: BLE001
                    log.debug("a line callback raised", exc_info=True)
        except (OSError, ValueError):
            pass

    threads = [threading.Thread(target=reader, args=(proc.stdout, on_line), name="hoard-proc-out", daemon=True)]
    if stderr_line:
        threads.append(threading.Thread(target=reader, args=(proc.stderr, stderr_line), name="hoard-proc-err", daemon=True))
    for t in threads:
        t.start()
    started = time.monotonic()
    stop: Optional[str] = None
    try:
        while True:
            try:
                proc.wait(timeout=_POLL_S)
                break
            except subprocess.TimeoutExpired:
                pass
            if cancel is not None and cancel.is_set():
                stop = "cancel"
                break
            if timeout is not None and time.monotonic() - started > timeout:
                stop = "timeout"
                break
    except BaseException:
        kill_tree(proc, grace_s=0)
        raise
    finally:
        if proc.poll() is None:
            kill_tree(proc, grace_s=grace_s)
        for t in threads:
            t.join(timeout=5)
        if any(t.is_alive() for t in threads):  # a grandchild holds the pipe open
            kill_tree(proc, grace_s=0)
            for t in threads:
                t.join(timeout=2)
    if stop == "cancel":
        raise Cancelled()
    if stop == "timeout":
        raise subprocess.TimeoutExpired(argv, timeout or 0)
    return int(proc.returncode)


# ---------------------------------------------------------------- finding programs --

def _clean_spec(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _exe_names(name: str, allow_scripts: bool) -> list[str]:
    if not IS_WIN:
        return [name]
    low = name.lower()
    if low.endswith((".exe", ".com")):
        return [name]
    names = [name + ".exe", name + ".com"]
    if allow_scripts:
        names += [name + ".cmd", name + ".bat"]
    return names


def _is_runnable(path: Path) -> bool:
    try:
        return path.is_file() and (IS_WIN or os.access(path, os.X_OK))
    except OSError:
        return False


def exe_in_dir(directory: "str | Path", name: str, allow_scripts: bool) -> Optional[str]:
    for candidate in _exe_names(name, allow_scripts):
        p = Path(directory) / candidate
        if _is_runnable(p):
            return str(p)
    return None


def _path_dirs() -> list[str]:
    raw = os.environ.get("PATH") or os.environ.get("Path") or ""
    return [d.strip().strip('"') for d in raw.split(os.pathsep) if d.strip()]


def resolve_value(value: Any, name: str, allow_scripts: bool) -> Optional[str]:
    """An explicit path / environment value: a file, a folder that holds ``name``, or a bare command found on PATH."""
    text = _clean_spec(value)
    if not text:
        return None
    text = os.path.expanduser(text)
    p = Path(text)
    if p.is_dir():
        return exe_in_dir(p, name, allow_scripts)
    if os.sep in text or "/" in text or (IS_WIN and "\\" in text):
        return str(p) if p.is_file() else None
    for d in _path_dirs():
        found = exe_in_dir(d, text, allow_scripts)
        if found:
            return found
    return None


def _well_known_dirs(name: str) -> list[tuple[str, str]]:
    """(directory, how) places a program of that name is commonly installed."""
    out: list[tuple[str, str]] = []
    env = os.environ
    if IS_WIN:
        local = env.get("LOCALAPPDATA", "")
        if local:
            out.append((str(Path(local) / "Microsoft" / "WinGet" / "Links"), "winget"))
            out.append((str(Path(local) / "Microsoft" / "WindowsApps"), "system"))
        for var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            base = env.get(var)
            if base:
                for sub in (name, f"{name}/bin", "nodejs" if name == "node" else name):
                    out.append((str(Path(base) / sub), "system"))
        choco = env.get("ChocolateyInstall")
        if choco:
            out.append((str(Path(choco) / "bin"), "system"))
        profile = env.get("USERPROFILE")
        if profile:
            out.append((str(Path(profile) / "scoop" / "shims"), "system"))
        out.append((f"C:/{name}/bin", "system"))
    else:
        for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", str(Path.home() / ".local" / "bin")):
            out.append((d, "system"))
    return out


def exe_candidates(name: str, *, explicit: Optional[str] = None, env_vars: Iterable[str] = (), extra_dirs: Iterable[Any] = (),
                   allow_scripts: bool = False) -> list[tuple[str, str]]:
    """Every place ``name`` exists, in lookup order, as ``(path, how)``; ``how`` is ``explicit``, ``env``, ``extra``, ``path``,
    ``winget``, ``system`` or ``hoard-bin``. Nothing is run; a file that exists is a candidate (verify it with the caller's own check).

    Order: ``explicit`` > ``env_vars`` (each a path, a folder or a command name) > ``extra_dirs`` > PATH (``.exe``/``.com`` only on
    Windows — ``.cmd``/``.bat`` shims cannot be spawned safely, unless ``allow_scripts``) > WinGet links > WindowsApps >
    Program Files and other usual folders > ``$HOARD_HOME/bin``.
    """
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(path: Optional[str], how: str) -> None:
        if not path:
            return
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            found.append((path, how))

    if explicit:
        add(resolve_value(explicit, name, allow_scripts=True), "explicit")
    for var in env_vars:
        add(resolve_value(os.environ.get(var), name, allow_scripts=True), "env")
    for d in extra_dirs:
        if d:
            add(exe_in_dir(d, name, allow_scripts), "extra")
    for d in _path_dirs():
        add(exe_in_dir(d, name, allow_scripts), "path")
    for d, how in _well_known_dirs(name):
        add(exe_in_dir(d, name, allow_scripts), how)
    add(exe_in_dir(hoard_home() / "bin", name, allow_scripts), "hoard-bin")
    return found


def _passes(path: str, verify_args: Sequence[str]) -> bool:
    try:
        done = run([path, *verify_args], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def find_exe(name: str, *, explicit: Optional[str] = None, env_vars: Iterable[str] = (), extra_dirs: Iterable[Any] = (),
             verify_args: Optional[Sequence[str]] = None, allow_scripts: bool = False) -> Optional[str]:
    """The first working path of ``name`` (see :func:`exe_candidates` for the order), or ``None``.

    With ``verify_args`` (``["-version"]``) a candidate counts only when running it with them exits 0 (a broken shim or a
    quarantined download is skipped and the next candidate tried); without it the file only has to exist and be executable.
    """
    for path, _how in exe_candidates(name, explicit=explicit, env_vars=env_vars, extra_dirs=extra_dirs, allow_scripts=allow_scripts):
        if verify_args is None or _passes(path, verify_args):
            return path
    return None


def which(name: str) -> Optional[str]:
    """``find_exe(name)`` without verification (the one place an app asks where a program is)."""
    return find_exe(name)


# ---------------------------------------------------------------- file manager --

def reveal_command(path: "str | Path", platform: Optional[str] = None) -> Optional[list[str]]:
    """The argument list that shows ``path`` in the file manager, or ``None`` when nothing at that path or above it exists.

    Windows: ``["explorer.exe", "/select,", path]`` — the path is its own argument, so a quote or a space in it can never
    change the command (the old ``explorer /select,"<path>"`` string could). macOS: ``open -R``. Elsewhere: ``xdg-open`` on the
    folder.
    """
    plat = platform or sys.platform
    p = Path(os.fspath(path))
    target = p
    if not target.exists():
        target = p.parent
        if not target.exists():
            return None
    if plat.startswith("win"):
        return ["explorer.exe", "/select,", str(p)] if p.exists() else ["explorer.exe", str(target)]
    if plat == "darwin":
        return ["open", "-R", str(p)] if p.exists() else ["open", str(target)]
    return ["xdg-open", str(target if target.is_dir() else target.parent)]


def reveal_in_file_manager(path: "str | Path") -> bool:
    """Show a file (selected) or a folder in the system file manager. True when the command was started."""
    cmd = reveal_command(path)
    if not cmd:
        return False
    try:
        popen(cmd, detached=True)
    except OSError:
        return False
    return True
