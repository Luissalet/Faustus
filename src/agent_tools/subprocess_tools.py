import asyncio
import codecs
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import tempfile
import time
from typing import Any, Optional, Callable, Awaitable, Tuple, Dict, List, Mapping
from core.platform_compat import IS_WINDOWS, find_bash
from src import process_ownership, sandbox_exec
from src.constants import MAX_OUTPUT_CHARS
from src.native_env import VENV_MARKERS, is_private_name, native_host_environment, host_kind, TARGET_CONTAINER, TARGET_REMOTE
from src.process_hidden import create_subprocess_exec_hidden, create_subprocess_shell_hidden

logger = logging.getLogger(__name__)

DEFAULT_BASH_TIMEOUT = 60 * 60     # 1 hour
DEFAULT_PYTHON_TIMEOUT = 60 * 60


def _execution_target(*, sandboxed: bool, cwd: str, shell: str, remote: bool = False) -> Dict[str, str]:
    """EXEC-01: where a command actually ran, folded into every tool result.

    `host_kind()` (src/native_env.py) answers "what is this machine" —
    windows / wsl / posix. This adds the two facts only the call site knows:
    `sandboxed` (the command ran inside the Docker sandbox, src/sandbox_exec.py)
    and `remote` (dispatched to an external worker, src/external_worker.py).
    Container and remote outrank the host, since that is where the command
    actually executed, not where Faustus itself happens to run.
    """
    if remote:
        kind = TARGET_REMOTE
    elif sandboxed:
        kind = TARGET_CONTAINER
    else:
        # IS_WINDOWS is this module's own routing flag (which launcher branch
        # BashTool actually took) — passed in explicitly so it, not a second
        # independent read of the platform, decides "windows" here.
        kind = host_kind(is_windows=IS_WINDOWS)
    return {"kind": kind, "cwd": str(cwd or ""), "shell": str(shell or "")}
# A command that prints nothing for this long is treated as stuck (a server
# left in the foreground, a process waiting for input) and its whole process
# tree is killed. Setting `agent_subprocess_idle_timeout_seconds`; 0 disables.
DEFAULT_IDLE_TIMEOUT = 300


