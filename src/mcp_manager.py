"""
mcp_manager.py

Manages connections to MCP (Model Context Protocol) tool servers.
Each server exposes tools that are made available to the agent loop.
"""

import ast
import contextvars
import inspect
import json
import logging
import math
import os
import re
import stat
import asyncio
import time
import httpx
from copy import deepcopy
from collections import Counter, deque
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Callable, Deque, Dict, List, Optional, Set, TextIO, Tuple
from src.database import McpServer, SessionLocal
from src import safe_mode
from src import browser_lanes

from src.native_env import (
    PROFILE_MCP,
    STRUCTURAL_NAMES,
    profile_environment,
    scrub_private,
)
from src.runtime_paths import get_app_root
from src.tool_capabilities import (
    BROWSER_CODE_EXECUTION_TOOLS,
    BROWSER_MCP_PREFIX,
    BROWSER_MCP_SERVER_ID,
    DEVTOOLS_MCP_SERVER_ID,
)

from src.mcp_family import FAMILY_LABEL

logger = logging.getLogger(__name__)

try:  # pragma: no cover - constants always import in the app
    from src.constants import DATA_DIR as _DEFAULT_DATA_DIR
except Exception:  # noqa: BLE001 - standalone use (tests, tooling)
    _DEFAULT_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# Module-level so tests can point the stderr logs somewhere disposable (the
# pattern src/command_guard.py already uses).
DATA_DIR = _DEFAULT_DATA_DIR

# Fallback bound for one MCP tool call. A server whose child process died mid-call
# never answers; without a bound the agent turn hangs forever instead of taking
# the reconnect path below. Generous: Playwright's own navigation timeout is
# 60 s and long pages / slow sites need headroom.
MCP_CALL_TIMEOUT_S = float(os.environ.get("ODYSSEUS_MCP_CALL_TIMEOUT", "180") or 180)


def _tool_timeout_s(tool: Optional[Dict]) -> Optional[float]:
    """Use the catalog's seconds contract, never guess from tool arguments.

    An explicitly configured process limit remains a ceiling. The ordinary
    180-second fallback only applies when no valid catalog hint is present.
    """
    tool = tool or {}
    hint = tool.get("x-timeout-s")
    if hint is None:
        schema = tool.get("input_schema")
        hint = schema.get("x-timeout-s") if isinstance(schema, dict) else None
    if isinstance(hint, bool) or not isinstance(hint, (int, float)):
        return None
    try:
        hint = float(hint)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(hint) or hint <= 0:
        return None
    try:
        timedelta(seconds=hint)
    except OverflowError:
        return None  # cannot be represented by the SDK's timedelta contract
    if os.environ.get("ODYSSEUS_MCP_CALL_TIMEOUT", "").strip():
        return min(float(hint), MCP_CALL_TIMEOUT_S)
    return float(hint)

# How long disconnect waits for the owner task to tear a server down.
_MCP_CLOSE_TIMEOUT_S = 15.0
#: Second, longer attempt at a local server that timed out when Faustus started.
_RELAY_STARTUP_RETRIES = 8
_RELAY_STARTUP_RETRY_S = 10.0
_STARTUP_RETRY_TIMEOUT_S = 60.0

# Browser tool results that carry the page's accessibility snapshot. Their
# text is bounded by the `browser_snapshot_max_chars` setting (issue: a full
# tree is ~24k tokens on a big page, which drowns a 9B model).
_BROWSER_SNAPSHOT_TOOLS = frozenset({
    "browser_snapshot",
    "browser_navigate",
    "browser_navigate_back",
    "browser_click",
    "browser_type",
    "browser_fill_form",
    "browser_select_option",
    "browser_press_key",
    "browser_hover",
    "browser_drag",
    "browser_drop",
    "browser_wait_for",
})
_BROWSER_SNAPSHOT_DEFAULT_MAX = 12000
_BROWSER_SNAPSHOT_MIN_MAX = 500


def truncate_browser_snapshot(text: str, max_chars: int) -> str:
    """Cut a snapshot-bearing result to `max_chars` at a line boundary.

    Keeps the leading lines (the `### Page` URL/title header comes first in
    Playwright's output) and appends a note telling the model how to get the
    part it needs without re-requesting the whole tree.
    """
    if not isinstance(text, str):
        return text
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = _BROWSER_SNAPSHOT_DEFAULT_MAX
    limit = max(_BROWSER_SNAPSHOT_MIN_MAX, limit)
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = head.rfind("\n")
    if cut > limit // 2:
        head = head[:cut]
    head = head.rstrip()
    return (
        f"{head}\n\n(snapshot truncated to {limit} chars — use page_find to search the "
        "whole page, or browser_snapshot with a narrower scope)"
    )


def _browser_bool_setting(key: str) -> bool:
    try:
        from src.settings import get_setting
        return bool(get_setting(key, False))
    except Exception:
        return False


def _browser_snapshot_budget() -> int:
    try:
        from src.settings import get_setting
        value = get_setting("browser_snapshot_max_chars", _BROWSER_SNAPSHOT_DEFAULT_MAX)
        return int(value) if value is not None else _BROWSER_SNAPSHOT_DEFAULT_MAX
    except Exception:
        return _BROWSER_SNAPSHOT_DEFAULT_MAX


def builtin_browser_policy_disabled() -> Set[str]:
    """Bare browser tool names withheld by the operator's settings.

    Two sources: the admin "browser off" toggle (server id `builtin_browser`
    or the `mcp__builtin_browser__*` wildcard in `disabled_tools`, which the
    qualified-name gates would otherwise never match) and the code-execution
    opt-in (`browser_allow_code_execution`, default off). The same set drives
    what is OFFERED (schemas, prompt text) and what is EXECUTABLE (call_tool),
    so a withheld tool is never advertised and then refused.
    """
    try:
        from src.settings import get_setting
    except Exception:  # pragma: no cover - settings backend unavailable
        return set()
    denied: Set[str] = set()
    try:
        disabled = get_setting("disabled_tools", []) or []
    except Exception:
        disabled = []
    names = {str(n) for n in disabled} if isinstance(disabled, (list, tuple, set, frozenset)) else set()
    if BROWSER_MCP_SERVER_ID in names or (BROWSER_MCP_PREFIX + "*") in names:
        denied.add("*")
    for name in names:
        if name.startswith(BROWSER_MCP_PREFIX):
            denied.add(name[len(BROWSER_MCP_PREFIX):])
    try:
        allow_code = bool(get_setting("browser_allow_code_execution", False))
    except Exception:
        allow_code = False
    if not allow_code:
        denied |= set(BROWSER_CODE_EXECUTION_TOOLS)
    return denied


def _browser_tool_denied(tool_name: str, denied: Set[str]) -> bool:
    return "*" in denied or tool_name in denied


def _is_browser_connection(server_id: str) -> bool:
    """True for the single shared browser server id (`BROWSER_MCP_SERVER_ID`)
    AND for any WEB-03 per-session browser connection
    `src.builtin_mcp.connect_session_browser`/`session_browser_server_id`
    registers (`f"{BROWSER_MCP_SERVER_ID}:<hash>:<hash>"`) — so the admin's
    browser policy (the off switch, the code-execution opt-in) and the
    snapshot-size budget govern every browser connection this manager holds,
    not only the one literal shared id. `ensure_builtin_browser_current`
    (which restarts the SHARED connection specifically) is deliberately NOT
    gated by this — a session-scoped call must never restart another
    session's or the shared browser's process."""
    return server_id == BROWSER_MCP_SERVER_ID or _is_chat_browser(server_id)


def _is_chat_browser(server_id: str) -> bool:
    """A browser that belongs to one chat. It comes and goes with its turns,
    and what it offers is in no listing: not in the prompt, the schemas or the
    tool index, which only have the shared browser's."""
    return server_id.startswith(BROWSER_MCP_SERVER_ID + ":")


@contextmanager
def _suppress_all():
    """Swallow teardown errors (never a cancellation) on best-effort paths."""
    try:
        yield
    except asyncio.CancelledError:
        raise
    except BaseException:  # noqa: BLE001 - teardown is best effort
        pass

def _format_mcp_connection_error(name: str, command: str = "", args: Optional[List[str]] = None,
                                 error: Exception = None, stderr_tail: str = "") -> str:
    """Return a user-actionable MCP connection error message.

    `stderr_tail` is the last few lines the server printed before it died
    (FAUSTUS). Without it the packaged Windows build has no console, so a server
    that cannot start prints `node: not found` into the void and the UI shows a
    generic transport error — the app's worst debugging experience, and the
    reason is sitting right there in the child's stderr.
    """
    args = args or []
    raw_error = str(error) if error else "Unknown error"
    command_line = " ".join([command or "", *args]).strip()
    lower_command = command_line.lower()

    if "@playwright/mcp" in lower_command:
        message = (
            f"{raw_error}\n\n"
            "Browser MCP could not start. On fresh installs, cache the Playwright MCP package once before connecting:\n\n"
            "npx -y @playwright/mcp@latest --version\n\n"
            "Then restart Faustus and reconnect the Browser MCP server."
        )
    else:
        message = raw_error

    tail = (stderr_tail or "").strip()
    if tail:
        message = f"{message}\n\nLast output from the server:\n{tail}"
    return message


# ── Per-server stderr capture (FAUSTUS) ───────────────────────────────────
#
# `stdio_client(server_params)` with no `errlog` lets the SDK default it to
# `sys.stderr`. In the packaged Windows build there is no console attached, so
# everything the child says is discarded. Each server gets its own file instead.

# Bytes kept per server. Enough to hold a Node stack trace and the lines around
# it; small enough that a server in a crash loop cannot fill the disk.
MCP_STDERR_MAX_BYTES = 256 * 1024
# Lines of that file quoted back in a failed connect's error message.
MCP_STDERR_TAIL_LINES = 12
MCP_STDERR_TAIL_CHARS = 2000

_SAFE_SERVER_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def mcp_log_dir() -> str:
    return os.path.join(DATA_DIR, "mcp_logs")


def stderr_log_path(server_id: str) -> str:
    """`DATA_DIR/mcp_logs/<server>.stderr.log`.

    The id is sanitised because it reaches a filename: ids are generated by the
    app today, but `..`/separators in one would put a log outside DATA_DIR.
    """
    safe = _SAFE_SERVER_ID_RE.sub("_", str(server_id or "server")).strip("._-") or "server"
    return os.path.join(mcp_log_dir(), f"{safe[:80]}.stderr.log")


def _trim_stderr_log(path: str, max_bytes: Optional[int] = None) -> None:
    """Cap the log, dropping from the FRONT at a line boundary.

    Truncating from the end would throw away the crash and keep the boot banner,
    which is exactly backwards: the useful line is always the last one.

    `max_bytes` defaults to the module constant read AT CALL TIME, not bound
    into the signature: a default argument evaluated at import makes the cap
    look configurable while ignoring anything that changes it.
    """
    if max_bytes is None:
        max_bytes = MCP_STDERR_MAX_BYTES
    try:
        if os.path.getsize(path) <= max_bytes:
            return
        with open(path, "rb") as fh:
            fh.seek(-max_bytes, os.SEEK_END)
            data = fh.read()
        cut = data.find(b"\n")
        if 0 <= cut < len(data) - 1:
            data = data[cut + 1:]
        tmp = path + ".trim"
        with open(tmp, "wb") as fh:
            fh.write(b"[... earlier output dropped ...]\n")
            fh.write(data)
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug("could not trim MCP stderr log %s: %s", path, exc)


def open_stderr_log(server_id: str) -> Optional[TextIO]:
    """An append handle for this server's stderr log, or None. Never raises.

    A log that cannot be opened must not stop a server from connecting — the
    capture is a debugging aid, not a precondition — so every failure returns
    None and `stdio_client` keeps the SDK default.
    """
    path = stderr_log_path(server_id)
    try:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        try:
            # The logs sit inside DATA_DIR and hold whatever a third-party
            # server chose to print, which may include a token it echoed back.
            # Nothing the app serves should be able to read them.
            os.chmod(directory, stat.S_IRWXU)
        except OSError:
            pass
        _trim_stderr_log(path)
        handle = open(path, "a", encoding="utf-8", errors="replace")
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        return handle
    except OSError as exc:
        logger.debug("could not open MCP stderr log for %s: %s", server_id, exc)
        return None
    except Exception as exc:  # noqa: BLE001 - a log is never worth a connection
        logger.debug("could not open MCP stderr log for %s: %s", server_id, exc)
        return None


def read_stderr_tail(server_id: str, lines: int = MCP_STDERR_TAIL_LINES) -> str:
    """The last few lines this server printed, for the error the UI shows."""
    path = stderr_log_path(server_id)
    try:
        with open(path, "rb") as fh:
            try:
                fh.seek(-MCP_STDERR_MAX_BYTES, os.SEEK_END)
            except OSError:
                fh.seek(0)
            raw = fh.read()
    except OSError:
        return ""
    except Exception:  # noqa: BLE001
        return ""
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n").strip()
    if not text:
        return ""
    tail = "\n".join(text.split("\n")[-max(1, int(lines)):]).strip()
    if len(tail) > MCP_STDERR_TAIL_CHARS:
        tail = "…" + tail[-MCP_STDERR_TAIL_CHARS:]
    return tail


# ── Child environment (FAUSTUS) ───────────────────────────────────────────
#
# `env={**os.environ, **env}` handed a third-party MCP subprocess every provider
# API key in the process and the internal loopback token — the one 26.5 found is
# privileged enough to reach /api/storage/*. A server needs a PATH to be found,
# a HOME to write its cache, and its own declared variables. It does not need
# the keys to somebody else's model provider.
#
# The base set is the SDK's own DEFAULT_INHERITED_ENV_VARS plus what a Windows
# child needs before CreateProcess will do anything at all. Every name here is
# structural (where things live, what locale to speak); none of them is a
# credential.
# SEC-1 (B-008): the list now lives in src/native_env.py, next to the other
# profiles, so "what may a foreign child see" is answered in one place. It is
# also slightly wider than the list it replaces — CA bundles and proxy
# variables — because an MCP server behind a corporate proxy could not reach
# anything, and that failure looked like a broken server rather than a missing
# variable.
_MINIMAL_ENV_KEYS: Tuple[str, ...] = STRUCTURAL_NAMES


def minimal_env(declared: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The structural variables plus this server's OWN declared env, nothing else."""
    out = {
        key: value
        for key, value in profile_environment(PROFILE_MCP).items()
        # An exported shell function; the SDK skips these too.
        if not str(value).startswith("()")
    }
    for key, value in (declared or {}).items():
        if key is None:
            continue
        out[str(key)] = "" if value is None else str(value)
    return out


def server_inherits_env(srv: Any) -> bool:
    """Read a DB row's `inherit_env`, defaulting to True.

    True is the compatible answer for every shape the value can arrive in: the
    column missing (an old DB whose migration has not run), the value NULL (a
    row written before the column existed), or an object that does not carry the
    attribute at all. Nothing already working may lose its environment because a
    read went sideways.
    """
    try:
        value = getattr(srv, "inherit_env", None)
    except Exception:  # noqa: BLE001 - a detached/odd ORM object
        return True
    if value is None:
        return True
    return bool(value)


def server_declared_permissions(srv: Any) -> Optional[Dict[str, bool]]:
    """Read a DB row's `declared_permissions` (SEC-08 / TOOL-04), or ``None``
    when nothing has been declared for it yet — a server configured before
    the column existed, or one no install/update flow has run through
    :func:`src.extension_manifest.record_install_or_update` for. Never
    raises: a detached ORM object or malformed JSON reads the same as
    "nothing declared"."""
    try:
        raw = getattr(srv, "declared_permissions", None)
    except Exception:  # noqa: BLE001 - a detached/odd ORM object
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    from src.extension_manifest import PERMISSION_KEYS
    return {k: bool(data.get(k)) for k in PERMISSION_KEYS}


def _server_declared_network_explicitly_false(srv: Any) -> bool:
    """True only when this row's raw `declared_permissions` JSON has a
    `"network"` key whose value is the JSON literal `false`.

    Deliberately does NOT go through `server_declared_permissions` above:
    that helper coerces every `PERMISSION_KEYS` entry with `bool(...)`,
    which makes an ABSENT key read identically to an explicitly-declared
    `false` one (`bool(None) == False`). The read-only-MCP-tool gate
    carve-out in `src/tool_capabilities.py` requires the admin to have
    actually stated "no network" for this server -- "nothing declared" must
    stay gated, not silently pass. Never raises: any malformed input reads
    as "not explicitly false" (i.e. stays gated)."""
    try:
        raw = getattr(srv, "declared_permissions", None)
    except Exception:  # noqa: BLE001 - a detached/odd ORM object
        return False
    if not raw:
        return False
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return data.get("network") is False


def server_network_declared_false(server_id: str) -> bool:
    """Cheap, indexed-by-primary-key lookup: has ``server_id`` explicitly
    declared ``network: false``?

    This is the ONLY database access the read-only-MCP-tool gate carve-out
    (`src/tool_capabilities.py`) performs, and only for a tool that has
    already passed its (in-memory, no-DB) annotation and transport checks.
    Never raises into the caller -- a missing server, a closed DB, or any
    other failure reads as False (stays gated), exactly like every other
    helper in this "declared permissions" family."""
    if not server_id:
        return False
    try:
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if srv is None:
                return False
            return _server_declared_network_explicitly_false(srv)
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - DB unavailable must never break the gate
        return False


def new_server_inherits_env() -> bool:
    """What a server added RIGHT NOW should get. Driven by `agent_mcp_min_env`."""
    try:
        from src.settings import get_setting
        return not bool(get_setting("agent_mcp_min_env", True))
    except Exception:  # noqa: BLE001 - settings backend unavailable
        return False


#: An absolute path of Windows (``C:\\tools\\server.exe``), which no other system can start.
_WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]")


def build_server_env(declared: Optional[Dict[str, str]], inherit_env: bool) -> Optional[Dict[str, str]]:
    """The env handed to `StdioServerParameters`.

    `inherit_env=True` is what every server configured before this change keeps,
    byte for byte: the full process environment with the server's own values on
    top, and `None` (which makes the SDK build its own safe default) when the
    server declares nothing. `False` is the minimal set.
    """
    declared = {str(k): ("" if v is None else str(v)) for k, v in (declared or {}).items()}
    if inherit_env:
        # SEC-1 (B-008): inheritance stays for every server configured before
        # the minimal mode existed — nothing already working may change — but
        # Faustus's own internal token is not part of the deal. It is a key to
        # this application's privileged routes, not an environment variable a
        # third-party server has any use for.
        return scrub_private({**os.environ, **declared}) if declared else None
    return minimal_env(declared)


# Caps for rendering untrusted MCP tool schemas into the agent prompt (issue #2660).
# MCP servers are third-party/user-added, so field names and parameter counts are
# untrusted input — bound them so an odd or hostile schema cannot distort the prompt.
_MCP_PARAM_MAX = 12   # max params rendered per tool
_MCP_TOKEN_MAX = 40   # max chars per rendered name / type token
_MCP_HINT_MAX = 300   # total-length backstop for the whole hint


def _sanitize_schema_token(value: Any, limit: int = _MCP_TOKEN_MAX) -> str:
    """Make an untrusted JSON-Schema token safe to splice into the prompt.

    Replaces control chars / newlines with a space, collapses whitespace, and
    length-caps the result, so a weird field name or type cannot inject newlines
    or run on. Normal short identifiers pass through unchanged.
    """
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


_SCHEMA_VALUE_KEYS = frozenset({"enum", "const", "default", "examples", "required"})


def llm_safe_tool_schema(schema: Any) -> Any:
    """A tool's JSON Schema in the 2020-12 form model servers validate.

    A server that builds its schemas from tuples (`z.tuple` and friends)
    publishes the draft-07 array form `items: [a, b]`; a strict endpoint
    rejects the whole request over it ("is not of type 'object', 'boolean'"),
    so one such tool made every turn fail. The array becomes `prefixItems`;
    `additionalItems` becomes `items`. Anything else is returned untouched."""
    if isinstance(schema, list):
        return [llm_safe_tool_schema(child) for child in schema]
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SCHEMA_VALUE_KEYS:
            out[key] = value
        elif key == "properties" and isinstance(value, dict):
            out[key] = {name: llm_safe_tool_schema(child) for name, child in value.items()}
        elif key == "items" and isinstance(value, list):
            out.setdefault("prefixItems", [llm_safe_tool_schema(child) for child in value])
        elif key == "additionalItems" and isinstance(schema.get("items"), list):
            if isinstance(value, (dict, bool)):
                out["items"] = llm_safe_tool_schema(value)
        else:
            out[key] = llm_safe_tool_schema(value)
    return out


_NULL_TYPE = {"type": "null"}