def _idle_timeout_seconds() -> float:
    try:
        from src.settings import get_setting
        v = get_setting("agent_subprocess_idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT)
        v = float(v)
        return v if v > 0 else 0.0
    except Exception:
        return float(DEFAULT_IDLE_TIMEOUT)


def _effective_idle_timeout(key: str) -> float:
    """The configured idle bound, widened to what this box really does.

    `agent_adaptive_idle_timeout` (src/adaptive_timeout.py): 3 x the median of
    the last commands of this kind, clamped to [30, 600] s. Two deliberate
    restrictions on top of the raw formula:

      * it only ever GRANTS time. Shortening the bound would kill the very
        commands the watchdog exists to protect — a long silent build on a box
        whose other commands are quick — so the configured value is the floor;
      * a bound configured BELOW the adaptive window (under 30 s, or 0 =
        disabled) is a deliberate, tighter choice and is used verbatim.

    Returns the fixed value unchanged when the setting is off.
    """
    base = _idle_timeout_seconds()
    try:
        from src import adaptive_timeout as at
        if not base or base < at.MIN_TIMEOUT_S or not at.enabled():
            return base
        value = at.idle_timeout(key, base)
        if value > base:
            at.note_difference(key, value, base)
            return float(value)
    except Exception as e:  # noqa: BLE001 - a tool call never fails over this
        logger.debug("adaptive idle timeout unavailable for %s: %s", key, e)
    return base


def _record_cycle(key: str, started: float) -> None:
    """Remember how long one completed command took (best effort)."""
    try:
        from src import adaptive_timeout as at
        if at.enabled():
            at.record(key, time.time() - float(started))
    except Exception:  # noqa: BLE001
        pass


def _kill_tree(proc) -> Optional[str]:
    """Kill the subprocess AND its children. On Windows the Git-for-Windows
    launcher (bin\\bash.exe) execs the real usr\\bin\\bash.exe which spawns the
    command: a bare proc.kill() only removed the launcher and left a
    foreground `uvicorn` running forever (seen live). taskkill /T takes the
    tree; on POSIX the shell runs in its own session so killpg does.

    Only a live process object this application spawned is killed. Both spellings
    are unconditional and take the children with them, so a pid that has gone
    back to the OS — the process exited, the number was reused — would take down
    whatever holds it now; on this user's machine that is plausibly the Ollama
    server with models resident. src/process_ownership.py decides; the refusal
    text is returned (and logged) rather than raised, since every caller here is
    a cleanup path that must keep going. There is no override argument on
    purpose: the caller upstream is a model.

    The descendants are a second question with a second answer, and
    `process_ownership.terminate_tree` is where it lives: `taskkill /T` and a
    recursive psutil walk both follow *recorded* parent pids, and Windows never
    clears the parent pid of an orphan, so a stranger whose long-dead parent's
    pid was later recycled into ours is indistinguishable from our own child
    until their creation times are compared. `unverified_tree_ok` says only that
    the ROOT needs no further proof — we are holding its unreaped process
    object, so that pid was never back in the pool — not that the tree does.

    Synchronous (the teardown takes well under a second); `_kill_tree_async` is
    the variant for the event loop."""
    verdict = process_ownership.check(proc)
    if not verdict.owned:
        refusal = process_ownership.refusal_message(verdict)
        if verdict.code == "exited":
            # A process that finished on its own is the ordinary case on the
            # cancel path, not something to warn about.
            logger.debug(refusal)
        else:
            logger.warning(refusal)
        return refusal
    pid = verdict.pid
    if pid:
        try:
            outcome = process_ownership.terminate_tree(
                pid,
                spawned_at=process_ownership.spawn_creation_time(pid),
                pgid=process_ownership.process_group_id(pid),
                unverified_tree_ok=True,
            )
            if outcome.rejected:
                logger.warning(
                    "Left %d process(es) alive while killing pid %s: they are "
                    "recorded under it but predate it, so they are not its "
                    "descendants", len(outcome.rejected), pid,
                )
        except Exception as e:
            logger.debug("kill tree %s failed: %s", pid, e)
    try:
        proc.kill()
    except Exception:
        pass
    return None


async def _kill_tree_async(proc) -> Optional[str]:
    """`_kill_tree` off the event loop (taskkill is a blocking subprocess)."""
    try:
        return await asyncio.to_thread(_kill_tree, proc)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    return None


# Commands that never exit on their own (servers, dev watchers, tails). Run in
# the foreground they block the turn until the timeout — the model must start
# them detached (`#!bg` first line) or bounded (`timeout N …`).
_SERVER_LAUNCH_RE = re.compile(
    r"(?:^|[;&|(]\s*)(?:(?:nohup|setsid)\s+)*(?:[\w./\\:-]*python[\w.]*\s+(?:-m\s+)?)?(?:"
    r"uvicorn|gunicorn|hypercorn|daphne|waitress-serve|flask\s+run|streamlit\s+run|"
    r"http\.server|php\s+-S|rails\s+s(?:erver)?\b|ng\s+serve|vite\b(?!\s+build)|next\s+dev|nuxt\s+dev|"
    r"npm\s+(?:run\s+)?(?:start|dev|serve)\b|yarn\s+(?:run\s+)?(?:start|dev|serve)\b|pnpm\s+(?:run\s+)?(?:start|dev|serve)\b|"
    r"node\s+\S*(?:server|app|index)\.[cm]?js\b|nodemon\b|ollama\s+serve|tail\s+-[a-zA-Z]*[fF]|watch\s|"
    r"manage\.py\s+runserver|docker\s+compose\s+up(?![^\n;&|]*\s-d\b)|docker-compose\s+up(?![^\n;&|]*\s-d\b)"
    r")",
    re.I | re.M,
)
# `python app.py` / `python -m flask` / `.venv\Scripts\python.exe app.py` / `py -3 app.py`.
# `--check` is a one-shot flag, not a server — leave it alone.
_PYTHON_APP_RE = re.compile(
    r"(?:^|[;&|(]\s*)(?:(?:nohup|setsid)\s+)*"
    r"(?:[\w./\\:-]*pythonw?(?:\.exe)?|py(?:\.exe)?(?:\s+-\d+(?:\.\d+)?)?)"
    r"\s+(?:-m\s+flask\b|(?:[\w./\\-]+[/\\])?app\.py)\b"
    r"(?!\s+--check\b)",
    re.I | re.M,
)
# POSIX-only detach signals. On Windows/Git Bash, `nohup` and a trailing `&`
# do not actually background a Flask — the turn hangs. `timeout` / Start-Process
# still count everywhere.
_POSIX_DETACH_RE = re.compile(
    r"(?:&\s*$|&\s*\n|\bnohup\b|\bsetsid\b|\bdisown\b|\bscreen\s+-d|\btmux\s+new)",
    re.I | re.M,
)
_ANY_DETACH_RE = re.compile(
    r"(?:\bstart\s+/b\b|Start-Process|\btimeout\s+-?\d|\bgtimeout\s+\d)",
    re.I | re.M,
)
# Kept for callers/tests that still name the old combined signal.
_BACKGROUNDED_RE = re.compile(
    r"(?:&\s*$|&\s*\n|\bnohup\b|\bsetsid\b|\bdisown\b|\bstart\s+/b\b|Start-Process|\btimeout\s+-?\d|\bgtimeout\s+\d|\bscreen\s+-d|\btmux\s+new)",
    re.I | re.M,
)


def _is_detached(command: str, windows: bool) -> bool:
    if _ANY_DETACH_RE.search(command):
        return True
    if windows:
        return False
    return bool(_POSIX_DETACH_RE.search(command))


def looks_like_server_launch(command: str) -> bool:
    """True when the command *looks* like a server/watcher, ignoring detach."""
    cmd = str(command or "")
    return bool(_SERVER_LAUNCH_RE.search(cmd) or _PYTHON_APP_RE.search(cmd))


def _idle_for_command(command: str, key: str = "bash") -> float:
    """Adaptive idle, capped short for server-shaped commands (never adaptive-up)."""
    base = _effective_idle_timeout(key)
    if not looks_like_server_launch(command):
        return base
    try:
        from src.settings import get_setting
        cap = float(get_setting("agent_server_idle_timeout_seconds", 45) or 45)
    except Exception:
        cap = 45.0
    if cap <= 0 or not base:
        return base
    return min(base, cap)


def foreground_server_launch(command: str, *, windows: Optional[bool] = None) -> Optional[str]:
    """Return the matched launcher when `command` starts a server/watcher in
    the foreground (nothing backgrounds or bounds it), else None.

    ``windows=None`` uses ``IS_WINDOWS``. POSIX ``nohup`` / trailing ``&``
    still count as detached; on Windows they do not.
    """
    cmd = str(command or "")
    if not cmd.strip():
        return None
    m = _SERVER_LAUNCH_RE.search(cmd) or _PYTHON_APP_RE.search(cmd)
    if not m:
        return None
    win = IS_WINDOWS if windows is None else bool(windows)
    if _is_detached(cmd, win):
        return None
    return m.group(0).strip(" ;&|(")


def _blocked_server_result(kind: str, tool: str) -> Dict:
    extra = ""
    if IS_WINDOWS:
        extra = " On Windows, `nohup` and a trailing `&` do not detach a server."
    return {
        "error": (
            f"{tool}: `{kind}` starts a long-running server/watcher and would block this turn "
            "(it never exits on its own; the previous attempt hung the run). Do ONE of: "
            "(1) start it detached — put `#!bg` as the FIRST line of the bash or powershell "
            "block and the command below it; you will be re-invoked with its output and can "
            "query/kill it with manage_bg_jobs; (2) bound it: `timeout 30 <command>`; "
            "(3) verify the code without running the server (import it, run its tests, or "
            "call the handler directly)."
            + extra
        ),
        "exit_code": 2,
    }

PROGRESS_INTERVAL_S = 2.0
PROGRESS_TAIL_LINES = 12
TMUX_CAPTURE_LINES = 2000


async def _create_bash_subprocess(command: str, **kwargs):
    """Start the agent shell with Bash semantics on every supported OS.

    ``asyncio.create_subprocess_shell`` delegates to ``cmd.exe`` on native
    Windows.  That contradicts the Bash tool contract and makes POSIX commands
    such as ``pwd``, ``ls -la``, and ``cat`` unreliable even when the launcher
    has found Git Bash.  Pass the selected workspace as a structural ``cwd``
    argument; Git Bash inherits that native Windows directory and exposes it
    using its normal ``/c/...`` representation.
    """
    # The agent's shell runs the USER's commands in the USER's workspace, so it
    # is a foreign child: a `pip install` or `pytest` here must reach their
    # interpreter, not ours. The caller hands us ctx["subproc_env"], a copy of
    # Faustus's own environment, which names our virtualenv in VIRTUAL_ENV,
    # leads PATH with our bin/ and can carry a PYTHONPATH — inherited, the
    # command silently resolves against our site-packages. Filtering the base
    # we were given (rather than replacing it) keeps the caller's TERM/HOME.
    kwargs["env"] = native_host_environment(kwargs.get("env"))
    if IS_WINDOWS:
        bash = find_bash()
        if not bash:
            raise RuntimeError(
                "Git Bash is required for the Bash tool on Windows; "
                "install Git for Windows and restart Faustus"
            )
        return await create_subprocess_exec_hidden(bash, "-c", command, **kwargs)
    # Own session/process group so a stuck command's whole tree can be killed.
    kwargs.setdefault("start_new_session", True)
    return await create_subprocess_shell_hidden(command, **kwargs)


def _tmux_session_name(session_id: Optional[str]) -> str:
    raw = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(session_id or "default")).strip("-")
    return f"ody-agent-{raw[:80] or 'default'}"


async def _run_exec(*args: str, timeout: float = 10) -> Tuple[str, str, int]:
    proc = await create_subprocess_exec_hidden(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return "", "timeout", 124
    return (
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
        proc.returncode or 0,
    )


async def _tmux_has_session(name: str) -> bool:
    _, _, rc = await _run_exec("tmux", "has-session", "-t", name, timeout=3)
    return rc == 0


async def _tmux_capture(name: str) -> str:
    out, _, _ = await _run_exec(
        "tmux", "capture-pane", "-p", "-J", "-S", f"-{TMUX_CAPTURE_LINES}", "-t", name,
        timeout=5,
    )
    return out


async def _tmux_send_line(name: str, line: str) -> None:
    if line:
        await _run_exec("tmux", "send-keys", "-t", name, "-l", line, timeout=5)
    await _run_exec("tmux", "send-keys", "-t", name, "C-m", timeout=5)


async def _ensure_tmux_session(name: str, cwd: str, env: Optional[dict]) -> None:
    if await _tmux_has_session(name):
        await _run_exec("tmux", "send-keys", "-t", name, "stty -echo", "C-m", timeout=5)
        return
    # The same venv leak as _create_bash_subprocess, on the path POSIX takes
    # whenever tmux is installed. The session's shell is spawned by the tmux
    # SERVER, which inherited Faustus's environment, so passing `env=` to the
    # client here would change nothing — this `env` command is the only place
    # that decides what the agent's commands actually see. Unset the markers
    # and hand it a PATH our venv's bin no longer leads.
    native_path = native_host_environment().get("PATH") or ""
    scrub = [part for marker in VENV_MARKERS for part in ("-u", marker)]
    # The tmux SERVER inherited Faustus's environment, private variables
    # included (the internal token is a key to this app): unset them for the
    # shell the model drives, as native_host_environment does everywhere else.
    scrub += [part for key in sorted(os.environ) if is_private_name(key) for part in ("-u", key)]
    if native_path:
        # Only when we have one: `PATH=` would leave the shell unable to exec.
        scrub.append(f"PATH={native_path}")
    await _run_exec(
        "tmux", "new-session", "-d", "-s", name, "-c", cwd,
        "env",
        *scrub,
        f"TERM={env.get('TERM', 'xterm-256color') if env else 'xterm-256color'}",
        f"COLUMNS={env.get('COLUMNS', '120') if env else '120'}",
        f"LINES={env.get('LINES', '40') if env else '40'}",
        "/bin/bash",
        "--noprofile",
        "--norc",
        timeout=10,
    )
    if not await _tmux_has_session(name):
        raise RuntimeError(f"failed to create tmux session {name}")
    await _run_exec("tmux", "send-keys", "-t", name, "stty -echo", "C-m", timeout=5)


def _output_after_marker(capture: str, start_marker: str, end_marker: str) -> Tuple[str, Optional[int]]:
    """Return output and exit status, or None while the command is still running."""
    lines = capture.splitlines()
    start_idx = -1
    end_idx = -1
    rc = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == start_marker:
            start_idx = idx
            rc = None
        elif stripped.startswith(end_marker):
            suffix = stripped[len(end_marker):]
            if re.fullmatch(r"[0-9]{1,3}", suffix) and int(suffix) <= 255:
                end_idx, rc = idx, int(suffix)
    if rc is None:
        return (capture if start_idx < 0 else "\n".join(lines[start_idx + 1:])), None
    # A long command can evict START from the bounded pane history. Its
    # per-invocation END still identifies both completion and the real status.
    prefix = "[earlier output truncated by tmux]\n" if start_idx < 0 else ""
    return prefix + "\n".join(lines[start_idx + 1:end_idx]), rc


async def _run_tmux_bash(
    content: str,
    *,
    session_id: str,
    cwd: str,
    env: Optional[dict],
    timeout: float,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]] = None,
    idle_timeout: float = 0,
) -> Tuple[str, str, Optional[int], Any]:
    name = _tmux_session_name(session_id)
    await _ensure_tmux_session(name, cwd, env)

    fd, script = tempfile.mkstemp(prefix="ody_cmd_", suffix=".sh")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content if content.endswith("\n") else content + "\n")
        return await _run_tmux_script(name, script, timeout, progress_cb, idle_timeout=idle_timeout)
    finally:
        try:
            os.unlink(script)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove temporary shell script", exc_info=True)


async def _run_tmux_script(
    name: str,
    script: str,
    timeout: float,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]],
    idle_timeout: float = 0,
) -> Tuple[str, str, Optional[int], Any]:
    """Run `script` in the tmux session. The fourth value is False when the
    command finished, True when it hit `timeout`, and "idle" when its output
    did not change for `idle_timeout` seconds (0 disables that check), as on
    the plain path: live, 16-12-2026, one check sat silent for 54 minutes."""
    stamp = secrets.token_hex(12)
    start_marker = f"__ODYSSEUS_CMD_START_{stamp}__"
    end_prefix = f"__ODYSSEUS_CMD_END_{stamp}__:"
    # The command goes to the shell as a file it sources, started and closed by
    # ONE typed line. Typing the command and its end marker line by line let a
    # child that reads or drains the terminal swallow the marker lines, and the
    # tool then waited for its full timeout with the work already done.
    # Bash parses the wrapper before sourcing the script, leaving nothing in the
    # terminal for a child to eat; cd and exports still persist in the session.
    _, syntax_err, syntax_rc = await _run_exec("bash", "-n", script, timeout=10)
    if syntax_rc not in (0, 124):
        message = (syntax_err or "").replace(script, "command").strip() or "syntax error"
        return f"bash: the command was not run, it does not parse:\n{message}", "", 2, False
    stdin_null = " </dev/null" if os.environ.get("FAUSTUS_BASH_STDIN_NULL") == "1" else ""
    wrapped = (
        f"printf '\\n{start_marker}\\n'; source {shlex.quote(script)}{stdin_null}; "
        f"printf '\\n{end_prefix}%s\\n' \"$?\""
    )
    await _tmux_send_line(name, wrapped)

    started = time.time()
    last_tail = ""
    last_body = None
    last_change = started
    while True:
        capture = await _tmux_capture(name)
        body, rc = _output_after_marker(capture, start_marker, end_prefix)
        if body != last_body:
            last_body = body
            last_change = time.time()
        tail = "\n".join(body.splitlines()[-PROGRESS_TAIL_LINES:])
        if progress_cb and tail != last_tail:
            last_tail = tail
            try:
                await progress_cb({
                    "elapsed_s": round(time.time() - started, 1),
                    "tail": tail,
                    "tmux_session": name,
                })
            except Exception:
                pass
        if rc is not None:
            cleaned = _clean_tmux_command_output(body, wrapped)
            return cleaned, "", rc, False
        idle = bool(idle_timeout) and time.time() - last_change > idle_timeout
        if idle or time.time() - started > timeout:
            try:
                await _run_exec("tmux", "send-keys", "-t", name, "C-c", timeout=3)
            except Exception:
                pass
            cleaned = _clean_tmux_command_output(body, wrapped)
            return cleaned, "", 124, ("idle" if idle else True)
        await asyncio.sleep(0.5)