#: The conversation whose turn is making the calls. One connector answers many of them, and a family app keeps what each one
#: does apart: a proposal takes the writes of the conversation that opened it, and what a conversation did is undone as one.
_CONVERSATION: contextvars.ContextVar[str] = contextvars.ContextVar("mcp_conversation", default="")


@contextmanager
def calls_of(conversation: Any):
    """The calls made inside belong to this conversation."""
    token = _CONVERSATION.set(str(conversation or ""))
    try:
        yield
    finally:
        _CONVERSATION.reset(token)


def _takes_meta(session: Any) -> bool:
    try:
        return "meta" in inspect.signature(session.call_tool).parameters
    except (TypeError, ValueError):
        return False


#: The largest integer a script holds exactly: a schema generator writes it as the bound of every number that has none.
_NO_BOUND = 9007199254740991


def _says_nothing(key: str, value: Any) -> bool:
    """Whether a keyword only repeats what is so without it: the dialect, names that are text, any extra field, no bound."""
    return (key == "$schema" or (key == "propertyNames" and value == {"type": "string"})
            or (key == "additionalProperties" and (value is True or value == {}))
            or (key in ("maximum", "minimum") and value in (_NO_BOUND, -_NO_BOUND)))


def offered_tool_schema(schema: Any, *, _names: bool = False) -> Any:
    """The schema as the model reads it, without what says nothing to it.

    Servers that generate their schemas repeat every parameter name as a
    `title`, and write an optional one as "this type or null, null by default".
    Leaving it out means the same as sending null there, so the plain type says
    all a caller needs. On a real catalogue of 6,000 tools that was one token
    in seven, and over a third of the heaviest definitions. The definition kept
    for the server is not touched. A choice among constants is written as the
    list of its values. `_names`: the keys of `schema` are names of
    parameters or definitions (a parameter may be called "title")."""
    if isinstance(schema, list):
        return [offered_tool_schema(child) for child in schema]
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    for key, value in schema.items():
        if not _names and (key == "title" and isinstance(value, str) or _says_nothing(key, value)):
            continue
        if not _names and key in _SCHEMA_VALUE_KEYS:
            out[key] = value
        else:
            out[key] = offered_tool_schema(
                value, _names=not _names and key in ("properties", "$defs", "definitions", "patternProperties"))
    if _names:
        return out
    options = out.get("anyOf")
    if isinstance(options, list) and len(options) > 1 and all(
            isinstance(option, dict) and set(option) == {"type", "const"} and option["type"] == options[0]["type"] for option in options):
        out = {**{k: v for k, v in out.items() if k != "anyOf"}, "type": options[0]["type"], "enum": [option["const"] for option in options]}
        options = None
    if "default" in out and out["default"] is None and isinstance(options, list) and _NULL_TYPE in options:
        left = [option for option in options if option != _NULL_TYPE]
        rest = {k: v for k, v in out.items() if k not in ("anyOf", "default")}
        if len(left) == 1 and isinstance(left[0], dict) and "$ref" not in left[0] and not set(left[0]) & set(rest):
            return {**left[0], **rest}
        if len(left) > 1:
            return {**rest, "anyOf": left}
    return out


_SAFE_SCHEMA_CACHE: Dict[int, Tuple[Any, Any]] = {}
_SAFE_SCHEMA_CACHE_MAX = 20000


def _safe_schema_cached(schema: Any) -> Any:
    """The schema a turn is sent (`llm_safe_tool_schema`, then
    `offered_tool_schema`), memoised per schema object.

    A turn asks for the schemas of every connected tool, thousands of them
    once the family apps are connected, and the walk used to run again on each
    ask inside the event loop. A tool's schema object is replaced, not edited,
    when its server is rediscovered, so the object identity is the key; the
    entry keeps the object alive so the identity cannot be reused.
    """
    if not isinstance(schema, dict):
        return offered_tool_schema(llm_safe_tool_schema(schema))
    hit = _SAFE_SCHEMA_CACHE.get(id(schema))
    if hit is not None and hit[0] is schema:
        return hit[1]
    safe = offered_tool_schema(llm_safe_tool_schema(schema))
    if len(_SAFE_SCHEMA_CACHE) >= _SAFE_SCHEMA_CACHE_MAX:
        _SAFE_SCHEMA_CACHE.clear()
    _SAFE_SCHEMA_CACHE[id(schema)] = (schema, safe)
    return safe


def _format_mcp_params(input_schema: Any) -> str:
    """Render an MCP tool's JSON-Schema inputs as a compact prompt hint.

    Without this the agent only sees a tool's name + description and has to
    guess its arguments (issue #2509). Produces e.g.
    ` Args (JSON): {"path": string (required), "limit": integer}` — names,
    coarse types, and required-ness, kept short so it stays prompt-friendly.
    Returns "" when there are no parameters.

    MCP servers are third-party, so names/types are sanitized and the parameter
    count + total length are capped (issue #2660); normal schemas are unaffected.
    """
    if not isinstance(input_schema, dict):
        return ""
    props = input_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return ""
    required = set(input_schema.get("required") or [])
    parts = []
    for pname, pinfo in list(props.items())[:_MCP_PARAM_MAX]:
        pinfo = pinfo if isinstance(pinfo, dict) else {}
        ptype = pinfo.get("type") or "any"
        if isinstance(ptype, list):
            ptype = "|".join(str(x) for x in ptype)
        tag = f'"{_sanitize_schema_token(pname)}": {_sanitize_schema_token(ptype)}'
        if pname in required:
            tag += " (required)"
        parts.append(tag)
    extra = len(props) - len(parts)
    if extra > 0:
        parts.append(f"…+{extra} more")
    hint = " Args (JSON): {" + ", ".join(parts) + "}"
    if len(hint) > _MCP_HINT_MAX:
        hint = hint[:_MCP_HINT_MAX - 1].rstrip() + "…"
    return hint


# Tool-name prefixes that denote a read-only/inspection operation. Used to
# classify MCP tools for plan mode when the server provides no readOnlyHint.
# These are PREFIXES, not whole words (matched via str.startswith below), so a
# stem like "summar" intentionally covers "summarise"/"summarize"/"summary".
_MCP_READONLY_VERBS = (
    "list", "get", "read", "search", "fetch", "query", "find", "describe",
    "show", "view", "lookup", "count", "status", "info", "inspect", "summar",
)


_APP_CLOSED_RE = re.compile(
    r"\"code\"\s*:\s*\"(?:not_running|app-closed|app_closed)\"|is not running, so its data is unreachable",
    re.I)


def _app_closed_result(result: Any) -> bool:
    """A family app's MCP tool answered that the app itself is closed."""
    if not isinstance(result, dict):
        return False
    text = " ".join(str(result.get(key) or "") for key in ("output", "error", "stderr", "stdout", "content"))
    return bool(_APP_CLOSED_RE.search(text))


#: How a bridge written before the shared one says its app is closed:
#: "hermes_unavailable: start Hermes's Hoard ...", "code": "coase_unavailable".
_UNAVAILABLE_RE = re.compile(r"(?:^|[\s\"'])([a-z][a-z0-9-]*)_unavailable\b")
_NOT_RUNNING_RE = re.compile(r"\b[\w'\u2019]+ Hoard is not running\b")


def _says_own_app_closed(result: Any, *names: str) -> bool:
    """An error that names this very app as unavailable. A tool may fail with
    `voice_unavailable` for reasons of its own; that is not the app."""
    from src.mcp_family import _app_key

    if not isinstance(result, dict) or not result.get("exit_code"):
        return False
    text = " ".join(str(result.get(key) or "") for key in ("error", "stderr", "stdout"))[:4000]
    own = {key for key in (_app_key(name) for name in names) if len(key) > 2}
    said = {_app_key(slug) for slug in _UNAVAILABLE_RE.findall(text)}
    return bool(_NOT_RUNNING_RE.search(text)) or any(slug.startswith(key) for slug in said for key in own)


_UNKNOWN_TOOL_RE = re.compile(r"unknown tool|tool not found|no such tool|tool '?[\w.-]+'? (?:is )?not found", re.I)


# jsonschema renders unexpected property names with repr(), joined by ", ".
_ARGUMENT_REPR = r"""(?:'(?:[^'\\\r\n]|\\[^\r\n])*'|"(?:[^"\\\r\n]|\\[^\r\n])*")"""
_EXTRA_ARGUMENTS_RE = re.compile(
    r"^Input validation error:\s*Additional properties are not allowed "
    rf"\((?P<fields>{_ARGUMENT_REPR}(?:, {_ARGUMENT_REPR})*) (?:was|were) unexpected\)\s*$",
    re.IGNORECASE,
)


def _is_extra_property_rejection(message: str, arguments: Dict) -> bool:
    match = _EXTRA_ARGUMENTS_RE.fullmatch(message)
    if not match:
        return False
    try:
        reported = set(ast.literal_eval(f"({match['fields']},)"))
    except (SyntaxError, ValueError):
        return False

    # The SDK omits the path. Match literal keys anywhere in the submitted
    # arguments, but require a single location for at least one reported key.
    counts = Counter()
    pending = [arguments]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            counts.update(reported.intersection(value))
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return 1 in counts.values()


def _sent_argument(field: Any, arguments: Dict) -> bool:
    if isinstance(field, str):
        if field in arguments:
            return True
        path = field.split(".")
    elif isinstance(field, (list, tuple)):
        path = field
    else:
        return False

    current: Any = arguments
    if len(path) > 1 and path[0] == "arguments":
        path = path[1:]
    if not path:
        return False
    for part in path:
        if isinstance(current, dict) and isinstance(part, str) and part in current:
            current = current[part]
        elif isinstance(current, list) and (type(part) is int or (isinstance(part, str) and part.isascii()
                                                                  and part.isdecimal() and len(part) <= 9)):
            index = int(part)
            if not 0 <= index < len(current):
                return False
            current = current[index]
        else:
            return False
    return True


#: Codes with which a server says that it did not do what it was asked: the call was wrong, or what it names is not there or
#: has changed. A code for a failure half way ("failed", "timeout", "tool_error") is not one of them.
_REFUSAL_CODES = frozenset({
    "invalid", "invalid_arguments", "unknown_argument", "unknown_field", "schema.unknown_field", "validation_error", "not_found",
    "conflict", "stale", "ambiguous", "confirm_required", "forbidden", "unsupported", "proposals_unsupported", "too_large",
    "not_configured", "not_running"})
#: What the protocol's own servers answer when the arguments do not fit the tool, before running it.
_REFUSED_ARGUMENTS_RE = re.compile(r"^\s*(?:MCP error -3260[12]\b|Input validation error\b|Unknown tool\b|Error executing tool \S+: \d+ validation errors? for )", re.I)


def refusal_of(answer: str) -> str:
    """The code with which a server turned a call down without doing it, or empty when its answer does not say so."""
    if _REFUSED_ARGUMENTS_RE.match(answer or ""):
        return "invalid_arguments"
    try:
        said = json.loads(answer)
    except (TypeError, ValueError, RecursionError):
        return ""
    if not isinstance(said, dict) or said.get("outcome_unknown") or said.get("partial"):
        return ""
    inner = said.get("error")
    code = said.get("code") or (inner.get("code") if isinstance(inner, dict) else "")
    return code if isinstance(code, str) and code in _REFUSAL_CODES else ""


def _is_unknown_argument_rejection(result: Dict, arguments: Dict) -> bool:
    """Only explicit names of inputs the server saw, never generic failures."""
    if not result.get("exit_code") or result.get("outcome_unknown") or result.get("effect_not_dispatched"):
        return False
    payload = result.get("structured_content")
    if not isinstance(payload, dict):
        message = result.get("stderr") or ""
        if not isinstance(message, str):
            return False
        try:
            payload = json.loads(message)
        except (ValueError, RecursionError):
            return _is_extra_property_rejection(message, arguments)
    if not isinstance(payload, dict) or payload.get("outcome_unknown"):
        return False

    code = payload.get("code")
    if code in ("unknown_argument", "unknown_field", "schema.unknown_field"):
        return _sent_argument(payload.get("field"), arguments)
    issues = payload.get("issues")
    return code == "invalid_arguments" and isinstance(issues, list) and any(
        isinstance(issue, dict) and issue.get("type") in ("extra_forbidden", "value_error.extra")
        and _sent_argument(issue.get("loc"), arguments)
        for issue in issues
    )


def _body_reports_error(output: str) -> bool:
    """True when a result that the server did not flag as an error is a JSON
    object whose top-level `error` is set (and `ok` is not true). Bridges that
    proxy an HTTP API often answer a failed call like that; counting it as a
    success hides the failure from the harness, the run log and exports."""
    text = (output or "").strip()
    if len(text) > 20000 or not (text.startswith("{") and text.endswith("}")) or '"error"' not in text:
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("ok") is True:
        return False
    err = data.get("error")
    return bool(err) and isinstance(err, (str, dict))


def mcp_tool_is_readonly(tool: Dict) -> bool:
    """Classify an MCP tool as safe (non-mutating) for plan mode.

    Prefer the server's own annotations (readOnlyHint / destructiveHint). When
    absent, fall back to a tool-name verb heuristic, and FAIL CLOSED (treat as
    write) for anything that doesn't clearly read — plan mode must not run a
    write tool just because its intent is ambiguous.
    """
    ann = tool.get("annotations")
    # annotations may be a dict or a pydantic model
    read_hint = None
    destructive = None
    if ann is not None:
        if isinstance(ann, dict):
            read_hint = ann.get("readOnlyHint")
            destructive = ann.get("destructiveHint")
        else:
            read_hint = getattr(ann, "readOnlyHint", None)
            destructive = getattr(ann, "destructiveHint", None)
    if read_hint is True:
        return True
    if read_hint is False or destructive is True:
        return False
    # No usable hint — heuristic on the tool name's leading verb.
    name = (tool.get("name") or "").lower()
    return name.startswith(_MCP_READONLY_VERBS)


def _uncertain_mcp_call_result(qualified_name: str, exc: Exception) -> Dict:
    """A dispatched MCP write may have committed before its reply was lost."""
    return {
        "status": "outcome_unknown",
        "outcome_unknown": True,
        "exit_code": 1,
        "error": (
            f"MCP response lost for {qualified_name} ({type(exc).__name__}). "
            "The action may already have happened. Do not repeat this write. "
            "Read the current state with a read-only tool first; if it cannot "
            "be verified, tell the user the outcome is uncertain."
        ),
        "reconcile_action": "read_current_state_before_retry",
    }


_SDK_SESSION_FILE = "mcp/shared/session.py"


def _raised_by_request_write(exc: BaseException) -> bool:
    """True only if the traceback shows `exc` came out of the SDK's request write.

    `BaseSession.send_request` does two things that can raise the same anyio
    errors: ``await self._write_stream.send(...)`` (the request leaves) and
    ``await response_stream_reader.receive()`` (the reply arrives). Only the
    first proves nothing was sent, so the frame of `send_request` must be
    stopped on the line that writes to `_write_stream`. Anything else (another
    SDK version, a wrapper, an unknown phase) is not proof.
    """
    import linecache

    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_name == "send_request" and code.co_filename.replace("\\", "/").endswith(_SDK_SESSION_FILE):
            line = linecache.getline(code.co_filename, tb.tb_lineno)
            return "_write_stream.send(" in line
        tb = tb.tb_next
    return False


def _request_never_sent(exc: BaseException) -> bool:
    """True when the failure proves the request never left this process.

    anyio raises ``ClosedResourceError`` when the session's write stream was
    already closed on our side (the transport ended: the subprocess exited, its
    pipes were torn down) and ``BrokenResourceError`` when the reader is gone.
    The type alone does not say WHEN it happened, so it only counts when the
    traceback shows it was raised by the request write itself
    (`_raised_by_request_write`). A connection lost while waiting for the reply
    stays "outcome unknown".
    """
    try:
        import anyio
    except Exception:  # pragma: no cover - anyio ships with the mcp SDK
        return False
    seen = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (anyio.ClosedResourceError, anyio.BrokenResourceError)):
            return _raised_by_request_write(cur)
        group = getattr(cur, "exceptions", None)
        if isinstance(group, (list, tuple)) and len(group) == 1:
            cur = group[0]
            continue
        return False
    return False


def mcp_session_closed(exc: BaseException) -> bool:
    """Recognize the SDK's closed-session errors without matching tool failures."""
    from mcp.shared.exceptions import McpError
    from mcp.types import CONNECTION_CLOSED

    return isinstance(exc, McpError) and (
        (exc.error.code == CONNECTION_CLOSED and exc.error.message == "Connection closed")
        or (exc.error.code == 32600 and exc.error.message == "Session terminated")
    )


def _session_rejected(exc: BaseException) -> bool:
    """The server answered "Session terminated" (HTTP 404 for an unknown session id, as after its restart).
    Streamable HTTP servers reject such a request before running it, so it is safe to replay once."""
    try:
        from mcp.shared.exceptions import McpError
    except Exception:  # pragma: no cover - the mcp SDK is a dependency
        return False
    seen = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, McpError):
            return cur.error.code == 32600 and cur.error.message == "Session terminated"
        group = getattr(cur, "exceptions", None)
        cur = group[0] if isinstance(group, (list, tuple)) and len(group) == 1 else None
    return False


def _remote_transport_failed(exc: BaseException) -> bool:
    """Recognize transport loss without treating a tool error as disconnect."""
    import anyio

    if isinstance(exc, (ConnectionError, asyncio.TimeoutError, httpx.TransportError, anyio.ClosedResourceError, anyio.BrokenResourceError)):
        return True
    if mcp_session_closed(exc):
        return True
    group = getattr(exc, "exceptions", None)
    return bool(isinstance(group, (tuple, list)) and group and all(_remote_transport_failed(item) for item in group))


# ── TOOL-05: elicitation, sampling and resources under limits ──────────────
#
# The MCP spec lets a SERVER call back into the client for three things: ask
# the model to sample text, ask the user a question, or read the client's
# declared filesystem roots. `mcp.ClientSession`'s own default for all three
# (when no callback is supplied — which is what every `ClientSession(...)`
# call in this file did before this) is `ErrorData("... not supported")`
# (mcp/client/session.py) — safe, but it also means Faustus had never
# actually negotiated any of them. The callbacks below are not "turn
# everything on"; each is metered the same way a tool call already is:
#
# * Sampling burns a PER-SERVER, per-window quota (`_SamplingQuota`) that a
#   busy server cannot inflate by being busy, and — the concrete acceptance
#   case — one server's remaining budget can never lend to another's: the
#   quota is keyed by `server_id` alone, so nothing here has a notion of a
#   shared or global allowance to reuse. Faustus has no per-connection
#   owner/turn/model context reachable from inside an MCP callback yet, so an
#   in-quota request is still refused, but for a distinct, auditable reason
#   ("metered, not yet wired to a model") instead of the SDK's generic
#   "not supported" — a real completion path can replace only that one
#   `return` later without touching the quota bookkeeping.
# * Elicitation is real: it opens a question through `question_store` — the
#   one authority this repo already has for a pending question (AskUserTool,
#   src/agent_tools/interaction_tools.py); TOOL-05 adds no second store — with
#   a hard timeout and a per-server outstanding-request cap, so a broken or
#   hostile server cannot pile up unanswered questions.
# * `list_roots_callback` returns the bound workspace as one advisory root
#   and nothing else: it orients the server, and grants nothing — every tool
#   call the server goes on to make is still checked by the same sandbox as
#   before (src/tool_execution.py), which this module does not touch.

#: Sampling: N calls per server per rolling window, unless the setting below
#: overrides it. Small on purpose — sampling is not yet connected to a real
#: model, so this bounds log noise and quota bookkeeping, not spend.
_SAMPLING_MAX_CALLS_DEFAULT = 20
_SAMPLING_WINDOW_S_DEFAULT = 600.0
#: Elicitation: how long a server's question may stay unanswered, how many a
#: single server may have open at once, and the largest prompt forwarded to
#: the user — all three cap what an MCP server can make Faustus's own
#: question queue do.
_ELICIT_TIMEOUT_S_DEFAULT = 180.0
_ELICIT_POLL_INTERVAL_S = 1.0
_ELICIT_MAX_OUTSTANDING_PER_SERVER = 3
_ELICIT_MAX_MESSAGE_CHARS = 4000


def _mcp_setting(key: str, default: Any) -> Any:
    try:
        from src.settings import get_setting
        return get_setting(key, default)
    except Exception:  # noqa: BLE001 - a setting read never breaks a connection
        return default


class _SamplingQuota:
    """A rolling per-server allowance, never shared across servers: `consume`
    for one `server_id` can only ever spend that server's own count, which is
    what stops one destination's authorization from paying for another's
    sampling requests (TOOL-05 acceptance)."""

    def __init__(self) -> None:
        self._calls: Dict[str, Deque[float]] = {}

    def consume(self, server_id: str, *, max_calls: int, window_s: float) -> Optional[str]:
        """None when the call is allowed (and recorded against this server's
        own window); otherwise the reason to refuse with."""
        now = time.time()
        window = self._calls.setdefault(server_id, deque())
        while window and now - window[0] > window_s:
            window.popleft()
        if len(window) >= max_calls:
            return f"sampling quota exceeded for this server ({max_calls} calls / {window_s:g}s)"
        window.append(now)
        return None