def _clean_tmux_command_output(text: str, wrapped_command: str) -> str:
    lines = text.splitlines()
    wrapped_lines = {ln.rstrip() for ln in wrapped_command.splitlines() if ln.strip()}
    cleaned = []
    for line in lines:
        raw = line.rstrip()
        stripped = raw.strip()
        if not stripped:
            cleaned.append(raw)
            continue
        if stripped in wrapped_lines:
            continue
        if stripped.startswith("__ody_rc=") or stripped.startswith("printf "):
            continue
        if re.fullmatch(r"(?:bash|sh)-[\d.]+\$ ?", stripped):
            continue
        if re.fullmatch(r"[\w.@:/~+-]+[#$] ?", stripped):
            continue
        cleaned.append(raw)
    return "\n".join(cleaned).strip()

_STREAM_CHUNK_BYTES = 8192
_STREAM_TAIL_CHARS = 4096
_STREAM_TRUNCATION = "\n[output truncated while draining process]"


class _BoundedStreamText:
    """Retain a prefix without ever stopping pipe drainage."""

    def __init__(self, limit: int = MAX_OUTPUT_CHARS):
        self.limit = limit
        self.text = ""
        self.truncated = False

    def append(self, text: str) -> None:
        available = self.limit - len(self.text)
        if len(text) > available:
            self.truncated = True
        self.text += text[:available]

    def result(self) -> str:
        if self.truncated:
            return self.text[:self.limit - len(_STREAM_TRUNCATION)] + _STREAM_TRUNCATION
        # Match the previous line reader: omit exactly the final LF.
        return self.text.removesuffix("\n")


async def _command_exit(proc: asyncio.subprocess.Process) -> Optional[int]:
    """The command's own exit status (#1114).

    asyncio's ``Process.wait()`` returns only once every pipe is closed, so a child that
    inherited stdout/stderr (``server &`` without redirection, a Popen in a test) kept the
    tool waiting until the idle watchdog killed the whole tree. ``returncode`` is set as
    soon as the process itself exits; the readers are drained for a bounded time after."""
    waiter = asyncio.ensure_future(proc.wait())
    try:
        while not waiter.done():
            if proc.returncode is not None:
                return proc.returncode
            await asyncio.wait({waiter}, timeout=0.1)
        return waiter.result()
    finally:
        if not waiter.done():
            waiter.cancel()


async def _run_subprocess_streaming(
    proc: asyncio.subprocess.Process,
    *,
    timeout: float,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]] = None,
    idle_timeout: Optional[float] = None,
) -> Tuple[str, str, Optional[int], bool]:
    """Run `proc` to completion. Returns (stdout, stderr, returncode, timed_out);
    `timed_out` is True for the hard timeout and the string "idle" when the
    command was killed for printing nothing for `idle_timeout` seconds."""
    # Record the spawn so a kill can tell a live child from a recycled pid.
    process_ownership.note_started(proc)
    started = time.time()
    stdout_full = _BoundedStreamText()
    stderr_full = _BoundedStreamText()
    tail = [""]
    last_activity = [time.time()]
    idle_hit = [False]
    if idle_timeout is None:
        idle_timeout = _idle_timeout_seconds()

    async def _reader(stream, full_buf, label: str):
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = await stream.read(_STREAM_CHUNK_BYTES)
            if chunk:
                # Bytes are activity even without LF or a complete UTF-8 codepoint.
                last_activity[0] = time.time()
            decoded = decoder.decode(chunk, final=not chunk)
            full_buf.append(decoded)
            if decoded:
                fragment = ("! " if label == "err" else "") + decoded
                tail[0] = (tail[0] + fragment)[-_STREAM_TAIL_CHARS:]
            if not chunk:
                break

    async def _idle_watchdog():
        if not idle_timeout:
            return
        while True:
            await asyncio.sleep(min(5.0, idle_timeout))
            if time.time() - last_activity[0] > idle_timeout:
                idle_hit[0] = True
                await _kill_tree_async(proc)
                return

    async def _progress_emitter():
        await asyncio.sleep(PROGRESS_INTERVAL_S)
        while True:
            if progress_cb:
                try:
                    await progress_cb({
                        "elapsed_s": round(time.time() - started, 1),
                        "tail": "\n".join(tail[0].splitlines()[-PROGRESS_TAIL_LINES:]),
                    })
                except Exception:
                    pass
            await asyncio.sleep(PROGRESS_INTERVAL_S)

    rd_out = asyncio.create_task(_reader(proc.stdout, stdout_full, "out"))
    rd_err = asyncio.create_task(_reader(proc.stderr, stderr_full, "err"))
    prog_task = asyncio.create_task(_progress_emitter()) if progress_cb else None
    idle_task = asyncio.create_task(_idle_watchdog()) if idle_timeout else None

    timed_out: object = False
    try:
        await asyncio.wait_for(_command_exit(proc), timeout=timeout)
        if idle_hit[0]:
            timed_out = "idle"
    except asyncio.TimeoutError:
        timed_out = True
        await _kill_tree_async(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except Exception:
            pass
    except asyncio.CancelledError:
        # The turn was stopped / the run cancelled: take the whole tree with us.
        _kill_tree(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except Exception:
            pass
        for t in (rd_out, rd_err):
            t.cancel()
        if prog_task is not None:
            prog_task.cancel()
        if idle_task is not None:
            idle_task.cancel()
        raise
    finally:
        for t in (prog_task, idle_task):
            if t is not None and not t.done():
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        held_open = False
        for t in (rd_out, rd_err):
            try:
                await asyncio.wait_for(t, timeout=1)
            except asyncio.TimeoutError:
                held_open = True
            except (asyncio.CancelledError, Exception):
                pass
        process_ownership.forget(proc)
    if held_open and timed_out is False:
        stderr_full.append("\n[output may be incomplete: a process started by this command still holds its "
                           "output streams]")

    return (
        stdout_full.result(),
        stderr_full.result(),
        proc.returncode,
        timed_out,
    )


async def _run_scoped(proc: asyncio.subprocess.Process, scope: Any, command: str, caller: Any, **kwargs):
    """`_run_subprocess_streaming` plus the processes the command left running (#1105).

    Returns its 4-tuple plus the survivors handed to the process manager. Survivors
    are tracked and reported, never signalled here: deliberate persistence stays."""
    from src import process_survivors
    try:
        result = await _run_subprocess_streaming(proc, **kwargs)
    except BaseException:
        process_survivors.keep_survivors(scope, command, caller, grace_s=0)
        raise
    kept = await asyncio.to_thread(process_survivors.keep_survivors, scope, command, caller)
    return (*result, kept)


def _with_survivors(result: Dict, kept: List[Dict[str, Any]]) -> Dict:
    if not kept or not isinstance(result, dict):
        return result
    from src import process_survivors
    result["still_running"] = kept
    key = "output" if "output" in result else "error"
    result[key] = (str(result.get(key) or "") + "\n" + process_survivors.survivors_note(kept)).strip()
    return result


def _caller_from(ctx: Optional[dict], session_id: Any = None) -> Any:
    from src.process_manager import Caller
    caller = Caller.from_ctx(ctx)
    if not caller.session_id and session_id:
        caller = Caller(owner=caller.owner, session_id=str(session_id), disabled_tools=caller.disabled_tools)
    return caller


def _idle_result(tool: str, idle_s: float, stdout: str, stderr: str) -> Dict:
    from src.tool_execution import _truncate
    return {
        "error": (
            f"{tool}: no output for {int(idle_s)}s while still running — killed with its child processes. "
            "This usually means a server/watcher left in the foreground or a process waiting for input. "
            "Start servers detached (`#!bg` as the first line of the bash block, then manage_bg_jobs), "
            "bound long commands with `timeout N …`, and never run interactive programs."
        ),
        "exit_code": 124,
        "timed_out": True,
        "stdout": _truncate(stdout, MAX_OUTPUT_CHARS),
        "stderr": _truncate(stderr, MAX_OUTPUT_CHARS),
    }

_GIT_MUTATION_RE = re.compile(
    r"(?:^|[;&|(]\s*|\bsudo\s+)git(?:\.exe)?\s+(?:-C\s+\S+\s+|-c\s+\S+\s+|--git-dir=\S+\s+|--work-tree=\S+\s+)*"
    r"(?P<sub>commit|push|pull|fetch|checkout|switch|branch|merge|rebase|reset|revert|cherry-pick|"
    r"tag|stash|add|rm|mv|restore|clean|remote|init|clone|am|apply)\b",
    re.IGNORECASE,
)
_GIT_CONFIG_MUTATION_RE = re.compile(
    r"(?:^|[;&|(]\s*|\bsudo\s+)git(?:\.exe)?\s+(?:-C\s+\S+\s+|-c\s+\S+\s+)*config\s+"
    r"(?:(?:--local|--global|--system|--worktree)\s+)*(?:--add|--replace-all|--unset(?:-all)?\b|"
    r"[^\s-][^\s]*\s+[^;&|\r\n]+)",
    re.IGNORECASE,
)
_GIT_TOOL_FOR_SUBCOMMAND = {
    "commit": "git_commit", "add": "git_commit (it stages the paths you name)",
    "push": "git_push", "pull": "git_pull", "fetch": "git_fetch",
    "checkout": "git_checkout", "switch": "git_checkout", "branch": "git_branch",
    "init": "git_init", "remote": "git_publish",
    "merge": "git_merge",  # Lote 89 — `branch -d/-D` still routes to git_branch
    # (the hint tool that exists, not necessarily the delete one); a human
    # deleting via the shell should use git_delete_branch or the panel.
}


def git_mutation_routed_to_tools(command: str) -> Optional[dict]:
    """Route Git mutations to dedicated tools in Ask/Automatic mode.

    Full access executes the selected shell command instead of imposing a
    different tool. The same preference already governs the git_* tools.
    `git status`/`log`/`diff`/`show`/`rev-parse` in bash are harmless and
    stay allowed, so a script that merely inspects a repo keeps working."""
    from src.tool_capabilities import tool_approval_mode

    if tool_approval_mode() == "full":
        return None
    text = command or ""
    m = _GIT_MUTATION_RE.search(text)
    if not m and _GIT_CONFIG_MUTATION_RE.search(text):
        return {
            "error": ("bash: mutating `git config` is not run from the shell here -- use the relevant "
                      "git_* tool so repository policy and Source control remain authoritative."),
            "exit_code": 2,
            "use_instead": "git_publish",
            "git_subcommand": "config",
        }
    if not m:
        return None
    sub = m.group("sub").lower()
    tool = _GIT_TOOL_FOR_SUBCOMMAND.get(sub)
    if not tool:
        # No git_* tool does this (`clone`, `apply`, `stash`, `tag`, `clean`...):
        # refusing it left the agent with no way at all to, say, clone the
        # repository a task names. It runs like any other shell command, under
        # the same approval gate as the rest of bash.
        return None
    hint = f"use the {tool} tool"
    return {
        "error": (f"bash: `git {sub}` is not run from the shell here -- {hint}. The git_* tools "
                  "respect the user's repository policy (separate branch / commits / push) and their "
                  "work shows in the Source control panel; a shell git command would bypass both."),
        "exit_code": 2,
        "use_instead": tool.split(" ")[0] if tool else None,
        "git_subcommand": sub,
    }


#: A bash command whose FIRST word starts a Windows shell. Only at the start
#: of the command or of a `;`/`&&`/`||`/pipe segment, so `command -v powershell`,
#: `grep powershell x.md` and a filename containing the word never match.
_WINDOWS_SHELL_FROM_BASH_RE = re.compile(
    r"(?:^|[;&|]\s*|\$\(\s*|`)\s*(?:[\w./\\:-]*/)?"
    r"(?P<exe>powershell|pwsh|cmd)(?:\.exe)?\s+(?P<rest>-|/|\S)",
    re.I,
)


def windows_shell_routed_to_powershell(command: str) -> Optional[dict]:
    """A `bash` command that launches PowerShell or cmd is refused with the
    `powershell` tool to use instead (None for anything else).

    Seen live on 14-09-2026: with the `powershell` tool right there in the
    same schema list, the model still wrote
    `powershell -NoProfile -ExecutionPolicy Bypass -File "…\\install.bat"`
    inside `bash` — two quoting layers deep, and PowerShell then refused the
    `.bat` because `-File` wants a `.ps1`, which came back as a bare
    `exit 127`. Nothing in that output says "you are holding it wrong".
    Routing costs one round and says exactly what to do; the alternative is
    the model guessing at quotes.

    Only on Windows: on a POSIX box `pwsh` in a script is a legitimate thing
    to run and there is no better tool to send it to."""
    if not IS_WINDOWS:
        return None
    text = str(command or "")
    m = _WINDOWS_SHELL_FROM_BASH_RE.search(text)
    if not m:
        return None
    exe = m.group("exe").lower()
    return {
        "error": (
            f"bash: `{exe}` is not launched from the shell here — use the `powershell` tool, "
            "which runs the script natively on this host with no second layer of quoting. "
            "Put the script in its `script` argument exactly as you would type it in a "
            "PowerShell window. To run a `.bat`/`.cmd` use `& cmd.exe /c \"thing.bat\"` "
            "(PowerShell's `-File` only accepts `.ps1`)."
        ),
        "exit_code": 2,
        "use_instead": "powershell",
    }


def _mark_sandbox_skip(result: dict, skip: str) -> dict:
    """`sandbox_skipped` on a host result that the sandbox (auto mode) chose
    not to take — so a receipt never shows a host run as if the sandbox had
    been off. No-op when the sandbox simply was off (`skip` empty)."""
    if skip and isinstance(result, dict):
        result.setdefault("sandbox_skipped", skip)
        result.update(sandbox_exec.host_policy_metadata(skip))
    return result


def _shell_preflight(content: str, shell: str):
    """Wrong-directory preflight (src/command_preflight.py, setting
    `shell_preflight_enabled`). Returns ``(command, note, refusal)``: the
    command to run (rewritten to start in the right folder when exactly one
    folder has the file it needs), a one-line note for the tool output, and a
    ready tool result when several folders match and nothing may run."""
    try:
        from src import command_preflight
        from src.tool_execution import agent_cwd
        res = command_preflight.apply(str(content or ""), agent_cwd(), shell)
    except Exception:  # noqa: BLE001 - the preflight must never block a command
        return content, "", None
    if res.action == "refuse":
        return content, "", command_preflight.refusal(res)
    if res.action == "rewrite":
        return res.command, res.note, None
    return content, "", None


def _python_preflight(content: str):
    """Same wrong-directory preflight for the ``python`` tool's ``-c`` source
    (subprocess / os.system / runpy.run_path launches). Returns
    ``(code, note, refusal)``."""
    try:
        from src import command_preflight
        from src.tool_execution import agent_cwd
        res = command_preflight.apply_python(str(content or ""), agent_cwd())
    except Exception:  # noqa: BLE001 - the preflight must never block a command
        return content, "", None
    if res.action == "refuse":
        return content, "", command_preflight.refusal(res)
    if res.action == "rewrite":
        return res.command, res.note, None
    return content, "", None


def _with_preflight_note(result, note: str):
    if note:
        from src import command_preflight
        return command_preflight.add_note(result, note)
    return result


class BashTool:
    async def execute(self, content: str, ctx: dict) -> dict:
        # `raw: true` in a JSON-object call opts this one call out of
        # command_output_filters compression (src/settings.py's
        # `command_output_compression`) — the in-prompt copy is shown
        # untouched, though the full output is still persisted/offloaded as
        # always. Captured here (before `content` is reduced to the bare
        # command string) and tagged onto the result so
        # `format_tool_result` (src/tool_execution.py) can see it.
        _raw_flag = False
        if isinstance(content, dict):
            _raw_flag = bool(content.get("raw"))
            content = str(content.get("command") or content.get("cmd") or content.get("code") or "")
        _pf_shell = "powershell" if (IS_WINDOWS and not find_bash()) else "bash"
        content, _pf_note, _pf_refusal = _shell_preflight(content, _pf_shell)
        if _pf_refusal is not None:
            return _pf_refusal
        result = _with_preflight_note(await self._execute_inner(content, ctx), _pf_note)
        if _raw_flag and isinstance(result, dict):
            result["_raw_requested"] = True
        return result

    async def _execute_inner(self, content: str, ctx: dict) -> dict:
        from src.tool_execution import agent_cwd, _truncate
        progress_cb = ctx.get("progress_cb")
        _subproc_env = ctx.get("subproc_env")
        session_id = ctx.get("session_id")
        # The sandbox, when it is on. `run` returns None while the setting is
        # off, and this line is then the only trace of it: the path below is
        # byte-for-byte what it was. When it IS on and the container cannot
        # start, `run` returns a refusal rather than None — so there is no
        # arrangement of failures that puts the command back on the host.
        # Ask/Automatic keep the dedicated Git workflow. Full access honours
        # the selected shell, including Git writes, without compulsory routing.
        routed = git_mutation_routed_to_tools(content)
        if routed is not None:
            return routed
        # Same idea, the Windows half: `powershell …` / `cmd …` typed into
        # Git Bash is a quoting trap with a dedicated tool one call away.
        routed = windows_shell_routed_to_powershell(content)
        if routed is not None:
            return routed
        sandboxed = await sandbox_exec.run("bash", content, ctx)
        if sandboxed is not None:
            if isinstance(sandboxed, dict):
                sandboxed.setdefault(
                    "execution_target",
                    _execution_target(sandboxed=True, cwd=agent_cwd(), shell="bash"),
                )
            return sandboxed
        # `auto` mode handed this call to the host: say so on the result
        # (empty when the sandbox is simply off).
        _skip = sandbox_exec.consume_skip_reason()
        return _mark_sandbox_skip(
            await self._on_host(content, progress_cb, _subproc_env, session_id,
                                caller=_caller_from(ctx, session_id)), _skip)

    async def _on_host(self, content: str, progress_cb, _subproc_env, session_id, *, caller: Any = None) -> dict:
        """The host path — byte-for-byte what `execute` ran before the
        sandbox existed (Git Bash on Windows, tmux or /bin/sh elsewhere)."""
        from src.tool_execution import agent_cwd, _truncate
        launcher = foreground_server_launch(content)
        if launcher:
            return _blocked_server_result(launcher, "bash")
        if IS_WINDOWS and not find_bash():
            # No Git Bash: run the same command through PowerShell rather than
            # telling the model the shell does not exist.
            return await PowerShellTool().execute(
                content,
                {"progress_cb": progress_cb, "subproc_env": _subproc_env, "session_id": session_id},
            )
        started_at = time.time()
        # tmux is a POSIX persistence path. A stray MSYS/Cygwin tmux.exe on
        # native Windows must not bypass the Git Bash launcher below: the tmux
        # setup hard-codes /bin/bash and cannot safely consume a native cwd.
        if session_id and not IS_WINDOWS and shutil.which("tmux"):
            _target = _execution_target(sandboxed=False, cwd=agent_cwd(), shell="/bin/bash (tmux)")
            _tmux_idle_s = _idle_for_command(content, "bash")
            stdout, stderr, rc, timed_out = await _run_tmux_bash(
                content,
                session_id=str(session_id),
                cwd=agent_cwd(),
                env=_subproc_env,
                timeout=DEFAULT_BASH_TIMEOUT,
                progress_cb=progress_cb,
                idle_timeout=_tmux_idle_s,
            )
            if timed_out == "idle":
                return {
                    **_idle_result("bash", _tmux_idle_s, stdout, stderr),
                    "tmux_session": _tmux_session_name(str(session_id)),
                    "execution_target": _target,
                }
            if timed_out:
                return {
                    "error": f"bash: timed out after {DEFAULT_BASH_TIMEOUT}s — sent Ctrl-C to tmux session",
                    "exit_code": 124,
                    "timed_out": True,
                    "stdout": _truncate(stdout, MAX_OUTPUT_CHARS),
                    "stderr": _truncate(stderr, MAX_OUTPUT_CHARS),
                    "tmux_session": _tmux_session_name(str(session_id)),
                    "execution_target": _target,
                }
            output = stdout.rstrip()
            err = stderr.rstrip()
            if err:
                output = (output + "\nSTDERR: " + err).strip() if output else "STDERR: " + err
            _record_cycle("bash", started_at)
            return {
                "output": _truncate(output, MAX_OUTPUT_CHARS) or "(no output)",
                "exit_code": rc or 0,
                "tmux_session": _tmux_session_name(str(session_id)),
                "execution_target": _target,
            }

        _shell_name = find_bash() if IS_WINDOWS else "/bin/sh"
        _target = _execution_target(sandboxed=False, cwd=agent_cwd(), shell=_shell_name or "")
        from src import process_survivors
        caller = caller if caller is not None else _caller_from(None, session_id)
        scope = process_survivors.CommandScope.create()
        try:
            proc = await _create_bash_subprocess(
                content,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_subproc_env,
                cwd=agent_cwd(),
                **scope.spawn_kwargs(),
            )
        except RuntimeError as e:
            scope.close()
            return {"error": f"bash: {e}", "exit_code": 1, "execution_target": _target}
        try:
            scope.attach_and_resume(proc)
        except RuntimeError as e:
            return {"error": f"bash: {e}", "exit_code": 1, "execution_target": _target}
        idle_s = _idle_for_command(content, "bash")
        stdout, stderr, rc, timed_out, kept = await _run_scoped(
            proc, scope, content, caller,
            timeout=DEFAULT_BASH_TIMEOUT,
            progress_cb=progress_cb,
            idle_timeout=idle_s,
        )
        if timed_out == "idle":
            return _with_survivors({**_idle_result("bash", idle_s, stdout, stderr), "execution_target": _target}, kept)
        if timed_out:
            return _with_survivors({"error": f"bash: timed out after {DEFAULT_BASH_TIMEOUT}s — process killed", "exit_code": 124, "timed_out": True, "stdout": _truncate(stdout, MAX_OUTPUT_CHARS), "stderr": _truncate(stderr, MAX_OUTPUT_CHARS), "execution_target": _target}, kept)
        output = stdout.rstrip()
        err = stderr.rstrip()
        if err:
            output = (output + "\nSTDERR: " + err).strip() if output else "STDERR: " + err
        output = _truncate(output, MAX_OUTPUT_CHARS)
        _record_cycle("bash", started_at)
        return _with_survivors({"output": output or "(no output)", "exit_code": rc or 0, "execution_target": _target}, kept)

class PythonTool:
    async def execute(self, content: str, ctx: dict) -> dict:
        from src.tool_execution import agent_cwd, _truncate
        if isinstance(content, dict):
            content = str(
                content.get("code")
                or content.get("content")
                or content.get("script")
                or content.get("source")
                or ""
            )
        content, _pf_note, _pf_refusal = _python_preflight(content)
        if _pf_refusal is not None:
            return _pf_refusal
        progress_cb = ctx.get("progress_cb")
        _subproc_env = ctx.get("subproc_env")
        sandboxed = await sandbox_exec.run("python", content, ctx)
        if sandboxed is not None:
            if isinstance(sandboxed, dict):
                sandboxed.setdefault(
                    "execution_target",
                    _execution_target(sandboxed=True, cwd=agent_cwd(), shell=sys.executable or "python"),
                )
            return _with_preflight_note(sandboxed, _pf_note)
        _skip = sandbox_exec.consume_skip_reason()
        started_at = time.time()
        # The interpreter is the PROJECT's, not ours: a `.venv`/`venv` in the
        # workspace first, then whatever `python` the host resolves once our
        # own virtualenv is scrubbed from the environment, and only then the
        # interpreter Faustus itself runs on. Until 14-09-2026 this was
        # `sys.executable` with our own environment: a project's `.venv`
        # packages were invisible to the `python` tool, so "verify it" could
        # only fail on imports the project had actually installed.
        _env = native_host_environment(_subproc_env)
        _python = project_python(agent_cwd(), _env)
        _target = _execution_target(sandboxed=False, cwd=agent_cwd(), shell=_python)
        # No `-I`: isolated mode hides user site-packages and the workspace
        # on sys.path, so `import jsonschema` failed here while the same
        # interpreter's `python -m pytest` (no -I) passed. The environment is
        # already scrubbed of Faustus's PYTHONPATH by native_host_environment.
        from src import process_survivors
        scope = process_survivors.CommandScope.create()
        proc = await create_subprocess_exec_hidden(
            _python, "-c", content,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_env,
            cwd=agent_cwd(),
            **scope.spawn_kwargs(),
        )
        try:
            scope.attach_and_resume(proc)
        except RuntimeError as e:
            return _with_preflight_note(_mark_sandbox_skip(
                {"error": f"python: {e}", "exit_code": 1, "execution_target": _target}, _skip), _pf_note)
        idle_s = _idle_for_command(content, "python")
        stdout, stderr, rc, timed_out, kept = await _run_scoped(
            proc, scope, content, _caller_from(ctx),
            timeout=DEFAULT_PYTHON_TIMEOUT,
            progress_cb=progress_cb,
            idle_timeout=idle_s,
        )
        if timed_out == "idle":
            return _with_preflight_note(
                _mark_sandbox_skip(_with_survivors({**_idle_result("python", idle_s, stdout, stderr), "execution_target": _target}, kept), _skip),
                _pf_note,
            )
        if timed_out:
            return _with_preflight_note(
                _mark_sandbox_skip(_with_survivors({"error": f"python: timed out after {DEFAULT_PYTHON_TIMEOUT}s — process killed", "exit_code": 124, "timed_out": True, "stdout": _truncate(stdout, MAX_OUTPUT_CHARS), "stderr": _truncate(stderr, MAX_OUTPUT_CHARS), "execution_target": _target}, kept), _skip),
                _pf_note,
            )
        output = stdout.rstrip()
        err = stderr.rstrip()
        if err:
            output = (output + "\nSTDERR: " + err).strip() if output else "STDERR: " + err
        output = _truncate(output, MAX_OUTPUT_CHARS)
        _record_cycle("python", started_at)
        return _with_preflight_note(
            _mark_sandbox_skip(_with_survivors({"output": output or "(no output)", "exit_code": rc or 0, "execution_target": _target}, kept), _skip),
            _pf_note,
        )


def project_python(cwd: str, env: Optional[Mapping[str, str]] = None) -> str:
    """The interpreter the `python` tool should run in `cwd`.

    Order: a virtualenv inside the workspace (`.venv`, `venv`, `env`, `.env`
    — the names projects actually use), then `FAUSTUS_PROJECT_PYTHON` when it
    names an interpreter, then the `python`/`python3` the
    host's PATH resolves with Faustus's venv already scrubbed, then the
    interpreter Faustus runs on. The last is a floor, not a preference: it
    is the one interpreter guaranteed to exist."""
    for name in (".venv", "venv", "env", ".env"):
        base = os.path.join(cwd or "", name)
        for rel in (("Scripts", "python.exe"), ("bin", "python"), ("bin", "python3")):
            cand = os.path.join(base, *rel)
            if os.path.isfile(cand):
                return cand
    # An interpreter named for projects without a venv of their own
    # (`FAUSTUS_PROJECT_PYTHON`): the scripted evaluation runs its tasks'
    # tests with the interpreter that has pytest, and a machine whose PATH
    # python is not the one its projects use can say which one is.
    override = str(((env if env is not None else os.environ) or {}).get("FAUSTUS_PROJECT_PYTHON") or "").strip()
    if override and os.path.isfile(override):
        return override
    path = (env or {}).get("PATH") if env else None
    for exe in ("python", "python3"):
        found = shutil.which(exe, path=path) if path else shutil.which(exe)
        if found and not _is_windows_python_stub(found):
            return found
    return sys.executable or "python"


def _is_windows_python_stub(path: str) -> bool:
    """The Microsoft Store `python.exe` alias under WindowsApps opens the
    Store instead of running — never an interpreter to hand a project."""
    return IS_WINDOWS and "windowsapps" in os.path.normcase(path)


# ---------------------------------------------------------------------------
# powershell — the Windows host's own shell (14-09-2026)
# ---------------------------------------------------------------------------

DEFAULT_POWERSHELL_TIMEOUT = 60 * 60


def find_powershell() -> Optional[str]:
    """`pwsh` (PowerShell 7) first, then Windows PowerShell 5.1; None when
    the host has neither (a POSIX box without pwsh)."""
    for exe in ("pwsh", "powershell"):
        found = shutil.which(exe)
        if found:
            return found
    return None


class PowerShellTool:
    """Run a PowerShell script on the host. Exists because the `bash` tool on
    Windows is Git Bash: right for POSIX one-liners, wrong for `.bat`
    launchers, `winget`, `Start-Process`, registry/WMI queries and paths with
    backslashes — everything the model was reaching for with `powershell
    -Command "..."` inside bash, quoting it twice and failing (seen live
    14-09-2026). Same guards as bash: git mutations go through git_* tools,
    foreground servers are refused, idle/hard timeouts, tree kill."""

    async def execute(self, content: str, ctx: dict) -> dict:
        refusal = sandbox_exec.refuse_host_only_tool("powershell")
        if refusal is not None:
            return refusal
        # See BashTool.execute: same `raw: true` opt-out of output compression.
        _raw_flag = False
        if isinstance(content, dict):
            _raw_flag = bool(content.get("raw"))
            content = str(content.get("script") or content.get("command") or content.get("code") or "")
        content, _pf_note, _pf_refusal = _shell_preflight(content, "powershell")
        if _pf_refusal is not None:
            return _pf_refusal
        result = _with_preflight_note(await self._execute_inner(content, ctx), _pf_note)
        if _raw_flag and isinstance(result, dict):
            result["_raw_requested"] = True
        return result

    async def _execute_inner(self, content: str, ctx: dict) -> dict:
        from src.tool_execution import agent_cwd, _truncate
        script = str(content or "")
        if not script.strip():
            return {"error": "powershell: empty script", "exit_code": 1}
        exe = find_powershell()
        if not exe:
            return {"error": ("powershell: no PowerShell on this host (neither `pwsh` nor "
                              "`powershell` on PATH). Use the `bash` tool here."),
                    "exit_code": 1}
        routed = git_mutation_routed_to_tools(script)
        if routed is not None:
            routed["error"] = routed["error"].replace("bash:", "powershell:", 1)
            return routed
        launcher = foreground_server_launch(script)
        if launcher:
            return _blocked_server_result(launcher, "powershell")
        progress_cb = ctx.get("progress_cb")
        env = native_host_environment(ctx.get("subproc_env"))
        cwd = agent_cwd()
        _target = _execution_target(sandboxed=False, cwd=cwd, shell=exe)
        started_at = time.time()
        # `-Command -` reads the script from stdin: no quoting layer, no
        # command-line length limit, `$`/quotes/backticks arrive untouched.
        # The `$ErrorActionPreference`/exit wrapper makes a failing native
        # command or a thrown error surface as a non-zero exit code, which a
        # bare `-Command` does not guarantee.
        wrapped = (
            "$ErrorActionPreference = 'Continue'\n"
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
            "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
            + script + "\n"
            "if ($LASTEXITCODE -is [int] -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        )
        try:
            proc = await create_subprocess_exec_hidden(
                exe, "-NoProfile", "-NonInteractive", "-NoLogo", "-ExecutionPolicy", "Bypass",
                "-Command", "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=cwd,
            )
        except OSError as e:
            return {"error": f"powershell: could not start {exe}: {e}", "exit_code": 1,
                    "execution_target": _target}
        try:
            proc.stdin.write(wrapped.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        except Exception as e:  # noqa: BLE001 - the process may have died at once
            logger.debug("powershell stdin write failed: %s", e)
        idle_s = _idle_for_command(script, "powershell")
        stdout, stderr, rc, timed_out = await _run_subprocess_streaming(
            proc, timeout=DEFAULT_POWERSHELL_TIMEOUT, progress_cb=progress_cb, idle_timeout=idle_s,
        )
        if timed_out == "idle":
            return {**_idle_result("powershell", idle_s, stdout, stderr), "execution_target": _target}
        if timed_out:
            return {"error": f"powershell: timed out after {DEFAULT_POWERSHELL_TIMEOUT}s — process killed",
                    "exit_code": 124, "timed_out": True, "stdout": _truncate(stdout, MAX_OUTPUT_CHARS),
                    "stderr": _truncate(stderr, MAX_OUTPUT_CHARS), "execution_target": _target}
        output = stdout.rstrip()
        err = stderr.rstrip()
        if err:
            output = (output + "\nSTDERR: " + err).strip() if output else "STDERR: " + err
        _record_cycle("powershell", started_at)
        return {"output": _truncate(output, MAX_OUTPUT_CHARS) or "(no output)",
                "exit_code": rc or 0, "execution_target": _target}