#: Module-level: one quota table for the process, keyed by server_id — a
#: fresh `McpManager()` (tests construct one per case) still shares it, which
#: is correct: the resource being metered is "how often has THIS server_id
#: asked", not "how many McpManager instances exist".
_sampling_quota = _SamplingQuota()
#: server_id -> count of elicitation questions currently open for it.
_elicit_outstanding: Dict[str, int] = {}


#: TOOL-05 (Lote 63): how long a refused sampling request stays visible in
#: `question_store` as an informational notice — see `_record_sampling_refusal`.
_SAMPLING_NOTICE_TTL_S_DEFAULT = 300.0
#: Cap on the "what data it would have received" preview forwarded into the
#: notice — server-declared content is untrusted, same reasoning
#: `_sanitize_schema_token`/`_MCP_HINT_MAX` already apply to a tool schema.
_SAMPLING_PREVIEW_MAX_CHARS = 400


def _sampling_request_preview(params: Any) -> str:
    """A short, sanitized preview of what a sampling request would have sent
    to a model — the "qué datos recibirá" half of the TOOL-05 acceptance.
    Never raises: a params shape this SDK version does not carry, or a test
    double that passes `None`, reads as an empty preview rather than an
    exception on the refusal path."""
    try:
        messages = getattr(params, "messages", None) or []
        parts = []
        for message in list(messages)[:4]:
            content = getattr(message, "content", None)
            text = getattr(content, "text", None) if content is not None else None
            if text:
                parts.append(str(text))
        preview = " | ".join(parts) if parts else "(no message text)"
    except Exception:  # noqa: BLE001 - a preview is never worth failing the refusal
        preview = "(preview unavailable)"
    return _sanitize_schema_token(preview, limit=_SAMPLING_PREVIEW_MAX_CHARS)


def _record_sampling_refusal(server_id: str, params: Any, reason: str) -> None:
    """TOOL-05: a refused sampling request becomes a VISIBLE, auditable
    `question_store` entry — "qué servicio pregunta y qué datos recibirá" —
    instead of only a log line nobody sees.

    Fire-and-forget, unlike `make_elicitation_callback`'s real round trip:
    this never awaits an answer and never blocks the refusal itself, so a
    server that keeps asking gets refused just as fast as before this
    existed; the notice is purely informational (`allow_free_text=False`,
    one "Dismiss" option) and expires on its own after
    `mcp_sampling_notice_ttl_s`. Keyed by `session_id=f"mcp:{server_id}"` —
    the SAME per-server isolation `_SamplingQuota`/`make_elicitation_callback`
    already use — so recording one server's refusal can never read as, or be
    confused with, another server's own notice (the "no reuse of another
    destination's authorization" half of the acceptance). A logging failure
    here must never turn an already-decided refusal into an exception."""
    try:
        from src import question_store
        preview = _sampling_request_preview(params)
        message = (
            f"MCP server {server_id!r} asked to sample the model and was refused ({reason}). "
            f"Data it would have received: {preview}"
        )[:_ELICIT_MAX_MESSAGE_CHARS]
        ttl_s = float(_mcp_setting("mcp_sampling_notice_ttl_s", _SAMPLING_NOTICE_TTL_S_DEFAULT)
                      or _SAMPLING_NOTICE_TTL_S_DEFAULT)
        question_store.open_question(
            message, session_id=f"mcp:{server_id}", owner="",
            options=[{"label": "Dismiss", "value": "dismiss"}],
            allow_free_text=False, ttl_seconds=max(1, int(ttl_s)), supersede_open=False,
        )
    except Exception as e:  # noqa: BLE001 - never let bookkeeping break a refusal
        logger.debug("[mcp:%s] could not record sampling refusal as a question: %s", server_id, e)


def make_sampling_callback(server_id: str) -> Callable[[Any, Any], Any]:
    """TOOL-05 sampling callback: metered, and refused in-quota with a
    distinct reason (see module docstring above) until a real model path is
    wired to it. Every refusal is also recorded via
    `_record_sampling_refusal` (TOOL-05, lote 63)."""

    async def _sampling_callback(context, params):  # noqa: ANN001 - mcp SDK types
        from mcp import types as _mcp_types
        max_calls = int(_mcp_setting("mcp_sampling_max_calls", _SAMPLING_MAX_CALLS_DEFAULT)
                        or _SAMPLING_MAX_CALLS_DEFAULT)
        window_s = float(_mcp_setting("mcp_sampling_window_s", _SAMPLING_WINDOW_S_DEFAULT)
                         or _SAMPLING_WINDOW_S_DEFAULT)
        denial = _sampling_quota.consume(server_id, max_calls=max_calls, window_s=window_s)
        if denial:
            logger.warning("[mcp:%s] sampling refused: %s", server_id, denial)
            _record_sampling_refusal(server_id, params, denial)
            return _mcp_types.ErrorData(code=_mcp_types.INVALID_REQUEST, message=denial)
        reason = "sampling is metered but not yet connected to a model for this server"
        _record_sampling_refusal(server_id, params, reason)
        return _mcp_types.ErrorData(code=_mcp_types.INVALID_REQUEST, message=reason)

    return _sampling_callback


def make_elicitation_callback(server_id: str) -> Callable[[Any, Any], Any]:
    """TOOL-05 elicitation callback: a real round trip through
    `question_store`, bounded by a per-server outstanding cap, a message size
    cap and a hard timeout — never an unbounded wait on a person who may
    never see the question."""

    async def _elicitation_callback(context, params):  # noqa: ANN001 - mcp SDK types
        from mcp import types as _mcp_types
        from src import question_store

        max_outstanding = int(_mcp_setting(
            "mcp_elicitation_max_outstanding", _ELICIT_MAX_OUTSTANDING_PER_SERVER)
            or _ELICIT_MAX_OUTSTANDING_PER_SERVER)
        if _elicit_outstanding.get(server_id, 0) >= max_outstanding:
            return _mcp_types.ErrorData(
                code=_mcp_types.INVALID_REQUEST,
                message=f"too many outstanding elicitation requests for this server (max {max_outstanding})",
            )
        message = str(getattr(params, "message", "") or "").strip()[:_ELICIT_MAX_MESSAGE_CHARS]
        if not message:
            return _mcp_types.ErrorData(code=_mcp_types.INVALID_PARAMS,
                                        message="elicitation requires a non-empty message")
        timeout_s = float(_mcp_setting("mcp_elicitation_timeout_s", _ELICIT_TIMEOUT_S_DEFAULT)
                          or _ELICIT_TIMEOUT_S_DEFAULT)
        # A synthetic, clearly-labelled session: an MCP connection is
        # process-wide, not tied to one chat turn, so there is no real chat
        # session to attach this to. `owner=""` is the same "nothing to
        # isolate" shape `question_store.get` already documents for a
        # pre-SEC-06 or no-auth row.
        session_id = f"mcp:{server_id}"
        _elicit_outstanding[server_id] = _elicit_outstanding.get(server_id, 0) + 1
        question_id = ""
        try:
            opened = question_store.open_question(
                message, session_id=session_id, owner="",
                allow_free_text=True, ttl_seconds=int(timeout_s), supersede_open=False,
            )
            question_id = opened.get("question_id", "")
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                row = question_store.get_question(question_id)
                if row is None:
                    break
                status = row.get("status")
                if status == "answered":
                    answer = row.get("answer")
                    content = answer if isinstance(answer, dict) else {"value": answer}
                    return _mcp_types.ElicitResult(action="accept", content=content)
                if status in ("cancelled", "expired"):
                    return _mcp_types.ElicitResult(action="decline")
                await asyncio.sleep(_ELICIT_POLL_INTERVAL_S)
            logger.info("[mcp:%s] elicitation %s timed out after %gs", server_id, question_id, timeout_s)
            try:
                question_store.cancel_question(question_id, reason="mcp_elicitation_timeout")
            except Exception:  # noqa: BLE001 - timeout path never raises into the server
                pass
            return _mcp_types.ElicitResult(action="cancel")
        finally:
            _elicit_outstanding[server_id] = max(0, _elicit_outstanding.get(server_id, 1) - 1)

    return _elicitation_callback


def make_list_roots_callback(server_id: str) -> Callable[[Any], Any]:
    """TOOL-05 roots callback: the bound workspace, advisory only. `roots`
    orients a server about where the user's work lives; it grants nothing —
    every tool call the server makes afterwards is still checked by
    `src.tool_execution`'s sandbox exactly as before this callback existed."""

    async def _list_roots_callback(context):  # noqa: ANN001 - mcp SDK types
        from mcp import types as _mcp_types
        try:
            from src.tool_execution import get_active_workspace
            workspace = get_active_workspace() or ""
        except Exception:  # noqa: BLE001 - no active turn, no roots to offer
            workspace = ""
        if not workspace:
            return _mcp_types.ListRootsResult(roots=[])
        try:
            uri = "file://" + os.path.abspath(workspace).replace(os.sep, "/")
            return _mcp_types.ListRootsResult(
                roots=[_mcp_types.Root(uri=uri, name=os.path.basename(workspace) or workspace)])
        except Exception:  # noqa: BLE001 - a malformed path is no roots, not a crash
            logger.debug("[mcp:%s] list_roots: could not build a root URI", server_id, exc_info=True)
            return _mcp_types.ListRootsResult(roots=[])

    return _list_roots_callback


def _make_tools_changed_handler(manager: "McpManager", server_id: str) -> Callable[[Any], Any]:
    """A19: a ClientSession `message_handler` that reacts to
    `notifications/tools/list_changed` by invalidating this server's
    cached schema and re-running bounded, paginated discovery in the
    background — the model's next call sees the new schema without
    anyone having to reconnect."""
    async def _handler(message: Any) -> None:
        try:
            import mcp.types as types
            root = getattr(message, "root", message)
            if isinstance(root, types.ToolListChangedNotification):
                manager._on_tools_list_changed(server_id)
        except Exception as e:  # noqa: BLE001 - a notification must never break the session
            logger.debug(f"MCP message handler error for {server_id}: {e}")
    return _handler


def _open_client_session(client_session_cls: Any, read_stream: Any, write_stream: Any,
                          server_id: str, manager: "McpManager" = None) -> Any:
    """`ClientSession(read_stream, write_stream, ...)` with the TOOL-05
    callbacks, falling back to the plain two-argument call when the target
    does not accept them — a test double built before those callbacks
    existed (several already exist under `tests/`, stubbing `mcp.
    ClientSession` with a plain ``lambda r, w: FakeSession()``), or a future
    SDK version that renames a parameter, must still connect exactly as it
    did before this function existed rather than raising `TypeError`.

    `manager`, when given, also wires a `message_handler` (A19) that
    invalidates and refreshes this server's cached tool schema on
    `notifications/tools/list_changed`."""
    kwargs: Dict[str, Any] = {
        "sampling_callback": make_sampling_callback(server_id),
        "elicitation_callback": make_elicitation_callback(server_id),
        "list_roots_callback": make_list_roots_callback(server_id),
    }
    if manager is not None:
        kwargs["message_handler"] = _make_tools_changed_handler(manager, server_id)
    try:
        return client_session_cls(read_stream, write_stream, **kwargs)
    except TypeError:
        try:
            return client_session_cls(
                read_stream, write_stream,
                sampling_callback=kwargs["sampling_callback"],
                elicitation_callback=kwargs["elicitation_callback"],
                list_roots_callback=kwargs["list_roots_callback"],
            )
        except TypeError:
            return client_session_cls(read_stream, write_stream)



def _quarantined_for_security(server_id: str) -> bool:
    """True while the server waits for an override of a critical pre-scan
    finding (src/extension_manifest.py). Never raises."""
    try:
        from src import extension_manifest
        return bool(extension_manifest.is_quarantined_for_security(server_id))
    except Exception:  # noqa: BLE001 - a broken manifest store never blocks a connection
        return False

async def _security_hold_still_needed(server_id: str, *, name: str, transport: str,
                                     command: Optional[str], args, env) -> bool:
    """Scan a held server's launch line and local code again, statically
    (nothing runs), before refusing to start it. The hold is lifted when the
    scan no longer finds anything critical, or finds only the critical
    findings an admin already approved; otherwise it stays. Live (01-10):
    three servers stayed held with no critical finding left (the rule had
    become more precise), and since a held server is never started, the
    scan after connecting that would have released them never ran.
    Never raises; True keeps the hold."""
    try:
        from src import extension_manifest, security_policy
        from routes.mcp.mcp_routes import scan_mcp_server_config
        scan = await asyncio.to_thread(
            scan_mcp_server_config, name=name, transport=transport,
            command=command, args=list(args or []), env=dict(env or {}),
        )
        found = scan.to_dict()
        extension_manifest.attach_security_scan(server_id, found)
        if scan.has_critical() and not extension_manifest.security_scan_already_approved(server_id, found):
            return True
        manifest = extension_manifest.approve_security_scan(server_id)
        security_policy.consent_store.grant(
            server_id, "*", security_policy.effects_for_declared_permissions(manifest.get("permissions")))
        logger.info("[mcp] %s: security hold lifted, a fresh scan finds %s", name,
                    "only approved findings" if scan.has_critical() else "nothing critical")
        return False
    except Exception as exc:  # noqa: BLE001 - when in doubt, keep the hold
        logger.warning("[mcp] %s: could not re-check its security hold: %s", name, exc)
        return True


class McpManager:
    """Manages MCP server connections and tool routing."""

    # Nothing kept and no alias until an instance says otherwise.
    _generation = 0
    _saved_tools: Dict[str, List[Dict]] = {}
    _saved_names: Dict[str, str] = {}
    _alias_cache: Optional[Tuple[Any, Any]] = None

    def __init__(self):
        # server_id -> connection state
        self._connections: Dict[str, Dict[str, Any]] = {}
        # server_id -> list of tool schemas
        self._tools: Dict[str, List[Dict]] = {}
        # server_id -> MCP ClientSession
        self._sessions: Dict[str, Any] = {}
        # server_id -> exit stack (for cleanup)
        self._stacks: Dict[str, Any] = {}
        # server_id -> background connect task (HTTP transport / OAuth)
        self._connect_tasks: Dict[str, Any] = {}
        # server_id -> (owner task, close event) for transport sessions. The task
        # that ENTERS the stdio/session contexts is the only one allowed to
        # EXIT them (anyio cancel scopes are task-bound), so each transport
        # lives in its own owner task and disconnect just asks it to leave.
        self._owner_tasks: Dict[str, Tuple[Any, Any]] = {}
        # Owners of a connect that was given up (a timeout): already asked to
        # leave, and waited for when everything is disconnected.
        self._leaving: set = set()
        # Serialises crash-reconnects per server so two concurrent failing
        # calls do not both tear the same server down.
        self._reconnect_locks: Dict[str, Any] = {}
        # Tracking updates to tools/connections for RAG indexing / prompt cache
        self._generation = 0
        # TOOL-03: recent tool-call outcomes per server — (timestamp, ok,
        # duration_seconds), bounded so a chatty server cannot grow this
        # without limit. Read by `_honest_status` to say "degraded" (still
        # connected, but recent errors or slow calls) instead of leaving a
        # struggling server looking identical to a healthy one.
        self._call_outcomes: Dict[str, Deque[Tuple[float, bool, float]]] = {}
        # TOOL-03: per-server overrides of the degradation thresholds below,
        # set via `set_degraded_threshold`. Absent for every server that
        # never called it — those keep reading the class defaults exactly as
        # before this dict existed.
        self._degraded_overrides: Dict[str, Dict[str, float]] = {}
        # A18: server_id -> the OAuthClientProvider built at connect time for
        # a Streamable HTTP server, kept around so call_tool can inspect/
        # refresh its token context directly instead of re-discovering it.
        self._oauth_providers: Dict[str, Any] = {}
        # A18 test hook: an httpx.MockTransport (or any httpx.BaseTransport)
        # to send the manual refresh-token request through instead of the
        # network. None (the default) means a real httpx.AsyncClient.
        self._oauth_http_transport: Any = None
        # A19: server_id -> background re-discovery task kicked off by
        # `notifications/tools/list_changed`. Kept only so it isn't
        # garbage-collected mid-flight; disconnect_server does not need to
        # cancel it explicitly (it checks `self._sessions.get(server_id)`
        # is still alive before touching any state).
        self._tools_refresh_tasks: Dict[str, Any] = {}
        self._argument_schema_refreshes: Dict[Tuple[str, str, int, str], asyncio.Task] = {}
        # server_id -> `serverInfo.version` seen at the last initialize, so a
        # re-discovery on the live session keys the cache the same way the
        # connect did instead of falling back to "unknown".
        self._server_versions: Dict[str, Optional[str]] = {}
        # server_id -> definitions kept from its last connection, for the
        # connectors the user configured (src/mcp_saved_tools.py). They stand
        # in for a server without a session: its tools stay in the catalogue
        # and the first call connects it.
        self._saved_tools: Dict[str, List[Dict]] = {}
        self._saved_names: Dict[str, str] = {}
        self._alias_cache: Optional[Tuple[Any, Any]] = None

    # -- the catalogue: live definitions, kept ones and aliases ---------------

    def note_saved_tools(self, server_id: str, name: str) -> bool:
        """Offer the definitions kept for a configured server that has no
        session yet. False when nothing is kept."""
        from src import mcp_saved_tools

        kept = mcp_saved_tools.load(server_id)
        tools = kept["tools"] if kept is not None else mcp_saved_tools.shipped(self._family_preset(server_id))
        if not tools:
            return False
        if self._saved_tools.get(server_id) != tools:
            self._saved_tools[server_id] = tools
            self._generation += 1
        self._saved_names[server_id] = name
        return True

    def _is_configured(self, server_id: str) -> bool:
        """Whether this is a connector the user has, switched on: a row of its
        own rather than a built-in server or a session's private browser."""
        if self.is_builtin(server_id) or _is_browser_connection(server_id):
            return False
        try:
            db = SessionLocal()
            try:
                row = db.query(McpServer.is_enabled).filter(McpServer.id == server_id).first()
                return bool(row is not None and row[0])
            finally:
                db.close()
        except Exception:  # noqa: BLE001 - no database, nothing to keep
            return False

    def drop_saved_tools(self, server_id: str) -> None:
        """The server was switched off or removed: stop offering its tools."""
        self._saved_names.pop(server_id, None)
        if self._saved_tools.pop(server_id, None) is not None:
            self._generation += 1

    def _offered(self) -> Dict[str, List[Dict]]:
        """server_id -> definitions: what the server says now, or what it said
        last while it is not connected (or answers with an empty list because
        its app is off)."""
        out = {sid: tools for sid, tools in self._tools.items()}
        for sid, tools in self._saved_tools.items():
            if not out.get(sid):
                out[sid] = tools
        return out

    def _listing(self) -> Dict[str, List[Dict]]:
        """Every name a call may use: `_offered` and the family's entries."""
        out = self._offered()
        for server_id, tool in self._catalog_tools():
            out.setdefault(server_id, []).append(tool)
        return out

    def _display_name(self, server_id: str) -> str:
        return str((self._connections.get(server_id) or {}).get("name")
                   or self._saved_names.get(server_id) or server_id)

    def alias_book(self) -> Any:
        """Which tools of a connector whose app was folded into another one
        the host's connector already offers (src/mcp_family.py)."""
        from src import mcp_family

        configured = {sid: tools for sid, tools in self._offered().items() if not self.is_builtin(sid)}
        names = {sid: self._display_name(sid) for sid in configured}
        listed = tuple((sid, id(tools), len(tools), names[sid]) for sid, tools in configured.items())
        key = (self._generation, listed)
        cached = self._alias_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        book, made_from = mcp_family.EMPTY, None
        try:
            from src import connector_sidecar, plugins

            loaded = plugins.load_plugins()
            absorbed = mcp_family.absorbed_from(loaded)
            if len(configured) > 1:
                linked = {row.get("server_id"): row.get("preset_id")
                          for row in connector_sidecar.list_connectors(redact=True)}
                presets = mcp_family.presets_for(names, linked, loaded)
                preferred = [sid for sid in linked if sid]
                # The generation also moves for what the book is not made from.
                made_from = (listed, presets, absorbed, preferred)
                if cached is not None and cached[2] is not None and cached[2] == made_from:
                    book = cached[1]
                else:
                    book = mcp_family.build(configured, names, presets, absorbed, preferred=preferred)
                    book = mcp_family.add_common(book, configured, names, presets)
        except Exception:  # noqa: BLE001 - without aliases the catalogue is only longer
            logger.warning("could not work out the aliases of folded connectors", exc_info=True)
        # The definitions stay alive with the book, so an identity is not used twice.
        self._alias_cache = (key, book, made_from, list(configured.values()))
        return book

    def app_servers(self) -> Dict[str, str]:
        """Family app (preset id) -> connector that offers its tools: its own,
        or its host's once it was folded into another app."""
        from src import connector_sidecar, mcp_family, plugins

        loaded = plugins.load_plugins()
        offered = self._offered()
        names = {sid: self._display_name(sid) for sid in offered if not self.is_builtin(sid)}
        linked = {row.get("server_id"): row.get("preset_id")
                  for row in connector_sidecar.list_connectors(redact=True)}
        book = self.alias_book()
        out: Dict[str, str] = {}
        for sid, pid in mcp_family.presets_for(names, linked, loaded).items():
            if offered.get(sid):
                out[pid] = book.host_of.get(sid, sid)
        for pid, (host, _module) in mcp_family.absorbed_from(loaded).items():
            if pid not in out and host in out:
                out[pid] = out[host]
        return out

    def resolve_tool_name(self, qualified_name: str) -> str:
        """The name a tool is offered under today, for a name that belongs to
        a connector whose app now lives in another one."""
        return self.alias_book().resolve(qualified_name)

    def _catalog_tools(self, disabled_map: Optional[Dict[str, set]] = None) -> List[Tuple[str, Dict]]:
        """(server_id, definition) of the entries that stand for a tool every
        app carries, without the apps where the user switched it off."""
        from src.mcp_family import FAMILY_SERVER

        off = disabled_map or {}
        out = []
        for name, entry in self.alias_book().common.items():
            if name in off.get(FAMILY_SERVER, ()):
                continue
            tool = entry.definition(without=[sid for sid in entry.servers.values() if name in off.get(sid, ())])
            if tool is not None:
                out.append((FAMILY_SERVER, tool))
        return out

    async def settle_folded_connectors(self) -> List[str]:
        """Close the bridges of connectors whose host offers every tool they
        have worth a process: their names keep working through the host, and
        what only they offer connects on its first call. Returns their ids."""
        from src import mcp_saved_tools

        book = self.alias_book()
        closed = []
        for server_id, host_id in book.host_of.items():
            conn = self._connections.get(server_id) or {}
            host = self._connections.get(host_id) or {}
            if conn.get("status") != "connected" or host.get("status") != "connected":
                continue
            if not book.hidden.get(server_id) or mcp_saved_tools.load(server_id) is None:
                continue
            name, count = self._display_name(server_id), len(self._tools.get(server_id) or ())
            self.note_saved_tools(server_id, name)
            await self.disconnect_server(server_id)
            self._mark_on_demand(server_id, name, count)
            closed.append(server_id)
        if closed:
            logger.info("[mcp] %d folded connectors answer through their host: %s", len(closed),
                        ", ".join(sorted(self._display_name(s) for s in closed)))
        return closed

    def _mark_on_demand(self, server_id: str, name: str, count: int, *, error: Any = None) -> None:
        self._connections[server_id] = {"status": "on_demand", "name": name, "tool_count": count,
                                        **({"error": str(error)} if error else {})}
        self._generation += 1

    @staticmethod
    def _family_preset(server_id: str) -> str:
        """The family app behind a connector ("" for any other server)."""
        try:
            from src import connector_sidecar, plugins
            pid = str((connector_sidecar.get_connector_for_server(server_id) or {}).get("preset_id") or "")
            return pid if pid and plugins.get(pid) is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    def _is_family(self, server_id: str) -> bool:
        return bool(self._family_preset(server_id))

    async def _can_wait_for_a_call(self, srv: Any) -> bool:
        """At start-up: whether this connector's kept definitions are still
        the app's and the app is closed. Connecting it then would only start a
        bridge (and with some bridges the app itself) that nobody asked for."""
        from src import connector_relay, mcp_saved_tools

        if srv.id not in self._saved_tools or srv.transport != "stdio":
            return False
        pid = self._family_preset(srv.id)
        if not pid or pid == "hoardhub":
            return False
        try:
            app = await connector_relay.describe(pid, check=True)
        except Exception:  # noqa: BLE001 - the Hub is not there yet; the connect path waits for it
            return False
        if app is None or (app.get("health") or {}).get("reachable"):
            return False
        kept = mcp_saved_tools.load(srv.id) or {}
        return bool(app.get("version")) and kept.get("app_version") == app.get("version")

    @staticmethod
    async def _family_app_closed(preset_id: str) -> bool:
        """Whether the Hub finds nothing listening where the app should be."""
        from src import connector_relay
        try:
            app = await connector_relay.describe(preset_id, check=True)
        except Exception:  # noqa: BLE001 - unknown is not closed
            return False
        return app is not None and (app.get("health") or {}).get("reachable") is False

    async def _start_closed_app(self, server_id: str, name: str) -> bool:
        """Start the family app behind a connector through the Hub."""
        from src import connector_relay, hoard_hub, plugins

        pid = str((self._connections.get(server_id) or {}).get("hub_app") or "") or self._family_preset(server_id)
        plugin = plugins.get(pid) if pid else None
        if plugin is not None and plugin.family.get("auto_start") is False:
            return False                    # it opens a device: only the person starts it
        if pid and await connector_relay.start({"preset_id": pid}):
            return True
        return bool(await asyncio.to_thread(hoard_hub.start_app_named, name))

    async def connect_server(
        self,
        server_id: str,
        name: str,
        transport: str,
        command: Optional[str] = None,
        args: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        url: Optional[str] = None,
        inherit_env: Optional[bool] = None,
        _oauth_provider: Any = None,
    ) -> bool:
        """Connect to an MCP server via stdio, SSE, or Streamable HTTP transport.

        `inherit_env` (FAUSTUS) decides what the child process gets. `None` means
        "the caller did not say", which is TODAY's behaviour — the full process
        environment — so every existing caller and every already-configured
        server is untouched. `False` hands over only the structural variables
        plus the server's own declared env.

        A server whose security pre-scan found critical issues and is waiting
        for an explicit override is not started at all: for a stdio server,
        starting it is running its code, which is what the quarantine is for.
        """
        if _quarantined_for_security(server_id) and await _security_hold_still_needed(
                server_id, name=name, transport=transport, command=command, args=args, env=env):
            self._connections[server_id] = {
                "status": "error", "name": name, "quarantined": True,
                "error": (f"{name} was not started: its security pre-scan found critical issues. "
                          "Review them in Settings > Integrations and approve with the override to start it."),
            }
            return False
        try:
            if transport == "stdio":
                from src import connector_relay
                relay = await connector_relay.for_server(server_id, command, args)
                if relay is not None:
                    res = await self._connect_relay(server_id, name, relay)
                else:
                    res = await self._connect_stdio(
                        server_id, name, command, args or [], env or {},
                        inherit_env=True if inherit_env is None else bool(inherit_env),
                    )
            elif transport == "sse":
                res = await self._connect_sse(server_id, name, url)
            elif transport == "http":
                res = await self._start_http_connect(server_id, name, url,
                    **({"_oauth_provider": _oauth_provider} if _oauth_provider is not None else {}))
            else:
                logger.error(f"Unknown MCP transport: {transport}")
                res = False
            if res:
                if server_id in self._saved_tools:
                    self._saved_names[server_id] = name
                self._listing_moved(server_id)
            return res
        except Exception as e:
            logger.error(f"Failed to connect MCP server {name} ({server_id}): {e}")
            error_message = _format_mcp_connection_error(
                name, command or "", args or [], e,
                stderr_tail=read_stderr_tail(server_id) if transport == "stdio" else "")
            self._connections[server_id] = {"status": "error", "error": error_message, "name": name}
            self._generation += 1
            # OPS-05: tell safe_mode about this outcome so a server that keeps
            # failing gets quarantined automatically — see src/safe_mode.py.
            # A family app that is closed is not a server that fails: its tools
            # stay listed and its next call opens it.
            if not (server_id in self._saved_tools and self._is_family(server_id)):
                safe_mode.record_mcp_connection(server_id, "error")
            return False

    async def _connect_relay(self, server_id: str, name: str, relay: dict) -> bool:
        from mcp.client.streamable_http import streamablehttp_client

        connected = await self._connect_remote(server_id, name, relay["url"], "http", lambda: streamablehttp_client(
            relay["url"], headers={"Authorization": "Bearer " + relay["token"]},
            sse_read_timeout=None))  # The call applies its own deadline.
        if connected:
            self._connections[server_id]["hub_app"] = relay["id"]
            from src import mcp_saved_tools
            await asyncio.to_thread(mcp_saved_tools.stamp, server_id, relay.get("version"))
        return connected

    async def _connect_stdio(self, server_id: str, name: str, command: str, args: List[str],
                             env: Dict[str, str], inherit_env: bool = True) -> bool:
        """Connect to an MCP server via stdio transport.

        The transport and session contexts are entered — and later exited — by
        a dedicated owner task. Built-ins are connected from fire-and-forget
        startup tasks and closed from the app's shutdown hook (a different
        task); exiting the stdio task group from that other task raised
        "Attempted to exit cancel scope in a different task" for every server,
        the browser included. The owner task waits on a close event instead,
        so `disconnect_server` can be called from anywhere.

        `inherit_env` defaults to True — today's behaviour — so a caller that
        does not know about it cannot accidentally starve a working server.
        The child's stderr goes to `DATA_DIR/mcp_logs/<server>.stderr.log`
        instead of a console that does not exist in the packaged build.
        """
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            from contextlib import AsyncExitStack
        except ImportError:
            logger.warning("MCP package not installed. Install with: pip install mcp")
            self._connections[server_id] = {
                "status": "error",
                "error": "mcp package not installed",
                "name": name,
            }
            safe_mode.record_mcp_connection(server_id, "error")
            return False

        # A server saved while the app lived in another folder (src/mcp_path_heal.py).
        _heal_notes: List[str] = []
        try:
            from src.mcp_path_heal import heal as _heal_paths, heal_env as _heal_env
            command, args, _heal_notes = _heal_paths(command, list(args or []))
            if env:
                env, _env_notes = _heal_env(dict(env))
                _heal_notes = list(_heal_notes) + _env_notes
            for _note in _heal_notes:
                logger.warning(f"MCP server {name} ({server_id}): {_note}")
        except Exception as _heal_exc:  # noqa: BLE001 - never block a connect on this
            logger.debug(f"mcp path heal skipped for {name}: {_heal_exc}")

        if os.name != "nt" and _WINDOWS_PATH.match(str(command or "")) and not os.path.exists(command):
            # Saved on a Windows machine: nothing here can run it, now or at the next start. That is not a failure to
            # warn about on every start; the connector stays listed and says where it belongs.
            logger.info("Connector %s belongs to a Windows machine (%s): not started here", name, command)
            self._connections[server_id] = {
                "status": "disconnected", "name": name, "reason": "other_system",
                "error": f"{name} runs {command}, which only exists on the Windows machine where it was added.",
            }
            return False

        if os.path.basename(str(command)).lower().split(".")[0] in ("node", "npx", "npm"):
            from src import node_runtime
            node_runtime.ensure_on_path()
        server_params = StdioServerParameters(
            command=command,
            args=args,
            env=build_server_env(env, inherit_env),
        )

        errlog = open_stderr_log(server_id)
        if errlog is not None:
            try:
                import datetime as _dt
                errlog.write(f"\n=== {_dt.datetime.now().isoformat(timespec='seconds')} "
                             f"starting {name} ({server_id}): "
                             f"{' '.join([command or '', *args]).strip()} "
                             f"[env: {'inherited' if inherit_env else 'minimal'}] ===\n")
                errlog.flush()
            except Exception:  # noqa: BLE001 - a header is never worth a connection
                pass

        def _close_errlog() -> None:
            if errlog is None:
                return
            try:
                errlog.flush()
                errlog.close()
            except Exception:  # noqa: BLE001
                pass

        loop = asyncio.get_running_loop()
        ready: asyncio.Future = loop.create_future()
        close_event = asyncio.Event()

        async def _owner():
            stack = AsyncExitStack()
            try:
                if errlog is not None:
                    transport = await stack.enter_async_context(stdio_client(server_params, errlog=errlog))
                else:
                    transport = await stack.enter_async_context(stdio_client(server_params))
                read_stream, write_stream = transport
                session = await stack.enter_async_context(
                    _open_client_session(ClientSession, read_stream, write_stream, server_id, manager=self))
                init_result = await session.initialize()
                tools_result = await session.list_tools()
            except BaseException as exc:  # noqa: BLE001 - report to the waiter, then bail
                try:
                    await stack.aclose()
                except BaseException as close_exc:  # noqa: BLE001
                    logger.debug(f"MCP stdio teardown after failed connect ({server_id}): {close_exc}")
                # Only after the child is gone: the fd is duped into it, and the
                # lines we want in the error message are the ones it wrote last.
                _close_errlog()
                if not ready.done():
                    ready.set_exception(exc if isinstance(exc, Exception) else RuntimeError(repr(exc)))
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return
            if not ready.done():
                ready.set_result((session, tools_result, init_result))
            try:
                await close_event.wait()
            finally:
                try:
                    await stack.aclose()
                except BaseException as close_exc:  # noqa: BLE001
                    logger.debug(f"MCP stdio teardown ({server_id}): {close_exc}")
                _close_errlog()

        def _give_up() -> None:
            close_event.set()
            self._leaving.add(task)
            task.add_done_callback(self._leaving.discard)

        task = asyncio.create_task(_owner(), name=f"mcp-stdio-{server_id}")
        try:
            session, tools_result, init_result = await ready
        except asyncio.CancelledError:
            # The caller gave up (timeout / shutdown): take the owner down with us.
            _give_up()
            task.cancel()
            raise
        except BaseException:
            close_event.set()
            with _suppress_all():
                await asyncio.wait_for(task, timeout=_MCP_CLOSE_TIMEOUT_S)
            raise

        # A19: bounded, cursor-following discovery. The owner task already
        # fetched page one to unblock `ready` fast; this continues from
        # there (via `first_result`) instead of refetching it.
        server_version = getattr(getattr(init_result, "serverInfo", None), "version", None)
        try:
            tools, discovery_truncated = await self._discover_tools_paginated(
                session, server_id, server_version, first_result=tools_result,
            )
        except BaseException as exc:
            # The owner is not registered yet: nobody else could ever release
            # it (a later connect would start a second child, and shutdown
            # would not know this one). Let it close its own transport.
            _give_up()
            if not isinstance(exc, asyncio.CancelledError):
                with _suppress_all():
                    await asyncio.wait_for(task, timeout=_MCP_CLOSE_TIMEOUT_S)
            raise

        # Extract identity hints from env vars (e.g. email address, API name)
        # so tool descriptions can distinguish between multiple instances of
        # the same MCP server (e.g. two email accounts).
        identity_hints = []
        for k, v in (env or {}).items():
            k_lower = k.lower()
            if any(x in k_lower for x in ["email_address", "account", "user", "username"]):
                identity_hints.append(v)
        identity = ", ".join(identity_hints) if identity_hints else ""

        # A stale owner for the same id (reconnect race) is asked to leave.
        stale = self._owner_tasks.pop(server_id, None)
        if stale is not None:
            stale[1].set()

        self._sessions[server_id] = session
        self._owner_tasks[server_id] = (task, close_event)
        self._tools[server_id] = tools
        self._connections[server_id] = {
            "status": "connected",
            "name": name,
            "transport": "stdio",
            "tool_count": len(tools),
            "identity": identity,
            # Which environment this child actually got, and where its output
            # went — so the UI can say so instead of the user guessing.
            "inherit_env": bool(inherit_env),
            "stderr_log": stderr_log_path(server_id) if errlog is not None else "",
            "discovery_truncated": discovery_truncated,
        }

        logger.info(f"MCP server connected: {name} ({server_id}) - {len(tools)} tools via stdio")
        return True

    def _stdio_owner_alive(self, server_id: str) -> bool:
        """False once the transport owner has finished, i.e. the session is gone."""
        entry = self._owner_tasks.get(server_id)
        if entry is None:
            return True  # legacy connection without an owner task
        task = entry[0]
        return not task.done()

    async def _connect_remote(self, server_id, name, url, transport_kind, transport_factory):
        """Keep remote SDK contexts alive and close them in their owning task."""
        from mcp import ClientSession
        from contextlib import AsyncExitStack

        ready = asyncio.get_running_loop().create_future()
        close_event = asyncio.Event()

        async def _owner():
            stack = AsyncExitStack()
            try:
                transport = await stack.enter_async_context(transport_factory())
                read_stream, write_stream, *_ = transport
                session = await stack.enter_async_context(
                    _open_client_session(ClientSession, read_stream, write_stream, server_id, manager=self))
                init_result = await session.initialize()
                version = getattr(getattr(init_result, "serverInfo", None), "version", None)
                tools, truncated = await self._discover_tools_paginated(session, server_id, version)
                if not ready.done():
                    ready.set_result((session, tools, truncated))
                await close_event.wait()
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc if isinstance(exc, Exception) else RuntimeError(repr(exc)))
                if isinstance(exc, asyncio.CancelledError):
                    raise
                logger.debug("MCP remote owner ended for %s: %s", server_id, type(exc).__name__)
            finally:
                try:
                    await stack.aclose()
                except BaseException as exc:
                    logger.debug("MCP remote teardown for %s: %s", server_id, type(exc).__name__)

        task = asyncio.create_task(_owner(), name=f"mcp-{transport_kind}-{server_id}")
        entry = (task, close_event)
        stale = self._owner_tasks.get(server_id)
        if stale is not None:
            stale[1].set()
        self._owner_tasks[server_id] = entry
        try:
            session, tools, truncated = await ready
            if self._owner_tasks.get(server_id) is not entry or close_event.is_set() or task.done():
                return False
            self._sessions[server_id] = session
            self._tools[server_id] = tools
            self._connections[server_id] = {
                "status": "connected", "name": name, "transport": transport_kind,
                "url": url, "tool_count": len(tools), "discovery_truncated": truncated,
            }
            return True
        except BaseException as exc:
            close_event.set()
            if isinstance(exc, asyncio.CancelledError):
                task.cancel()
            with _suppress_all():
                await asyncio.wait_for(asyncio.shield(asyncio.gather(task, return_exceptions=True)), timeout=_MCP_CLOSE_TIMEOUT_S)
            if self._owner_tasks.get(server_id) is entry:
                self._owner_tasks.pop(server_id, None)
            raise

    async def _connect_sse(self, server_id: str, name: str, url: str) -> bool:
        """Connect to an MCP server via SSE transport."""
        try:
            from mcp.client.sse import sse_client
            return await self._connect_remote(server_id, name, url, "sse", lambda: sse_client(url))

        except ImportError:
            logger.warning("MCP package not installed. Install with: pip install mcp")
            self._connections[server_id] = {"status": "error", "error": "mcp package not installed", "name": name}
            safe_mode.record_mcp_connection(server_id, "error")
            return False

    async def _start_http_connect(self, server_id: str, name: str, url: str, wait: float = 8.0,
                                  *, _oauth_provider: Any = None) -> bool:
        """Begin a Streamable HTTP connect in the background. Returns within
        `wait` seconds: True if it connected (cached-token path), otherwise the
        flow is awaiting browser authorization and status becomes 'needs_auth'."""
        import asyncio
        self._connections[server_id] = {"status": "connecting", "name": name, "transport": "http", "url": url}
        task = asyncio.create_task(self._connect_http(server_id, name, url,
            **({"_oauth_provider": _oauth_provider} if _oauth_provider is not None else {})))
        self._connect_tasks[server_id] = task
        done, _ = await asyncio.wait({task}, timeout=wait)
        if task in done:
            try:
                return task.result()
            except Exception as e:
                # Transport and URL stay recorded: call_tool reconnects a
                # remote server in error only when it knows how to reach it.
                self._connections[server_id] = {"status": "error", "error": str(e), "name": name,
                                                 "transport": "http", "url": url}
                safe_mode.record_mcp_connection(server_id, "error")
                return False
        # Still running → either awaiting authorization, or discovery/DCR is
        # still in flight. If _on_redirect already published needs_auth+auth_url,
        # leave it; otherwise mark needs_auth (auth_url filled in once it fires).
        from src.mcp_oauth import pop_auth_url
        cur = self._connections.get(server_id, {})
        if cur.get("status") != "needs_auth":
            auth_url = pop_auth_url(server_id)
            self._connections[server_id] = {
                "status": "needs_auth" if auth_url else "connecting", "name": name, "transport": "http",
                "url": url, "auth_url": auth_url,
            }
            if auth_url:
                safe_mode.record_mcp_connection(server_id, "needs_auth")
        return False

    async def _connect_http(self, server_id: str, name: str, url: str, *, _oauth_provider: Any = None) -> bool:
        """Connect to a Streamable HTTP MCP server (with automatic OAuth)."""
        try:
            from mcp.client.streamable_http import streamablehttp_client
            from src.mcp_oauth import build_provider, clear_auth_url

            def _on_redirect(auth_url):
                # Publish needs_auth the moment the URL is known, independent of
                # how long discovery/DCR took (may exceed the bounded start wait).
                self._connections[server_id] = {
                    "status": "needs_auth", "name": name, "transport": "http",
                    "auth_url": auth_url,
                }
                safe_mode.record_mcp_connection(server_id, "needs_auth")

            provider = _oauth_provider if _oauth_provider is not None else build_provider(server_id, url, on_redirect=_on_redirect)
            connected = await self._connect_remote(
                server_id, name, url, "http", lambda: streamablehttp_client(url, auth=provider))
            if not connected:
                return False
            # A public HTTP server may never challenge for OAuth. Only record
            # an authenticated provider for token preflight; otherwise an
            # ordinary public connection would demand reauthorization forever.
            if provider.context.current_tokens is not None:
                self._oauth_providers[server_id] = provider
            else:
                self._oauth_providers.pop(server_id, None)
            clear_auth_url(server_id)
            # Tools changed (this can complete after connect_server already
            # returned, via the background OAuth flow), so bump the generation
            # to invalidate the tool-prompt cache.
            self._generation += 1
            logger.info("MCP server connected: %s (%s) via http", name, server_id)
            return True
        except ImportError:
            logger.warning("MCP package not installed. Install with: pip install mcp")
            self._oauth_providers.pop(server_id, None)
            self._connections[server_id] = {"status": "error", "error": "mcp package not installed", "name": name}
            safe_mode.record_mcp_connection(server_id, "error")
            return False
        except Exception as e:
            logger.error(f"Failed to connect HTTP MCP server {name} ({server_id}): {e}")
            self._oauth_providers.pop(server_id, None)
            self._connections[server_id] = {"status": "error", "error": str(e), "name": name,
                                             "transport": "http", "url": url}
            safe_mode.record_mcp_connection(server_id, "error")
            return False

    async def disconnect_server(self, server_id: str):
        """Disconnect from an MCP server."""
        self._server_versions.pop(server_id, None)
        if _is_browser_connection(server_id):
            # A browser that goes away gives the Hub's site lane back at once (no-op when it held none).
            await asyncio.to_thread(browser_lanes.release, server_id)
        # Cancel any in-flight HTTP/OAuth background connect so it stops
        # publishing status for a server that may be getting deleted.
        task = self._connect_tasks.pop(server_id, None)
        if task is not None and not task.done():
            task.cancel()
        try:
            from src.mcp_oauth import clear_auth_url
            clear_auth_url(server_id)
        except Exception:
            pass

        # Transport sessions: ask the owner task to exit its contexts (same task
        # that entered them) and wait for it, from whichever task we are on.
        owner = self._owner_tasks.pop(server_id, None)
        if owner is not None:
            owner_task, close_event = owner
            close_event.set()
            if not owner_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(owner_task), timeout=_MCP_CLOSE_TIMEOUT_S)
                except asyncio.TimeoutError:
                    logger.warning(f"MCP server {server_id} did not shut down in time; cancelling")
                    owner_task.cancel()
                except asyncio.CancelledError:
                    # Cancelling a pending connect also cancels its owner; that
                    # is the owner ending, not this disconnect being cancelled.
                    me = asyncio.current_task()
                    if not owner_task.cancelled() or (me is not None and me.cancelling()):
                        raise
                except Exception as e:
                    logger.warning(f"Error closing MCP server {server_id}: {e}")
            if owner is not None and self._owner_tasks.get(server_id) is not None:
                # While the old transport was closing, a new connection for
                # the same id registered its own owner. Everything stored under
                # this id now belongs to that connection: leave it alone.
                logger.info(f"MCP server {server_id}: old transport closed; newer connection kept")
                return

        stack = self._stacks.pop(server_id, None)
        if stack:
            try:
                await stack.aclose()
            except Exception as e:
                logger.warning(f"Error closing MCP server {server_id}: {e}")

        known = server_id in self._sessions or server_id in self._tools or server_id in self._connections
        self._sessions.pop(server_id, None)
        self._tools.pop(server_id, None)
        self._connections.pop(server_id, None)
        self._oauth_providers.pop(server_id, None)
        try:
            from src import connector_skills
            connector_skills.drop(server_id)
        except Exception:  # noqa: BLE001
            pass
        if not known:
            return
        self._listing_moved(server_id)
        logger.info(f"MCP server disconnected: {server_id}")

    def _listing_moved(self, server_id: str) -> None:
        """What the servers offer has changed: whoever keeps something made
        from it makes it again. Every turn closes its chat's browser, most
        often one that was never opened, and with thousands of tools connected
        that remade the aliases, the index and the router's catalogue before
        each request: three seconds of every turn."""
        if not _is_chat_browser(server_id):
            self._generation += 1

    async def disconnect_all(self):
        """Disconnect from all MCP servers, including ones still connecting."""
        ids = list(dict.fromkeys([*self._sessions, *self._connect_tasks, *self._owner_tasks, *self._stacks]))
        for sid in ids:
            await self.disconnect_server(sid)
        if self._leaving:
            # A server that was still closing after a timed-out connect: its process must not outlive the app.
            await asyncio.wait(set(self._leaving), timeout=_MCP_CLOSE_TIMEOUT_S)
        await asyncio.to_thread(browser_lanes.release_all)       # shutdown: every browser lane goes back to the Hub


    async def connect_all_enabled(self):
        db = SessionLocal()
        try:
            servers = db.query(McpServer).filter(McpServer.is_enabled == True).all()
            for srv in servers:
                self.note_saved_tools(srv.id, srv.name)
            # A connector whose app was folded into another one that is also
            # connected needs no bridge of its own: its definitions are kept
            # and its names answer through the host.
            book = self.alias_book()
            on_demand = {sid for sid, host in book.host_of.items()
                         if book.hidden.get(sid) and any(s.id == host for s in servers)}
            for srv in servers:
                if srv.id in on_demand and srv.id not in self._connections:
                    self._mark_on_demand(srv.id, srv.name, len(self._saved_tools.get(srv.id) or ()))

            tasks = [
                asyncio.create_task(self._connect_at_startup(srv))
                for srv in servers if srv.id not in on_demand
            ]

            await asyncio.gather(*tasks)
        finally:
            db.close()


    async def _connect_at_startup(self, srv):
        """First connection of a server when Faustus starts.

        A local (stdio) server that is slow only because the machine is busy
        starting everything at once (a cold `node`, antivirus scanning the
        script) used to be given up on after 20 seconds and stay off until
        somebody noticed. It gets one more, longer attempt: the first one has
        warmed the file cache, so the second usually connects. Remote
        servers keep the single short attempt.
        """
        if await self._can_wait_for_a_call(srv):
            self._mark_on_demand(srv.id, srv.name, len(self._saved_tools.get(srv.id) or ()))
            return
        await self._connect_with_timeout(srv)
        if srv.id in self._saved_tools and self._sessions.get(srv.id) is None and self._is_family(srv.id):
            # Its app is closed, or the link to the Hub is not up: the tools
            # stay listed and the first call connects it.
            error = (self._connections.get(srv.id) or {}).get("error")
            self._mark_on_demand(srv.id, srv.name, len(self._saved_tools[srv.id]), error=error)
            return
        conn = self._connections.get(srv.id)
        if srv.transport == "stdio" and isinstance(conn, dict) and conn.get("status") == "timeout":
            logger.info("Retrying %s after a slow start (%ss)", srv.name, _STARTUP_RETRY_TIMEOUT_S)
            await self._connect_with_timeout(srv, timeout=_STARTUP_RETRY_TIMEOUT_S)
        # A Spark that restarts starts connecting before the link to the PC's
        # Hub is up again: the family connectors then fail with "relay
        # unavailable" and used to stay failed until somebody reconnected them.
        for _attempt in range(_RELAY_STARTUP_RETRIES):
            conn = self._connections.get(srv.id)
            if not (isinstance(conn, dict) and conn.get("status") == "error"
                    and "relay unavailable" in str(conn.get("error") or "")):
                break
            await asyncio.sleep(_RELAY_STARTUP_RETRY_S)
            logger.info("Retrying %s: the PC Hub relay was not up yet", srv.name)
            await self._connect_with_timeout(srv)

    async def _connect_with_timeout(self, srv, *, _oauth_provider: Any = None, timeout: float = 20):
        args = json.loads(srv.args) if srv.args else []
        env = json.loads(srv.env) if srv.env else {}

        try:
            await asyncio.wait_for(
                self.connect_server(
                    server_id=srv.id,
                    name=srv.name,
                    transport=srv.transport,
                    command=srv.command,
                    args=args,
                    env=env,
                    url=srv.url,
                    inherit_env=server_inherits_env(srv),
                    **({"_oauth_provider": _oauth_provider} if _oauth_provider is not None else {}),
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("Timed out connecting to %s", srv.name)
            self._connections[srv.id] = {
                "status": "timeout",
                "error": f"Timed out after {timeout:g} seconds",
                "name": srv.name,
                "transport": srv.transport,
                "url": srv.url,
            }

    async def _discover_tools_paginated(
        self,
        session: Any,
        server_id: str,
        server_version: Optional[str] = None,
        first_result: Any = None,
        *,
        target_tool: Optional[str] = None,
        only_if_current: bool = False,
    ) -> Tuple[List[Dict], bool]:
        """A19: page through `tools/list` following `nextCursor`, bounded by
        the `mcp_discovery_max_pages` setting (default 20) so a server whose
        cursor never terminates cannot hang a connect/reconnect forever.

        `first_result`, when given, is an already-fetched first page (the
        stdio owner-task path fetches page one itself to unblock `ready`
        quickly) — this continues from its cursor instead of refetching it.

        Writes the discovered catalog into the version-keyed schema cache
        (src/mcp_tool_cache.py), keyed by `server_version` + a hash of the
        catalog, so a later reconnect or `notifications/tools/list_changed`
        can tell "still current" from "changed" without guessing.

        A targeted read stops as soon as the tool is found and leaves the
        published cache and connector skills unchanged.

        Returns `(tools, truncated)` — `truncated` is True only when the
        page cap was hit with a `nextCursor` still outstanding (a server
        that never paginates, or whose last page has no cursor, is never
        marked truncated).
        """
        from src.mcp_tool_cache import compute_version_key, put as _cache_put

        if server_version is None:
            server_version = self._server_versions.get(server_id)
        else:
            self._server_versions[server_id] = server_version

        try:
            from src.settings import get_setting
            max_pages = int(get_setting("mcp_discovery_max_pages", 20) or 20)
        except Exception:  # noqa: BLE001 - a bad setting must not break discovery
            max_pages = 20
        max_pages = max(1, max_pages)

        tools_raw: List[Any] = []
        pages = 0
        truncated = False
        result = first_result if first_result is not None else await session.list_tools()
        while True:
            if target_tool is None:
                tools_raw.extend(result.tools)
            else:
                found = next((tool for tool in result.tools if tool.name == target_tool), None)
                if found is not None:
                    tools_raw.append(found)
                    break
            pages += 1
            cursor = getattr(result, "nextCursor", None)
            if not cursor:
                break
            if pages >= max_pages:
                truncated = True
                logger.warning(
                    f"MCP discovery for {server_id} truncated at {max_pages} pages "
                    f"(mcp_discovery_max_pages setting); more tools may exist"
                )
                break
            result = await session.list_tools(cursor=cursor)

        tools = [
            {
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": llm_safe_tool_schema(tool.inputSchema) if hasattr(tool, "inputSchema") else {},
                # MCP tool annotations (readOnlyHint / destructiveHint) drive
                # plan-mode read-only gating. Absent on many servers, so we
                # fall back to a name heuristic in mcp_tool_is_readonly().
                "annotations": getattr(tool, "annotations", None),
                "x-timeout-s": getattr(tool, "x-timeout-s", None),
                # Set by the shared code that adds the same tool to every app
                # (docs/api/tool_selection.md): listed once, app as argument.
                **({"x-common": str(common)} if (common := getattr(tool, "x-common", None)) else {}),
            }
            for tool in tools_raw
        ]

        if target_tool is not None:
            return tools, truncated
        if only_if_current and self._sessions.get(server_id) is not session:
            # A refresh read from a session that has since been closed or
            # replaced: its catalog must not overwrite the new connection's.
            return tools, truncated

        version_key = compute_version_key(server_version, tools)
        _cache_put(server_id, version_key, tools)
        if tools and not truncated and self._is_configured(server_id):
            # Kept on disk so these tools stay in the catalogue, and callable,
            # while the server is not connected.
            from src import mcp_saved_tools
            await asyncio.to_thread(mcp_saved_tools.save, server_id, tools, version_key)
            self._saved_tools[server_id] = tools
        # The skills the server carries are collected after every discovery
        # (connect, manual refresh, tools/list_changed), never per turn.
        try:
            from src import connector_skills
            if any(t.get("name") == "skills_list" for t in tools) or server_id in self._connections:
                connector_skills.schedule(self, server_id)
        except Exception as e:  # noqa: BLE001 - skills are an extra; discovery stands without them
            logger.debug(f"connector skills not scheduled for {server_id}: {e}")
        return tools, truncated

    async def refresh_server_tools(self, server_id: str, timeout: float = 30.0) -> Dict[str, Any]:
        """Re-read `tools/list` from a connected server right now, without
        dropping the session, and report what changed.

        This is the manual counterpart of `notifications/tools/list_changed`
        for servers that add or change tools without announcing it. It swaps
        the live catalog and the version-keyed cache only when discovery
        succeeded; on failure both keep what they held. The generation (which
        the prompt cache and the tool index follow) moves only when the
        catalog really differs.

        A server process started before its code changed still answers with
        the old list; picking up new code needs a reconnect, which
        `McpManager.connect_server` already does with a fresh discovery.
        """
        from src.mcp_tool_cache import compute_catalog_hash, compute_version_key, get as _cache_get, put as _cache_put

        session = self._sessions.get(server_id)
        if session is None:
            return {"ok": False, "server_id": server_id, "error": "not connected", "changed": False}
        before_tools = list(self._tools.get(server_id, []))
        before_cache = _cache_get(server_id)
        before_hash = compute_catalog_hash(before_tools)
        try:
            tools, truncated = await asyncio.wait_for(
                self._discover_tools_paginated(session, server_id, only_if_current=True), timeout=timeout,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - report, keep the old catalog
            if before_cache is not None:
                _cache_put(server_id, before_cache["version_key"], before_cache["tools"])
            logger.warning(f"MCP tool refresh failed for {server_id}: {e}")
            return {
                "ok": False, "server_id": server_id, "error": str(e) or type(e).__name__,
                "changed": False, "tool_count": len(before_tools),
            }
        if self._sessions.get(server_id) is not session:
            # Disconnected or replaced while we were reading: do not write a
            # catalog for a session that no longer exists.
            return {"ok": False, "server_id": server_id, "error": "disconnected during refresh", "changed": False}

        old = {t.get("name"): (t.get("description", ""), t.get("input_schema") or {}, t.get("x-timeout-s")) for t in before_tools}
        new = {t.get("name"): (t.get("description", ""), t.get("input_schema") or {}, t.get("x-timeout-s")) for t in tools}
        added = sorted(n for n in new if n not in old)
        removed = sorted(n for n in old if n not in new)
        modified = sorted(n for n in new if n in old and new[n] != old[n])
        changed = compute_catalog_hash(tools) != before_hash
        self._tools[server_id] = tools
        conn = self._connections.get(server_id)
        if isinstance(conn, dict):
            conn["tool_count"] = len(tools)
            conn["discovery_truncated"] = truncated
        if changed:
            self._generation += 1
            logger.info(
                f"MCP server {server_id}: manual refresh - {len(tools)} tools "
                f"(+{len(added)} -{len(removed)} ~{len(modified)})"
            )
        return {
            "ok": True, "server_id": server_id, "changed": changed,
            "previous_count": len(before_tools), "tool_count": len(tools),
            "added": added, "removed": removed, "modified": modified,
            "truncated": truncated,
            "version_key": compute_version_key(self._server_versions.get(server_id), tools),
        }

    def _on_tools_list_changed(self, server_id: str) -> None:
        """A19: `notifications/tools/list_changed` handler — invalidate the
        cached schema and re-run bounded discovery in the background so the
        next call sees the new tools/schema without a reconnect. Best-effort:
        a notification racing a disconnect must never raise into the
        session's read loop."""
        try:
            from src.mcp_tool_cache import invalidate as _cache_invalidate
            _cache_invalidate(server_id)
            task = asyncio.create_task(self._refresh_tools_after_change(server_id))
            self._tools_refresh_tasks[server_id] = task
        except Exception as e:  # noqa: BLE001
            logger.debug(f"MCP tools/list_changed handling failed for {server_id}: {e}")

    async def _refresh_tools_after_change(self, server_id: str) -> None:
        session = self._sessions.get(server_id)
        if session is None:
            return
        try:
            tools, truncated = await self._discover_tools_paginated(session, server_id, only_if_current=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"MCP tools/list_changed refresh failed for {server_id}: {e}")
            return
        if self._sessions.get(server_id) is not session:
            logger.info(f"MCP server {server_id}: tools/list_changed refresh outlived its session; dropped")
            return
        if tools and tools == self._tools.get(server_id):
            return  # it says so out of habit: the same definitions stay, and so does what was made from them
        self._tools[server_id] = tools
        conn = self._connections.get(server_id)
        if isinstance(conn, dict):
            conn["tool_count"] = len(tools)
            conn["discovery_truncated"] = truncated
        self._generation += 1
        logger.info(f"MCP server {server_id}: tools/list_changed - {len(tools)} tools re-discovered")

    async def _oauth_ensure_valid(self, server_id: str) -> Optional[Dict]:
        """A18: preflight token check before a tool call reaches an OAuth
        Streamable HTTP MCP server.

        A non-OAuth server (no provider on record) is a no-op — returns
        None immediately. Otherwise: a still-valid access token is also a
        no-op. An expired one with a refresh_token gets exactly one manual
        refresh attempt (bounded, `_oauth_http_transport` swappable for
        tests); success is a no-op too, the caller proceeds with the
        refreshed token transparently.

        Anything else — no refresh_token, or the refresh request itself
        failing — kicks off a fresh authorization flow in the background
        (the SAME reconnect path `_start_http_connect`/`_connect_http` use
        at initial connect, so the existing `/api/mcp/oauth/callback` route
        resolves it with no new wiring) and returns a typed error at once
        instead of blocking the tool call on the interactive browser step:
        `{"error": ..., "reauthorization_required": True, "server_id": ...}`.
        No token, header, or authorization URL (which carries `state=`) is
        ever put in that dict — only server_id and a plain-English reason,
        so it is safe for the model to see and safe to log verbatim.

        Because this runs BEFORE the tool is ever dispatched to the
        session, a call that ends up here never reached the MCP server: the
        retry after the user reauthorizes is the first real attempt, not a
        second one — nothing to double-execute.
        """
        provider = self._oauth_providers.get(server_id)
        if provider is None:
            return None

        ctx = provider.context
        refreshed = False
        try:
            if ctx.is_token_valid():
                return None
            if ctx.can_refresh_token():
                refresh_request = await provider._refresh_token()
                async with httpx.AsyncClient(
                    transport=self._oauth_http_transport, timeout=10.0
                ) as client:
                    response = await client.send(refresh_request)
                refreshed = await provider._handle_refresh_response(response)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - any refresh failure falls through to reauth
            logger.warning(f"MCP OAuth refresh failed for {server_id}: {type(e).__name__}: {e}")
            refreshed = False

        if refreshed:
            return None

        conn = self._connections.get(server_id, {})
        name = conn.get("name", server_id) if isinstance(conn, dict) else server_id
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            url = srv.url if srv else None
        finally:
            db.close()

        if url:
            try:
                # Same path a manual reconnect takes: tear down the stale
                # session/stack first so nothing leaks, then start a fresh
                # (bounded) connect attempt, which publishes needs_auth +
                # auth_url the instant the authorization URL is known.
                await self.disconnect_server(server_id)
                await self._start_http_connect(server_id, name, url, wait=2.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"MCP reauthorization kickoff failed for {server_id}: {e}")
        else:
            self._connections[server_id] = {
                "status": "needs_auth", "name": name, "transport": "http",
            }
            safe_mode.record_mcp_connection(server_id, "needs_auth")

        return {
            "error": "MCP server authorization expired; reauthorize the connection to continue.",
            "reauthorization_required": True,
            "server_id": server_id,
            "exit_code": 1,
        }

    async def call_tool(self, qualified_name: str, arguments: Dict) -> Dict:
        """Call an MCP tool; a family app that answers "not running" is started
        through the Hub and the call is retried once.

        Before 14-10-2026 the agent relayed «open Ledger's Hoard (npm start)»
        to the user and stopped; the Hub can open any family app itself.
        """
        # A name from before the app moved into another one still works, and a
        # tool every app carries goes to the app the call names.
        qualified_name, arguments, problem = self.alias_book().route(qualified_name, arguments)
        if problem:
            return {"error": problem, "error_code": "MCP_FAMILY_APP_REQUIRED", "status": "failed",
                    "effect_not_dispatched": True, "exit_code": 1}
        parts = qualified_name.split("__", 2)
        server_id = parts[1] if len(parts) == 3 else ""
        from src import proposal_guard
        conversation = _CONVERSATION.get()
        app, tool, given, facts = self._call_of_an_app(server_id, parts[-1], arguments) if conversation else ("", "", {}, {})
        if app:
            stopped = proposal_guard.refusal(conversation, app, tool, given, through=server_id, **facts)
            if stopped:
                return stopped
        result = await self._call_routed(qualified_name, server_id, arguments)
        if app:
            facts.pop("proposes")
            proposal_guard.note(conversation, app, tool, result, through=server_id, **facts)
        return result

    def _call_of_an_app(self, server_id: str, tool: str, arguments: Any) -> Tuple[str, str, Dict, Dict[str, Any]]:
        """Which family app a call is for, with which tool and arguments, and what is known of that tool; an empty app for any
        other server and for the Hub's own tools. A call made through the Hub is one to the app it names."""
        from src import proposal_guard
        app, given = self._family_preset(server_id), arguments if isinstance(arguments, dict) else {}
        connector = server_id
        if app == "hoardhub":
            if tool != "hub_call_app" or not given.get("app") or not given.get("tool"):
                return "", "", {}, {}
            app, tool = str(given["app"]), str(given["tool"])
            inner = given.get("arguments")
            given = inner if isinstance(inner, dict) else {}
            connector = self.app_servers().get(app, "")
        if not app:
            return "", "", {}, {}
        rows = self._offered().get(connector) or []
        row = next((r for r in rows if r.get("name") == tool), {"name": tool})
        return app, tool, given, {"reads": mcp_tool_is_readonly(row) or proposal_guard.sounds_like_reading(row), "name": self._display_name(connector) if connector else app,
                                  "proposes": connector != server_id or any(r.get("name") == "proposal_open" for r in rows)}

    async def _call_routed(self, qualified_name: str, server_id: str, arguments: Dict) -> Dict:
        """One call to the connector that has the tool; a closed family app is opened and asked once more."""
        from src import model_line
        with model_line.calling(self._is_family(server_id)):
            result = await self._call_tool_once(qualified_name, arguments)
        # Some bridges do not even connect while their app is closed.
        unreachable = (isinstance(result, dict) and result.get("error_code") == "MCP_NOT_CONNECTED"
                       and server_id in self._saved_tools and self._is_family(server_id))
        said_closed = False
        if not unreachable and not _app_closed_result(result) and self._is_family(server_id):
            # That wording also covers an app that is open and did not answer
            # in time: only a closed one is opened and asked again.
            pid = self._family_preset(server_id)
            said_closed = (_says_own_app_closed(result, pid, self._display_name(server_id))
                           and await self._family_app_closed(pid))
        if not unreachable and not said_closed and not _app_closed_result(result):
            if isinstance(result, dict) and not result.get("exit_code"):
                try:
                    from src import connector_skills
                    connector_skills.note_call(self, qualified_name.split("__", 2)[1] if qualified_name.count("__") >= 2 else "")
                except Exception:  # noqa: BLE001
                    pass
            return result
        name = self._display_name(server_id)
        if not server_id or name == server_id:
            return result
        try:
            started = await self._start_closed_app(server_id, name)
        except Exception:  # noqa: BLE001 - keep the original answer
            logger.debug("auto-start of %s failed", name, exc_info=True)
            return result
        if not started:
            if unreachable:
                return {"error": f"{name} is closed. Open it from the Hoard Hub and try again.",
                        "error_code": "APP_CLOSED", "effect_not_dispatched": True, "exit_code": 1}
            return result
        logger.info("[mcp] %s was closed; started it through the Hub and retried %s", name, qualified_name)
        retried = await self._call_tool_once(qualified_name, arguments)
        if isinstance(retried, dict):
            retried.setdefault("auto_started_app", name)
            if not retried.get("exit_code"):
                try:
                    from src import connector_skills
                    connector_skills.note_call(self, server_id)
                except Exception:  # noqa: BLE001
                    pass
        return retried

    async def _call_tool_once(self, qualified_name: str, arguments: Dict) -> Dict:
        """Call an MCP tool by its qualified name (mcp__{server_id}__{tool_name}).

        Returns a result dict compatible with agent_tools format.
        """
        parts = qualified_name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp":
            return {"error": f"Invalid MCP tool name: {qualified_name}", "exit_code": 1}

        server_id = parts[1]
        tool_name = parts[2]
        # Entry arguments are private call state, not a caller-owned live dict.
        # Freeze before even the lazy built-in configuration checks can yield.
        captured_arguments = deepcopy(arguments)

        if _is_browser_connection(server_id):
            # Dispatch-side half of the offered-then-executable invariant: the
            # same predicate that hid the tool from the schemas refuses it
            # here — for the shared browser AND for any WEB-03 per-session
            # one, so switching the browser off in Settings actually turns
            # every browser connection off, not just the shared one.
            denied = builtin_browser_policy_disabled()
            if _browser_tool_denied(tool_name, denied):
                if "*" in denied:
                    reason = "The built-in browser is switched off in Settings (disabled_tools)."
                elif tool_name in BROWSER_CODE_EXECUTION_TOOLS:
                    reason = (
                        f"{tool_name} runs model-written JavaScript in the page and is off "
                        "by default; enable the browser_allow_code_execution setting to use it."
                    )
                else:
                    reason = f"{tool_name} is disabled in Settings (disabled_tools)."
                return {
                    "error": reason,
                    "exit_code": 1,
                    "blocked": True,
                    "policy": "browser_policy",
                }
            if server_id == BROWSER_MCP_SERVER_ID:
                # A settings change (profile / headless / caps / CDP) applies
                # on the next browser call instead of waiting for an app
                # restart — only for the SHARED connection: a session-scoped
                # call must never restart another session's dedicated process.
                await self.ensure_builtin_browser_current()
        elif server_id == DEVTOOLS_MCP_SERVER_ID:
            # Same lazy-apply as the browser above, for the second server.
            await self.ensure_builtin_devtools_current()

        session = self._sessions.get(server_id)
        if not session:
            conn = self._connections.get(server_id, {})
            # A tool offered from its kept definition connects its server on
            # the first call, whatever the transport.
            if ((conn.get("transport") in ("http", "sse") and conn.get("status") in ("error", "timeout"))
                    or server_id in self._saved_tools) and await self._reconnect_configured(server_id, None):
                session = self._sessions.get(server_id)
        if not session:
            detail = self._connections.get(server_id, {}).get("error")
            suffix = f" ({detail})" if detail else ""
            return {"error": f"MCP server not connected: {server_id}{suffix}", "exit_code": 1,
                    "error_code": "MCP_NOT_CONNECTED", "effect_not_dispatched": True}

        # Bind executable and replay authority before OAuth can yield. These
        # private copies never appear in errors/logs (connection metadata may
        # contain credentials). Missing legacy metadata stays missing: it must
        # not acquire a replacement tool's annotations during this call.
        def current_tool():
            return next((t for t in self._tools.get(server_id, [])
                         if t.get("name") == tool_name), None)

        def connection_scope():
            volatile = {"status", "error", "tool_count", "discovery_truncated", "stderr_log"}
            return {k: v for k, v in self._connections.get(server_id, {}).items()
                    if k not in volatile}

        captured_tool = deepcopy(current_tool())
        # A known catalogue is executable authority. Do not send invented
        # aliases upstream and then misreport their rejection as a lost write.
        # An empty legacy placeholder is not proof of a zero-tool discovery.
        connection = self._connections.get(server_id, {})
        catalog_known = not connection.get("discovery_truncated") and (
            bool(self._tools.get(server_id)) or (
                server_id in self._tools and connection.get("tool_count") == 0
            )
        )
        if catalog_known and captured_tool is None:
            return {
                "error": f"Tool '{tool_name}' was not advertised by this MCP server. "
                         "Choose an existing tool from lookup_tools.",
                "error_code": "MCP_TOOL_NOT_ADVERTISED", "status": "failed",
                "effect_not_dispatched": True, "exit_code": 1,
            }
        timeout_s = _tool_timeout_s(captured_tool)
        call_options = {"timeout_s": timeout_s} if timeout_s is not None else {}
        conversation = _CONVERSATION.get()
        if conversation and _takes_meta(session) and self._is_family(server_id):
            # The second pair is the name some joined apps gave it before the first was the family's.
            call_options["meta"] = {"hoard/agent": "faustus", "hoard/session": conversation, "agent_id": "faustus", "session_id": conversation}
        captured_connection = deepcopy(connection_scope())
        captured_connection_present = server_id in self._connections
        captured_oauth = self._oauth_providers.get(server_id)
        captured_owner_task = self._owner_tasks.get(server_id)
        read_only = mcp_tool_is_readonly(captured_tool or {"name": tool_name})

        def scope_current(*, after_reconnect=False):
            if not after_reconnect and self._sessions.get(server_id) is not session:
                return False
            if not after_reconnect and self._owner_tasks.get(server_id) is not captured_owner_task:
                return False
            if self._oauth_providers.get(server_id) is not captured_oauth:
                return False
            if (current_tool() != captured_tool or connection_scope() != captured_connection
                    or (server_id in self._connections) != captured_connection_present):
                return False
            if _is_browser_connection(server_id) and _browser_tool_denied(
                    tool_name, builtin_browser_policy_disabled()):
                return False
            return True

        def changed_before_dispatch():
            return {"error": "MCP call registration or policy changed before dispatch.",
                    "error_code": "MCP_CALL_BINDING_CHANGED", "status": "denied",
                    "blocked": True, "effect_not_dispatched": True, "exit_code": 1}

        # A18: preflight OAuth token check — no-op for a non-OAuth server, a
        # single bounded refresh+retry for an expired one, a fast typed
        # error (no secrets) with a background reauthorization kicked off
        # for anything worse. The call below never runs when this fires, so
        # a subsequent retry after the user reauthorizes is the first real
        # attempt against the server, never a second one.
        oauth_err = await self._oauth_ensure_valid(server_id)
        if oauth_err is not None:
            self._record_call_outcome(server_id, False, 0.0)
            return oauth_err

        if not scope_current():
            return changed_before_dispatch()

        # Hub browser lane (#265): a browser that opens a site another app is reading answers who holds it
        # instead of automating the same site twice. No-op when the Hub is not configured or away.
        if _is_browser_connection(server_id):
            lane_busy = await browser_lanes.guard_call(server_id, tool_name, captured_arguments)
            if lane_busy is not None:
                return lane_busy

        # A built-in whose owner task already finished has no live process
        # behind the session: skip the doomed call and go straight to reconnect.
        dead = not self._stdio_owner_alive(server_id)
        dispatched = False
        # A dead browser loses its page state. These three recovery actions
        # are safe to repeat after reconnect; clicks, form submits and script
        # execution are not. Some browser MCP versions omit annotations.
        replay_safe = read_only or (
            server_id == BROWSER_MCP_SERVER_ID
            and tool_name in {"browser_pid", "browser_snapshot", "browser_navigate"}
        )
        # TOOL-03: wall-clock around the call(s), recorded against server_id
        # regardless of which branch below returns — `_degraded_reason` reads
        # this history to tell "connected and fine" from "connected but
        # struggling" without anyone having to watch the logs for it.
        call_started = time.time()
        try:
            if dead:
                raise ConnectionError(f"MCP server process for {server_id} has exited")
            dispatched = True
            result = await self._do_call(session, tool_name, deepcopy(captured_arguments), **call_options)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if dispatched and (_request_never_sent(e) or _session_rejected(e)):
                # The write stream was already closed, or the server refused the
                # request's session id (it restarted): nothing can have happened
                # on the server, so a reconnect + single retry is safe even for
                # a write.
                dispatched = False
            # Auto-reconnect for builtin servers whose subprocess may have died
            if self.is_builtin(server_id):
                # A stale failed call must not tear down a replacement session
                # or obtain replay authority from its newer registration.
                if not scope_current():
                    self._record_call_outcome(server_id, False, time.time() - call_started)
                    return (_uncertain_mcp_call_result(qualified_name, e) if dispatched
                            else changed_before_dispatch())
                if dispatched and not replay_safe:
                    self._record_call_outcome(server_id, False, time.time() - call_started)
                    return _uncertain_mcp_call_result(qualified_name, e)
                logger.warning(
                    f"MCP call failed for {qualified_name}, attempting reconnect: {type(e).__name__}"
                )
                reconnected = await self._reconnect_builtin(server_id)
                if reconnected and (not dispatched or replay_safe):
                    if not scope_current(after_reconnect=True):
                        self._record_call_outcome(server_id, False, time.time() - call_started)
                        return (_uncertain_mcp_call_result(qualified_name, e) if dispatched
                                else changed_before_dispatch())
                    session = self._sessions.get(server_id)
                    if session:
                        try:
                            result = await self._do_call(session, tool_name, deepcopy(captured_arguments), **call_options)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e2:
                            logger.error(f"MCP tool call failed after reconnect: {qualified_name}: {e2}")
                            self._record_call_outcome(server_id, False, time.time() - call_started)
                            return {"error": str(e2), "exit_code": 1}
                    else:
                        self._record_call_outcome(server_id, False, time.time() - call_started)
                        return {"error": f"Reconnected but no session for {server_id}", "exit_code": 1}
                elif reconnected and dispatched:
                    self._record_call_outcome(server_id, False, time.time() - call_started)
                    return _uncertain_mcp_call_result(qualified_name, e)
                else:
                    logger.error(f"MCP reconnect failed for {server_id}")
                    self._record_call_outcome(server_id, False, time.time() - call_started)
                    if dispatched and not replay_safe:
                        return _uncertain_mcp_call_result(qualified_name, e)
                    return {"error": f"MCP server crashed and reconnect failed: {server_id}", "exit_code": 1}
            elif ((not dispatched or (read_only and self._connections.get(server_id, {}).get("transport") in ("http", "sse")
                                      and _remote_transport_failed(e)))
                    and scope_current(after_reconnect=True)
                    and await self._reconnect_configured(server_id, session)):
                # Retry a request that never left the process, or an explicit
                # read after a remote transport failure. Writes with an unknown
                # outcome still return once without being replayed.
                logger.warning(
                    f"MCP stream for {server_id} was closed; reconnected, retrying {qualified_name} once"
                )
                if not scope_current(after_reconnect=True):
                    self._record_call_outcome(server_id, False, time.time() - call_started)
                    return changed_before_dispatch()
                session = self._sessions.get(server_id)
                if not session:
                    self._record_call_outcome(server_id, False, time.time() - call_started)
                    return {"error": f"Reconnected but no session for {server_id}", "exit_code": 1}
                try:
                    result = await self._do_call(session, tool_name, deepcopy(captured_arguments), **call_options)
                except asyncio.CancelledError:
                    raise
                except Exception as e2:
                    logger.error(f"MCP tool call failed after reconnect: {qualified_name}: {e2}")
                    self._record_call_outcome(server_id, False, time.time() - call_started)
                    if not read_only and not _request_never_sent(e2):
                        return _uncertain_mcp_call_result(qualified_name, e2)
                    return {"error": str(e2), "exit_code": 1}
            else:
                logger.error(f"MCP tool call failed: {qualified_name}: {e}")
                self._record_call_outcome(server_id, False, time.time() - call_started)
                if dispatched and not read_only:
                    return _uncertain_mcp_call_result(qualified_name, e)
                return {"error": str(e), "exit_code": 1}

        if captured_tool is not None and _is_unknown_argument_rejection(result, captured_arguments):
            await self._refresh_after_unknown_argument(server_id, session, captured_tool)
        elif result.get("exit_code") and _UNKNOWN_TOOL_RE.search(str(result.get("stderr") or "")):
            await self._refresh_after_unknown_tool(server_id, tool_name, result)
        self._record_call_outcome(server_id, True, time.time() - call_started)
        if _is_browser_connection(server_id):
            result = self._postprocess_browser_result(tool_name, result, server_id=server_id)
        return result

    async def _refresh_after_unknown_argument(self, server_id: str, session: Any, tool: Dict) -> None:
        """Share a targeted, bounded discovery among overlapping refusals."""
        if self._sessions.get(server_id) is not session:
            return
        tool_name = tool["name"]
        schema_key = json.dumps(tool.get("input_schema"), sort_keys=True, separators=(",", ":"))
        key = (server_id, tool_name, id(session), schema_key)
        task = self._argument_schema_refreshes.get(key)
        if task is None:
            async def refresh() -> None:
                try:
                    await self._refresh_rejected_tool_schema(server_id, session, tool)
                finally:
                    self._argument_schema_refreshes.pop(key, None)

            task = asyncio.create_task(refresh())
            self._argument_schema_refreshes[key] = task
        # The call stays refused. Cancellation of one waiter must not cancel
        # the schema read for a different call that got the same refusal.
        await asyncio.shield(task)

    async def _refresh_rejected_tool_schema(self, server_id: str, session: Any, tool: Dict) -> None:
        from src.mcp_tool_cache import compute_version_key, put as cache_put

        name = tool["name"]
        previous = tool.get("input_schema")
        current = next((t for t in self._tools.get(server_id, []) if t.get("name") == name), None)
        if current is None or current.get("input_schema") != previous:
            return  # A newer schema is already available for the retry.
        try:
            tools, _ = await asyncio.wait_for(
                self._discover_tools_paginated(session, server_id, target_tool=name), timeout=8.0,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Could not read the refused tool schema for %s", server_id, exc_info=True)
            return

        if not tools or self._sessions.get(server_id) is not session:
            return
        fresh = tools[0].get("input_schema")
        if not isinstance(fresh, dict) or fresh == previous:
            return

        latest = self._tools.get(server_id, [])
        index = next((i for i, t in enumerate(latest) if t.get("name") == name), None)
        if index is None or latest[index].get("input_schema") != previous:
            return  # Preserve updates made while discovery was in flight.
        updated = list(latest)
        updated[index] = {**latest[index], "input_schema": fresh}
        cache_put(server_id, compute_version_key(self._server_versions.get(server_id), updated), updated)
        self._tools[server_id] = updated
        self._generation += 1
        logger.info("MCP schema refreshed after an unknown argument: %s / %s", server_id, name)

    async def _refresh_after_unknown_tool(self, server_id: str, tool_name: str, result: Dict) -> None:
        """The server says the tool does not exist: our list is older than the
        server (it changed its tools without a `tools/list_changed`). Re-read
        it now so the index and `lookup_tools` stop offering the old name, and
        tell the model what the server offers instead."""
        try:
            from src.mcp_tool_cache import invalidate as _cache_invalidate
            _cache_invalidate(server_id)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(self._refresh_tools_after_change(server_id), timeout=20)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"MCP tool list refresh after unknown tool failed for {server_id}: {e}")
            return
        names = [t.get("name") for t in self._tools.get(server_id, []) if t.get("name")]
        if tool_name in names:
            return
        shown = ", ".join(f"mcp__{server_id}__{n}" for n in names[:40])
        note = (f"\n[{tool_name} is not offered by this server any more; its tool list was "
                f"refreshed. Current tools: {shown}]")
        result["stderr"] = f"{result.get('stderr') or ''}{note}"
        result["tools_refreshed"] = True

    @staticmethod
    def _postprocess_browser_result(tool_name: str, result: Dict, server_id: str = "") -> Dict:
        """Apply the snapshot budget to successful snapshot-bearing results.

        Error text is never truncated: it is short and it is what the model
        needs verbatim to recover. The full snapshot is also kept (bounded,
        per connection) so `page_find` / `page_window` can reach the part the
        budget left out; with `browser_snapshot_mark_new` new elements are
        marked, and with `browser_snapshot_paging` the budget becomes a window
        size instead of a cut (src/browser_snapshot_window.py).
        """
        if not isinstance(result, dict):
            return result
        # Newer builds write the snapshot to .playwright-mcp/*.yml and return
        # only a link the model cannot open: put the file back inline first,
        # for every browser tool that returns one (wait_for, tabs, ...).
        stdout = result.get("stdout")
        if isinstance(stdout, str) and str(tool_name).startswith("browser_") and "napshot](" in stdout:
            try:
                from src.browser_snapshot_file import inline_snapshot_links
                inlined = inline_snapshot_links(stdout)
            except Exception as exc:  # noqa: BLE001 - the link stays, nothing lost
                logger.debug(f"browser snapshot inlining skipped: {exc}")
                inlined = stdout
            if inlined is not stdout:
                result = dict(result)
                result["stdout"] = inlined
        if tool_name not in _BROWSER_SNAPSHOT_TOOLS:
            return result
        if result.get("exit_code") not in (None, 0) or result.get("error"):
            return result
        text = result.get("stdout")
        if not isinstance(text, str):
            return result
        limit = _browser_snapshot_budget()
        try:
            from src import browser_snapshot_window as _bsw
            text, handled = _bsw.process_snapshot(
                server_id, text, limit=limit,
                mark_new=_browser_bool_setting("browser_snapshot_mark_new"),
                paging=_browser_bool_setting("browser_snapshot_paging"),
            )
        except Exception as exc:  # noqa: BLE001 - windows are an aid, never a failure
            logger.debug(f"browser snapshot windowing skipped: {exc}")
            handled = False
        if handled:
            result = dict(result)
            result["stdout"] = text
            return result
        truncated = truncate_browser_snapshot(text, limit)
        if truncated is not text or text is not result.get("stdout"):
            result = dict(result)
            result["stdout"] = truncated
        return result

    async def ensure_builtin_browser_current(self) -> bool:
        """Restart the built-in browser when its launch args went stale.

        Compares the argv the running server was started with against what
        the current settings produce; on a mismatch the server is restarted
        (profile, headless, vision caps and CDP endpoint all take effect).
        Returns True when a restart happened.
        """
        try:
            from src.builtin_mcp import browser_launch_is_stale, restart_builtin_browser
        except Exception:  # pragma: no cover - isolated loads
            return False
        try:
            if not browser_launch_is_stale(self):
                return False
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"browser launch staleness check failed: {exc}")
            return False
        lock = self._reconnect_locks.setdefault(BROWSER_MCP_SERVER_ID, asyncio.Lock())
        async with lock:
            if not browser_launch_is_stale(self):
                return False
            logger.info("Built-in browser settings changed; restarting the browser MCP server")
            await restart_builtin_browser(self)
            return True

    async def ensure_builtin_devtools_current(self) -> bool:
        """Restart (or stop) the built-in DevTools server when it went stale.

        Same idea as `ensure_builtin_browser_current`, checked whenever one
        of its own tools is dispatched: applies a browser_* settings change
        (headless / profile / CDP endpoint) to an already-running DevTools
        server, and stops it if `browser_devtools_mcp` was switched off
        without going through the settings-save hook (`routes/auth_routes.py`)
        that normally starts/stops it on toggle.
        """
        try:
            from src.builtin_mcp import devtools_launch_is_stale, restart_builtin_devtools
        except Exception:  # pragma: no cover - isolated loads
            return False
        try:
            if not devtools_launch_is_stale(self):
                return False
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"devtools launch staleness check failed: {exc}")
            return False
        lock = self._reconnect_locks.setdefault(DEVTOOLS_MCP_SERVER_ID, asyncio.Lock())
        async with lock:
            if not devtools_launch_is_stale(self):
                return False
            logger.info("Built-in DevTools settings changed; reapplying to the DevTools MCP server")
            await restart_builtin_devtools(self)
            return True

    async def _do_call(self, session, tool_name: str, arguments: Dict,
                       *, timeout_s: Optional[float] = None, meta: Optional[Dict[str, str]] = None) -> Dict:
        """Execute a single MCP tool call and return result dict."""
        # The SDK also has a request deadline: notifications do not reset it.
        # Leave its legacy call shape unchanged for tools without a hint.
        from src import model_line
        options = {**({"read_timeout_seconds": timedelta(seconds=timeout_s)} if timeout_s is not None else {}),
                   **model_line.tool_options()}
        if meta:
            options["meta"] = {**(options.get("meta") or {}), **meta}
        result = await asyncio.wait_for(
            session.call_tool(tool_name, arguments, **options),
            timeout=MCP_CALL_TIMEOUT_S if timeout_s is None else timeout_s,
        )
        output_parts = []
        images = []
        for content in result.content:
            if hasattr(content, 'text'):
                output_parts.append(content.text)
            elif getattr(content, 'type', '') == 'image' and hasattr(content, 'data'):
                # Image content (e.g. Playwright screenshots)
                mime = getattr(content, 'mimeType', 'image/png')
                images.append({"data": content.data, "mimeType": mime})
                output_parts.append(f"[Screenshot captured ({mime})]")
            elif hasattr(content, 'data'):
                output_parts.append(str(content.data))

        output = "\n".join(output_parts)
        text_error = _body_reports_error(output)
        try:
            reported = json.loads(output)
        except (TypeError, ValueError):
            reported = None
        structured = getattr(result, "structuredContent", None)
        structured_text = None
        if isinstance(structured, dict):
            # MCP permits structured-only results. A human-readable summary
            # can also omit data or a failure, so preserve both representations.
            structured_text = json.dumps(structured, ensure_ascii=False, sort_keys=True)
            try:
                equivalent = json.loads(output) == structured
            except (TypeError, ValueError):
                equivalent = False
            if not equivalent:
                output = "\n".join(part for part in (output, structured_text) if part)
        unknown = ((isinstance(reported, dict) and reported.get("outcome_unknown") is True)
                   or (isinstance(structured, dict) and structured.get("outcome_unknown") is True))
        # An output schema can legitimately define an `error` data field
        # (for example an error log). For structured results, MCP's isError
        # flag is authoritative; retain only the legacy text-envelope heuristic.
        is_error = bool(getattr(result, 'isError', False)) or text_error or unknown

        result_dict = {
            "stdout": output if not is_error else "",
            "stderr": output if is_error else "",
            "exit_code": 1 if is_error else 0,
        }
        if structured_text is not None:
            result_dict["structured_content"] = structured
            result_dict["untrusted_content"] = True
        if is_error and output:
            result_dict["untrusted_content"] = True
            if unknown:
                # A bridge may have received an error *after* forwarding a
                # write to its backing app. Preserve that uncertainty through
                # the normal tool-result adapter; do not recast it as a simple
                # failed action that the model can repeat.
                result_dict["status"] = "outcome_unknown"
                result_dict["outcome_unknown"] = True
                result_dict["error"] = (
                    "MCP write outcome unknown: the backing service may have "
                    "applied it before its response was lost. Read current "
                    "state before any retry."
                )
                result_dict["reconcile_action"] = "read_current_state_before_retry"
            elif refused := refusal_of(output):
                result_dict["refused"] = refused
        if images:
            result_dict["images"] = images
        return result_dict

    async def reconnect_live_relay(self, server_id: str, failed_session: Any) -> bool:
        """Recover the live relay route without falling back to a local process."""
        conn = self._connections.get(server_id, {})
        if conn.get("transport") != "http" or not conn.get("hub_app") or not conn.get("url"):
            return False
        return await self._reconnect_configured(
            server_id, failed_session, relay_route=(conn["hub_app"], conn["url"]),
        )

    async def _reconnect_configured(self, server_id: str, failed_session: Any, *,
                                    relay_route: Optional[Tuple[str, str]] = None) -> bool:
        """Reconnect a configured transport after its stream closed.

        Serialised with `_reconnect_locks`. Reuse a concurrent replacement
        session. Remote recovery uses the recorded endpoint and OAuth provider.
        A relay-only recovery must resolve the same app at the same endpoint.
        """
        lock = self._reconnect_locks.setdefault(server_id, asyncio.Lock())
        async with lock:
            current = self._sessions.get(server_id)
            conn = self._connections.get(server_id, {})
            if relay_route is not None and (
                current is None or (conn.get("hub_app"), conn.get("url")) != relay_route
            ):
                return False
            if current is not None and current is not failed_session:
                return True
            db = SessionLocal()
            try:
                srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            finally:
                db.close()
            if srv is None or getattr(srv, "is_enabled", True) is False or srv.transport not in ("stdio", "sse", "http"):
                return False
            remote = srv.transport in ("sse", "http")
            if remote and failed_session is not None and (conn.get("transport") != srv.transport or conn.get("url") != srv.url):
                return False
            relay = None
            if relay_route is not None:
                if srv.transport != "stdio" or conn.get("status") != "connected":
                    return False
                from src import connector_relay

                relay = await connector_relay.for_server(server_id, srv.command, json.loads(srv.args or "[]"))
                if (relay is None or (relay["id"], relay["url"]) != relay_route
                        or self._connections.get(server_id) is not conn
                        or self._sessions.get(server_id) is not current):
                    return False
            oauth_provider = self._oauth_providers.get(server_id) if srv.transport == "http" else None
            name = srv.name
            self._connections[server_id] = {**conn, "status": "probing", "name": name}
            await self.disconnect_server(server_id)
            try:
                if relay is not None:
                    if await asyncio.wait_for(
                        self._connect_relay(server_id, name, relay), timeout=_STARTUP_RETRY_TIMEOUT_S,
                    ):
                        self._generation += 1
                elif oauth_provider is None:
                    await self._connect_with_timeout(srv)
                else:
                    await self._connect_with_timeout(srv, _oauth_provider=oauth_provider)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - reported through the status below
                logger.error(f"Failed to reconnect MCP server {name}: {type(e).__name__}: {e}")
            conn = self._connections.get(server_id)
            ok = (self._sessions.get(server_id) is not None
                  and isinstance(conn, dict) and conn.get("status") == "connected")
            if ok:
                logger.info(f"Reconnected MCP server after a closed stream: {name}")
            elif not isinstance(conn, dict) or conn.get("status") in (None, "probing", "connected"):
                self._connections[server_id] = {
                    "status": "error", "name": name,
                    "error": f"{name} stopped answering and could not be restarted",
                }
            if not ok and remote and isinstance(self._connections.get(server_id), dict):
                self._connections[server_id].update(transport=srv.transport, url=srv.url)
            return ok

    async def _reconnect_builtin(self, server_id: str) -> bool:
        """Tear down and reconnect a crashed builtin MCP server.

        Covers both the Python built-ins (`_BUILTIN_SERVERS`) and the NPX
        ones (`_BUILTIN_NPX_SERVERS`, i.e. the Playwright browser). Before
        this the browser had no reconnect path at all: one crash left it dead
        for the rest of the session while `get_server_status` still said
        "connected". On failure the status is now set to error so the UI and
        `manage_mcp` tell the truth.
        """
        import sys
        from src.builtin_mcp import (
            _BUILTIN_NPX_SERVERS,
            _BUILTIN_SERVERS,
            builtin_python_env,
            connect_builtin_npx_server,
        )

        if server_id not in _BUILTIN_SERVERS and server_id not in _BUILTIN_NPX_SERVERS:
            return False

        lock = self._reconnect_locks.setdefault(server_id, asyncio.Lock())
        async with lock:
            name = self._connections.get(server_id, {}).get("name", server_id)
            # TOOL-03: "probing" while the reconnect is in flight — distinct
            # from the stale "connected"/"error" a status read mid-reconnect
            # would otherwise see (disconnect_server below removes the entry
            # entirely for a moment, which would read as plain "disconnected").
            self._connections[server_id] = {"status": "probing", "name": name}
            # Clean up old connection
            await self.disconnect_server(server_id)

            try:
                if server_id in _BUILTIN_NPX_SERVERS:
                    name = _BUILTIN_NPX_SERVERS[server_id]["name"]
                    # TODO(WEB-03): this crash-reconnect path restarts the
                    # single SHARED builtin server (McpManager is a
                    # process-wide singleton with no owner_id/task_id of its
                    # own here — the crash it is recovering from is not
                    # scoped to any one run) so there is nothing real to pass
                    # yet. `owner_id`/`task_id` stay their default `None`,
                    # which `connect_builtin_npx_server`/`_npx_server_launch`
                    # already treat as "the existing shared profile" (see
                    # their own docstrings). The day a per-session browser
                    # PROCESS exists (one playwright MCP child per task
                    # rather than the one global server this loop manages),
                    # its launch call is the one that should carry
                    # owner_id/task_id through to here — not this reconnect
                    # loop, which by construction only ever recovers the
                    # shared one.
                    ok = await connect_builtin_npx_server(self, server_id)
                else:
                    script_rel, name = _BUILTIN_SERVERS[server_id]
                    base_dir = get_app_root()
                    script_path = os.path.join(base_dir, script_rel)
                    ok = await self.connect_server(
                        server_id=server_id,
                        name=name,
                        transport="stdio",
                        command=sys.executable,
                        args=[script_path],
                        env=builtin_python_env(base_dir),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Failed to reconnect builtin MCP server {name}: {e}")
                ok = False

            if ok:
                logger.info(f"Reconnected builtin MCP server: {name}")
            else:
                cur = self._connections.get(server_id)
                if not isinstance(cur, dict) or cur.get("status") == "connected":
                    self._connections[server_id] = {
                        "status": "error",
                        "name": name,
                        "error": "server process exited and could not be restarted",
                    }
                    self._generation += 1
                    safe_mode.record_mcp_connection(server_id, "error")
            return ok

    def _schema_parts(self, server_id: str, tools: List[Dict], label: str) -> List[Tuple[str, str, str, Any]]:
        """(name, qualified name, description, parameters) of a server's tools.

        Kept until the server's list, its label or one of its tools is another
        object: discovery replaces them, and a turn asks for the whole
        catalogue several times.
        """
        cache = self.__dict__.setdefault("_schema_parts_cache", {})
        mark = tuple(map(id, tools))
        hit = cache.get(server_id)
        if hit is not None and hit[0] is tools and hit[1] == label and hit[2] == mark:
            return hit[3]
        parts = [(tool["name"], f"mcp__{server_id}__{tool['name']}", f"[MCP:{label}] {tool['description']}",
                  _safe_schema_cached(tool.get("input_schema", {"type": "object", "properties": {}})))
                 for tool in tools]
        cache[server_id] = (tools, label, mark, parts)
        return parts

    def get_all_openai_schemas(self, disabled_map: Optional[Dict[str, set]] = None,
                               only: Optional[Set[str]] = None) -> List[Dict]:
        """Return all MCP tools in OpenAI function-calling format.

        Tool names are namespaced as mcp__{server_id}__{tool_name}.
        disabled_map: optional {server_id: set_of_disabled_tool_names} to filter out.
        only: optional qualified names; the rest of the catalogue is skipped.
        """
        schemas = []
        browser_denied = builtin_browser_policy_disabled()
        book = self.alias_book()
        for server_id, tools in self._offered().items():
            # Skip builtin Python servers — they use the code-block tool format
            # But include NPX-based builtins (like browser) which need function calling
            if self.is_builtin(server_id) and server_id not in {"builtin_browser", "browser_session"}:
                continue
            conn = self._connections.get(server_id, {})
            server_name = self._display_name(server_id)
            disabled = (disabled_map or {}).get(server_id, set())

            identity = conn.get("identity", "")
            label = f"{server_name} ({identity})" if identity else server_name

            is_browser, hidden = server_id == BROWSER_MCP_SERVER_ID, book.hidden.get(server_id, ())
            parts = self._schema_parts(server_id, tools, label)
            if only is None and not disabled and not hidden and not is_browser:
                schemas += [{"type": "function", "function": {"name": qualified, "description": description,
                                                              "parameters": parameters}}
                            for _name, qualified, description, parameters in parts]
                continue
            for name, qualified, description, parameters in parts:
                if (only is not None and qualified not in only) or name in disabled or name in hidden:
                    continue
                if is_browser and _browser_tool_denied(name, browser_denied):
                    continue
                schemas.append({
                    "type": "function",
                    "function": {"name": qualified, "description": description, "parameters": parameters},
                })

        for server_id, tool in self._catalog_tools(disabled_map):
            if only is not None and f"mcp__{server_id}__{tool['name']}" not in only:
                continue
            schemas.append({
                "type": "function",
                "function": {
                    "name": f"mcp__{server_id}__{tool['name']}",
                    "description": f"[MCP:{FAMILY_LABEL}] {tool.get('description', '')}",
                    "parameters": offered_tool_schema(tool["input_schema"]),
                },
            })
        return schemas

    def get_all_tools(self, disabled_map: Optional[Dict[str, set]] = None, *,
                      include_aliases: bool = False) -> List[Dict]:
        """Return a flat list of all discovered tools with server info.

        A tool of a folded connector that its host also offers is listed once,
        under the host, with `former_names` saying where it used to live.
        `include_aliases` lists the old entries too, each with `alias_of`."""
        result = []
        browser_denied = builtin_browser_policy_disabled()
        book = self.alias_book()
        kept = self.__dict__.setdefault("_tool_rows_cache", {})
        for server_id, tools in self._offered().items():
            server_name = self._display_name(server_id)
            disabled = frozenset((disabled_map or {}).get(server_id) or ())
            denied = browser_denied if server_id == BROWSER_MCP_SERVER_ID else frozenset()
            if denied or include_aliases:
                result += self._tool_rows(server_id, server_name, tools, disabled, denied, book, include_aliases)
                continue
            # Made once while nothing it is made from is another object: a turn
            # asks for the whole list a dozen times. Whoever asks gets copies.
            mark = (server_name, disabled, tuple(map(id, tools)))
            hit = kept.get(server_id)
            if hit is None or hit[0] is not tools or hit[1] is not book or hit[2] != mark:
                hit = kept[server_id] = (tools, book, mark, self._tool_rows(
                    server_id, server_name, tools, disabled, denied, book, False), list(tools))
            result += [row.copy() for row in hit[3]]
        for server_id, tool in self._catalog_tools(disabled_map):
            result.append({
                "server_id": server_id,
                "server_name": FAMILY_LABEL,
                "name": tool["name"],
                "qualified_name": f"mcp__{server_id}__{tool['name']}",
                "description": tool.get("description", ""),
                "input_schema": tool["input_schema"],
                "annotations": tool.get("annotations"),
                "is_disabled": False,
            })
        return result

    @staticmethod
    def _tool_rows(server_id: str, server_name: str, tools: List[Dict], disabled: Any, denied: Any, book: Any,
                   include_aliases: bool) -> List[Dict]:
        """One server's rows of `get_all_tools`."""
        rows = []
        prefix, folded = f"mcp__{server_id}__", book.hidden.get(server_id, ())
        for tool in tools:
            hidden = tool["name"] in folded
            if hidden and not include_aliases:
                continue
            name = prefix + tool["name"]
            row = {
                "server_id": server_id,
                "server_name": server_name,
                "name": tool["name"],
                "qualified_name": name,
                "description": tool.get("description", ""),
                "input_schema": tool.get("input_schema") or {},
                "annotations": tool.get("annotations"),
                "is_disabled": tool["name"] in disabled or bool(denied and _browser_tool_denied(tool["name"], denied)),
            }
            if hidden:
                row["alias_of"] = book.catalog_name(name)
            elif name in book.former:
                row["former_names"] = [label for _, label in book.former[name]]
            rows.append(row)
        return rows

    async def list_tools_page(self, server_id: str, cursor: Optional[str] = None) -> Dict[str, Any]:
        """TOOL-03: one page of ``tools/list`` for ``server_id``, live off the
        session — a cursor-paginated read straight from the MCP server, not
        the cached ``self._tools`` snapshot ``get_all_tools`` serves (a
        server whose live listing is larger than what connect-time cached is
        exactly the case this exists for).

        Returns ``{"tools": [...], "next_cursor": str | None, "paginated":
        bool}``. ``paginated`` is False when this server's `tools_result`
        carried no ``nextCursor`` at all on a request with no cursor — some
        servers do not implement pagination, and the caller should stop
        asking rather than loop on an always-``None`` cursor. Never raises:
        "not connected" / "no such server" comes back as a normal-shaped
        empty page with ``error`` set, the same convention
        :meth:`execute_tool` uses for its own failures."""
        session = self._sessions.get(server_id)
        if not session:
            return {"tools": [], "next_cursor": None, "paginated": False, "error": f"MCP server not connected: {server_id}"}
        try:
            result = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"MCP list_tools page failed for {server_id}: {e}")
            return {"tools": [], "next_cursor": None, "paginated": False, "error": str(e)}
        tools = [
            {
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": llm_safe_tool_schema(tool.inputSchema) if hasattr(tool, "inputSchema") else {},
                "x-timeout-s": getattr(tool, "x-timeout-s", None),
            }
            for tool in result.tools
        ]
        next_cursor = getattr(result, "nextCursor", None)
        return {"tools": tools, "next_cursor": next_cursor, "paginated": bool(cursor) or next_cursor is not None}

    def browser_tool_names(self) -> Set[str]:
        """Qualified names of every tool the connected browser server exposes
        (policy-disabled ones included — callers deny by prefix)."""
        return {
            f"{BROWSER_MCP_PREFIX}{tool['name']}"
            for tool in self._tools.get(BROWSER_MCP_SERVER_ID, [])
            if tool.get("name")
        }

    def set_connection_meta(self, server_id: str, **meta: Any) -> None:
        """Attach bookkeeping (e.g. launch argv) to a server's status entry."""
        conn = self._connections.get(server_id)
        if isinstance(conn, dict):
            conn.update(meta)

    def blocked_mcp_where(self, blocked) -> Tuple[Dict[str, Set[str]], Set[str]]:
        """Every connected MCP tool whose qualified name ``blocked`` refuses.

        Same return shape as :meth:`plan_mode_blocked_mcp`, so a caller hides
        the tool from the schemas and rejects it at execution from one answer.
        Used for a worker whose agent definition allows or denies MCP tools.
        """
        disabled_map: Dict[str, Set[str]] = {}
        qualified: Set[str] = set()
        for server_id, tools in self._listing().items():
            for tool in tools:
                name = f"mcp__{server_id}__{tool['name']}"
                try:
                    refuse = bool(blocked(name))
                except Exception:  # a broken predicate refuses rather than grants
                    refuse = True
                if refuse:
                    disabled_map.setdefault(server_id, set()).add(tool["name"])
                    qualified.add(name)
        return disabled_map, qualified

    def plan_mode_blocked_mcp(self) -> Tuple[Dict[str, Set[str]], Set[str]]:
        """Plan mode: block every MCP tool that isn't clearly read-only.

        Returns (disabled_map, qualified_names):
          - disabled_map: {server_id: {tool_name, ...}} to hide write tools from
            the prompt/schemas (merged into the existing mcp_disabled_map).
          - qualified_names: {"mcp__<server>__<tool>", ...} for runtime rejection
            in execute_tool_block (which matches the qualified name).
        """
        disabled_map: Dict[str, Set[str]] = {}
        qualified: Set[str] = set()
        for server_id, tools in self._listing().items():
            for tool in tools:
                if not mcp_tool_is_readonly(tool):
                    disabled_map.setdefault(server_id, set()).add(tool["name"])
                    qualified.add(f"mcp__{server_id}__{tool['name']}")
        return disabled_map, qualified

    def annotated_readonly_tool_allowed(self, qualified_name: str) -> bool:
        """Classify a live connector read from explicit annotations, never from its name.

        This grants no dispatch authority: disabled tools, connector scope and
        per-call approval are still enforced by their existing boundaries.
        Unlike the no-network local carve-out, this read can contact a server.
        """
        try:
            parts = self.resolve_tool_name(str(qualified_name)).split("__", 2)
            if len(parts) != 3 or parts[0] != "mcp" or not parts[1] or not parts[2]:
                return False
            entry = self.alias_book().common.get(parts[2]) if parts[1] == "family" else None
            if entry is not None:           # one entry for a tool every app carries
                tool = entry.tool
            else:
                conn = self._connections.get(parts[1])
                if not isinstance(conn, dict) or conn.get("status") not in ("connected", "on_demand"):
                    return False
                tools = self._tools.get(parts[1]) or self._saved_tools.get(parts[1], ())
                tool = next((t for t in tools if isinstance(t, dict) and t.get("name") == parts[2]), None)
            if tool is None:
                return False
            ann = tool.get("annotations")
            read = ann.get("readOnlyHint") if isinstance(ann, dict) else getattr(ann, "readOnlyHint", None)
            destructive = ann.get("destructiveHint") if isinstance(ann, dict) else getattr(ann, "destructiveHint", None)
            return read is True and destructive is not True
        except Exception:
            return False

    def readonly_local_tool_allowed(self, qualified_name: str) -> bool:
        """Strict, annotations-only carve-out for the post-external-context
        approval gate (`src/tool_capabilities.py::capabilities_for_action`).

        A read-only tool on a LOCAL (stdio) MCP server that has explicitly
        declared no network access cannot exfiltrate anything through its
        arguments or its result -- reading it is equivalent to `read_file`,
        which the gate never blocks in the first place. Every one of these
        is required, checked in cheapest-first order; any failure (bad
        qualified name, unknown server/tool, DB unavailable) returns False
        so the caller stays gated. This method must never raise.

          1. the tool's OWN annotations (never the name heuristic
             `mcp_tool_is_readonly` falls back to) say `readOnlyHint=True`
             and `destructiveHint` is not `True`;
          2. the server's live transport is "stdio" (a local child process);
          3. the server's saved `declared_permissions` explicitly has
             `network: false` (missing/unknown declared_permissions keeps
             the gate up -- see `server_network_declared_false`).

        Deliberately does not consult `disabled_tools` or any per-call
        desktop-approval / destructive-command-guard state: those are
        enforced elsewhere in the gate/dispatch path (`decision_for` runs
        the destructive-command guard and per-call approval checks before
        this is ever reached; `disabled_tools` is enforced at schema-build
        and dispatch time in `call_tool`/`get_all_tools`) and this method
        has no business overriding them.
        """
        try:
            parts = self.resolve_tool_name(str(qualified_name)).split("__", 2)
            if len(parts) != 3 or parts[0] != "mcp":
                return False
            server_id, tool_name = parts[1], parts[2]
            if not server_id or not tool_name:
                return False

            conn = self._connections.get(server_id)
            if not isinstance(conn, dict) or conn.get("transport") != "stdio":
                return False

            tool = next(
                (t for t in self._tools.get(server_id, ()) if isinstance(t, dict) and t.get("name") == tool_name),
                None,
            )
            if tool is None:
                return False
            ann = tool.get("annotations")
            if ann is None:
                return False
            if isinstance(ann, dict):
                read_hint = ann.get("readOnlyHint")
                destructive = ann.get("destructiveHint")
            else:
                read_hint = getattr(ann, "readOnlyHint", None)
                destructive = getattr(ann, "destructiveHint", None)
            if read_hint is not True or destructive is True:
                return False

            return server_network_declared_false(server_id)
        except Exception:  # noqa: BLE001 - never raise into an approval gate
            return False

    def is_builtin(self, server_id: str) -> bool:
        """Check if a server is a built-in (auto-registered) server."""
        return server_id.startswith("builtin_") or server_id in {
            "image_gen",
            "memory",
            "rag",
            "email",
            "browser_session",
        }

    # TOOL-03: degraded — connected, but struggling. Two independent signals,
    # either enough on its own: recent tool-call errors, or calls that are
    # taking noticeably long. Neither number is precise science; they exist
    # to turn "looks exactly like a healthy server" into "something is off
    # here", which is the whole gap this state closes.
    _DEGRADED_ERROR_WINDOW_S = 300.0
    _DEGRADED_ERROR_THRESHOLD = 3
    _DEGRADED_LATENCY_THRESHOLD_S = 8.0
    _DEGRADED_LATENCY_SAMPLES = 3
    _CALL_OUTCOMES_MAX = 50

    def _record_call_outcome(self, server_id: str, ok: bool, duration_s: float) -> None:
        """Append one tool-call outcome for ``server_id``, bounded so a busy
        server's history cannot grow without limit. Best-effort: bookkeeping
        for a status label must never be why a tool call fails."""
        try:
            dq = self._call_outcomes.setdefault(server_id, deque(maxlen=self._CALL_OUTCOMES_MAX))
            dq.append((time.time(), bool(ok), max(0.0, float(duration_s))))
        except Exception as e:  # noqa: BLE001
            logger.debug("mcp_manager: could not record call outcome for %s: %s", server_id, e)

    def degraded_threshold_for(self, server_id: str) -> Dict[str, float]:
        """TOOL-03: the effective degradation thresholds for `server_id` —
        the class defaults above, overridden per-server by (in increasing
        priority) the persisted `mcp_degraded_thresholds` setting (keyed by
        server_id, survives a restart) and then any in-process override set
        via `set_degraded_threshold` on this manager. A server nobody ever
        configured reads exactly the class defaults, unchanged from before
        this method existed."""
        out: Dict[str, float] = {
            "error_window_s": self._DEGRADED_ERROR_WINDOW_S,
            "error_threshold": self._DEGRADED_ERROR_THRESHOLD,
            "latency_threshold_s": self._DEGRADED_LATENCY_THRESHOLD_S,
            "latency_samples": self._DEGRADED_LATENCY_SAMPLES,
        }
        try:
            persisted = _mcp_setting("mcp_degraded_thresholds", {}) or {}
            per_server = persisted.get(server_id) if isinstance(persisted, dict) else None
            if isinstance(per_server, dict):
                for key in out:
                    if per_server.get(key) is not None:
                        out[key] = per_server[key]
        except Exception as e:  # noqa: BLE001 - a bad setting never breaks status
            logger.debug("mcp_manager: could not read degraded threshold setting for %s: %s", server_id, e)
        override = self._degraded_overrides.get(server_id)
        if override:
            for key, value in override.items():
                if value is not None:
                    out[key] = value
        return out

    #: The threshold keys `set_degraded_threshold`/`degraded_threshold_for`
    #: accept — anything else is silently ignored rather than raising, the
    #: same tolerant shape `set_connection_meta` already has for bookkeeping.
    _DEGRADED_THRESHOLD_KEYS = frozenset({
        "error_window_s", "error_threshold", "latency_threshold_s", "latency_samples",
    })

    def set_degraded_threshold(
        self, server_id: str, *,
        error_window_s: Optional[float] = None,
        error_threshold: Optional[float] = None,
        latency_threshold_s: Optional[float] = None,
        latency_samples: Optional[float] = None,
    ) -> Dict[str, float]:
        """TOOL-03: override one server's degradation thresholds for this
        process. Only the keyword arguments actually passed are changed;
        omitted ones keep whatever this server already had (class default or
        an earlier override). Returns the resulting effective thresholds."""
        entry = self._degraded_overrides.setdefault(server_id, {})
        for key, value in (
            ("error_window_s", error_window_s),
            ("error_threshold", error_threshold),
            ("latency_threshold_s", latency_threshold_s),
            ("latency_samples", latency_samples),
        ):
            if value is not None:
                entry[key] = float(value)
        return self.degraded_threshold_for(server_id)

    def _degraded_reason(self, server_id: str) -> Optional[str]:
        """Why a CONNECTED server should read as "degraded" right now, or
        ``None`` when it should not. Read-only, never mutates state."""
        dq = self._call_outcomes.get(server_id)
        if not dq:
            return None
        thresholds = self.degraded_threshold_for(server_id)
        error_window_s = float(thresholds["error_window_s"])
        error_threshold = thresholds["error_threshold"]
        latency_threshold_s = float(thresholds["latency_threshold_s"])
        latency_samples = max(1, int(thresholds["latency_samples"]))
        cutoff = time.time() - error_window_s
        recent = [o for o in dq if o[0] >= cutoff]
        if not recent:
            return None
        errors = sum(1 for _, ok, _ in recent if not ok)
        if errors >= error_threshold:
            return f"{errors} failed tool calls in the last {int(error_window_s // 60)} minutes"
        latencies = [d for _, ok, d in recent[-latency_samples:] if ok]
        if len(latencies) >= latency_samples:
            avg = sum(latencies) / len(latencies)
            if avg >= latency_threshold_s:
                return f"the last {len(latencies)} calls averaged {avg:.1f}s"
        return None

    def _honest_status(self, server_id: str, conn: Dict) -> Dict:
        """A stdio server whose owner task has finished has no process behind
        it any more; report that instead of the stale "connected".

        A dead stdio server is exactly the case where the reason exists and
        nobody can see it, so the last lines it printed ride along with the
        error (FAUSTUS). Read only on this path — a healthy server costs
        nothing.

        TOOL-03: a CONNECTED server with a recent run of errors or slow calls
        reads as "degraded" instead — distinct from both "connected" (nothing
        wrong) and "error" (nothing there), so the UI does not have to choose
        between overstating health and crying wolf on the first transient
        failure."""
        if conn.get("status") == "connected" and not self._stdio_owner_alive(server_id):
            message = "server process exited (will reconnect on next call)"
            tail = read_stderr_tail(server_id)
            if tail:
                message = f"{message}\n\nLast output from the server:\n{tail}"
            return {**conn, "status": "error", "error": message}
        if conn.get("status") == "connected":
            reason = self._degraded_reason(server_id)
            if reason:
                return {**conn, "status": "degraded", "degraded_reason": reason}
        return conn

    def get_server_status(self, server_id: str) -> Dict:
        """Get connection status for a server."""
        conn = self._connections.get(server_id)
        if conn is None:
            return {"status": "disconnected"}
        return self._honest_status(server_id, conn)

    def get_all_statuses(self) -> Dict[str, Dict]:
        """Get connection statuses for all servers."""
        return {sid: self._honest_status(sid, conn) for sid, conn in self._connections.items()}

    _cached_prompt_desc = None
    _cached_prompt_desc_key = None

    def _grouped_prompt_tools(self, disabled_map: Optional[Dict[str, set]] = None) -> Dict[str, List[Dict]]:
        """MCP tools eligible for the prompt, grouped by server display name."""
        tools = self.get_all_tools(disabled_map)
        by_server: Dict[str, List[Dict]] = {}
        for t in tools:
            # Skip builtin Python servers — they're already in the agent prompt
            # But include NPX-based builtins (like browser) which aren't hardcoded
            if self.is_builtin(t["server_id"]) and t["server_id"] not in {"builtin_browser", "browser_session"}:
                continue
            if t.get("is_disabled"):
                continue
            sn = t["server_name"]
            by_server.setdefault(sn, []).append(t)
        return by_server

    def has_remote_servers(self) -> bool:
        """A connected server reached over the network (SSE or HTTP) rather
        than a program started on this machine. Their tool descriptions are
        written by whoever runs that server, so the agent prompt labels the
        MCP block apart and the tool gate does not count it as Faustus's
        own context."""
        return any(
            isinstance(conn, dict) and conn.get("status") == "connected"
            and str(conn.get("transport") or "") in ("sse", "http")
            for conn in list(self._connections.values())
        )

    def get_tool_descriptions_for_prompt(
        self,
        disabled_map: Optional[Dict[str, set]] = None,
        relevant_tools: Optional[Set[str]] = None,
        schemas_sent: bool = False,
    ) -> str:
        """Generate text describing MCP tools for the agent system prompt. Cached.

        ``schemas_sent``: the turn carries the definitions of ``relevant_tools``,
        so the block does not repeat what each one does. It says how many tools
        of each server the turn has and how many more there are to look up.

        With no ``relevant_tools`` (or with the ``agent_mcp_prompt_full_listing``
        setting on), this is the historical behaviour: every non-disabled MCP
        tool, full descriptions, every turn. ``index_mcp_tools`` (tool-RAG's
        indexer) relies on exactly that full text and always calls this with
        ``relevant_tools=None`` — lookup_tools/tool-RAG keep working off the
        index regardless of what the prompt itself is scoped down to.

        With ``relevant_tools`` given and full-listing off, the block is
        scoped to this turn's selected MCP tools (one line each — they
        already have native schemas, so a one-line reminder is enough) plus
        one "N more tools" line per connected server with nothing selected,
        capped by the ``agent_mcp_prompt_budget_tokens`` setting.
        """
        try:
            from src.chat_mode import get_setting  # pinned per chat while its turn runs
            full_listing = bool(get_setting("agent_mcp_prompt_full_listing", False))
            budget = int(get_setting("agent_mcp_prompt_budget_tokens", 1500) or 0)
        except Exception:
            full_listing = False
            budget = 1500

        # relevant_tools=None means "give me everything" — that is what the
        # tool-RAG indexer (index_mcp_tools) always passes, on purpose, so it
        # keeps indexing every MCP tool no matter how the live prompt is
        # scoped. The agent-prompt call site always passes a set (possibly
        # empty), even when tool-RAG picked nothing.
        scoped = relevant_tools is not None and not full_listing
        if scoped and budget <= 0:
            # agent_mcp_prompt_budget_tokens=0 turns the block off entirely.
            return ""

        cache_key = (
            frozenset((k, frozenset(v)) for k, v in (disabled_map or {}).items()),
            sum(not _is_chat_browser(sid) for sid in self._tools),
            self._generation,
            id(self.alias_book()),
            # The browser policy (toggle / code-execution opt-in) is read
            # from settings; the prompt must follow it without a restart.
            frozenset(builtin_browser_policy_disabled()) if BROWSER_MCP_SERVER_ID in self._tools else None,
            full_listing,
            budget,
            frozenset(relevant_tools) if relevant_tools is not None else None,
            schemas_sent,
        )
        if self._cached_prompt_desc is not None and self._cached_prompt_desc_key == cache_key:
            return self._cached_prompt_desc

        by_server = self._grouped_prompt_tools(disabled_map)
        if not by_server:
            return ""

        if relevant_tools is not None and not full_listing:
            result = self._scoped_tool_descriptions(by_server, relevant_tools, budget, schemas_sent)
        else:
            result = self._full_tool_descriptions(by_server)

        self._cached_prompt_desc = result
        self._cached_prompt_desc_key = cache_key
        return result

    def _full_tool_descriptions(self, by_server: Dict[str, List[Dict]]) -> str:
        lines = ["\n\nYou also have access to external MCP tool servers. These tools are called via native function calling:"]
        for server_name, server_tools in by_server.items():
            # Include identity (e.g. email address) if available
            sid = server_tools[0]["server_id"] if server_tools else ""
            identity = self._connections.get(sid, {}).get("identity", "")
            label = f"{server_name} ({identity})" if identity else server_name
            lines.append(f"\n**{label}:**")
            for t in server_tools:
                # Truncate long descriptions
                desc = t['description'][:120] + '...' if len(t['description']) > 120 else t['description']
                # Include the tool's declared inputs so the model calls it with
                # real argument names instead of guessing from the description
                # alone (issue #2509).
                args_hint = _format_mcp_params(t.get("input_schema"))
                lines.append(f"  - {t['qualified_name']}: {desc}{args_hint}")
        return "\n".join(lines)

    def _server_subjects(self) -> Dict[str, str]:
        """What each app's connector is for, in a few words: its own subject and those of the apps it took in."""
        from src.app_topics import TOPICS
        try:
            servers = self.app_servers()
        except Exception as e:  # noqa: BLE001 - the listing works without it
            logger.debug("subjects of the connectors not read: %s", e)
            return {}
        out: Dict[str, List[str]] = {}
        for app, server_id in servers.items():
            if app in TOPICS and len(out.setdefault(server_id, [])) < 3:
                out[server_id].append(TOPICS[app][0])
        return {server_id: "; ".join(subjects) for server_id, subjects in out.items()}

    def _scoped_tool_descriptions(
        self,
        by_server: Dict[str, List[Dict]],
        relevant_tools: Set[str],
        budget_tokens: int,
        schemas_sent: bool = False,
    ) -> str:
        """One line per selected tool (grouped by server) + what every other
        connected server is for: the model can only look up what it knows is
        there, and "Kafka's Hoard: 387 more tools" does not say that the
        papers are in it. Hard-capped at
        ``budget_tokens`` (rough chars/4 estimate) so a turn that selected a
        lot of MCP tools still can't blow the window back up.
        """
        chosen = any(t["qualified_name"] in relevant_tools for tools in by_server.values() for t in tools)
        lines = [
            "\n\nExternal MCP tools relevant to this turn:" if chosen and not schemas_sent else "\n"
        ]
        char_budget = max(0, budget_tokens) * 4
        used = len(lines[0])

        def _add(line: str) -> bool:
            nonlocal used
            # +1 accounts for the "\n" the final "\n".join adds between lines.
            if budget_tokens and used + len(line) + 1 > char_budget:
                return False
            lines.append(line)
            used += len(line) + 1
            return True

        for server_name, server_tools in by_server.items():
            selected = [t for t in server_tools if t["qualified_name"] in relevant_tools]
            if not selected:
                continue
            sid = server_tools[0]["server_id"] if server_tools else ""
            identity = self._connections.get(sid, {}).get("identity", "")
            label = f"{server_name} ({identity})" if identity else server_name
            if schemas_sent:
                more = len(server_tools) - len(selected)
                if not _add(f"- {label}: {len(selected)} of its tools are loaded" + (f", {more} more with `lookup_tools`" if more else "")):
                    break
                continue
            if not _add(f"\n**{label}:**"):
                break
            for t in selected:
                desc = t['description'][:120] + '...' if len(t['description']) > 120 else t['description']
                if not _add(f"  - {t['qualified_name']}: {desc}"):
                    break

        rest = {name: tools for name, tools in by_server.items()
                if not any(t["qualified_name"] in relevant_tools for t in tools)}
        if rest:
            about = self._server_subjects()
            _add("\nOther connected servers, with how many tools each has. `lookup_tools` with the server's name loads them:")
            apps = {name: tools for name, tools in rest.items() if not name.startswith("Built-in: ")}
            for server_name, server_tools in apps.items():
                what = about.get(server_tools[0]["server_id"], "")
                if not _add(f"- {server_name}{': ' + what if what else ''} ({len(server_tools)})"):
                    break
            if len(rest) > len(apps):
                _add("- Built-in: " + ", ".join(f"{name.partition(': ')[2]} ({len(tools)})"
                                                 for name, tools in rest.items() if name not in apps))

        if len(lines) == 1:
            return ""
        return "\n".join(lines)
