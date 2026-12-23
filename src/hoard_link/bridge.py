"""The MCP stdio bridge every app used to copy (``mcp_server.py``, ~14 near-identical files of 143-167 lines).

The bridge never opens the app's database: it lists the tools from ``GET /api/agent/tools`` and proxies every call to the
running app (``POST /api/agent/call``) with the token from ``<data>/mcp-token``. An app's whole ``mcp_server.py`` becomes::

    from kafka_hoard.hoard_link.bridge import CatalogBridge
    CatalogBridge(app="kafka", service="kafka-hoard", package="kafka_hoard", default_port=5200, data_dir_env="KAFKA_DATA_DIR",
                  title="Kafka's Hoard", root=__file__).run_bridge()

Behaviour (the union of what the copies did, plus what only the Node bridges had):

* The catalogue is **refreshed** when it is older than ``refresh_tools_s`` or when a call names an unknown tool (the old
  bridges listed once at start, so an app that started later or gained a tool stayed stale until a restart).
* **Per-tool timeout**: ``tool_timeouts`` (``{"pdf_*": 175}``) > the catalogue's ``x-timeout-s`` > ``default_timeout``; a
  ``wait_s`` argument stretches it to ``wait_s + 30`` s. Calls that outlast 10 s send ``report_progress`` **heartbeats** (when
  the client asked for progress) so clients that reset their timeout on progress keep waiting.
* A tool that is not read-only and **times out or loses the connection after sending** answers ``outcome_unknown`` (the write
  may have happened: read the state before retrying), like the Node ledger bridge. Before, a Python bridge gave an error
  indistinguishable from "nothing happened".
* Error envelopes of the app (``code``, ``hint``, ``issues``, ``details``, ``candidates``...) are forwarded; 401 says which token
  file was refused; a missing token file is not reported as a stopped app.
* ``httpx`` with ``trust_env=False`` (a ``HTTP_PROXY`` must never capture loopback), or ``urllib`` when httpx is missing.
* **Autostart** (:func:`ensure_running`): when nothing answers, a short-lived launcher starts ``python -m <package>`` and exits,
  so the app server is no longer a descendant of the MCP host. It has no console window, gets ``PORT_STRICT=1`` and no browser,
  logs to ``<data>/logs/<app>-app.log`` (rotated), and can be disabled with ``<APP>_BRIDGE_AUTOSTART=0``.
* ``mcp`` 1.x (``FastMCP``) and 2.x (``MCPServer``) are both supported; it is imported only by :meth:`CatalogBridge.build_server`.

Environment variables are derived from ``app`` (``"kafka"`` -> ``KAFKA_URL``, ``KAFKA_PORT``, ``KAFKA_TOKEN``,
``KAFKA_TOKEN_FILE``, ``KAFKA_BRIDGE_AUTOSTART``; ``env_prefix`` overrides) plus ``data_dir_env``.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Mapping, Optional, Sequence, Union
from urllib.parse import urlparse

from . import launch, modelq, net, proc, service as service_mod, tokens
from .appconfig import env_flag
from .waiting import clamp_wait

__all__ = ["CatalogBridge", "BridgeResult", "ensure_running", "bridge_token", "tool_timeout", "FORWARDED_KEYS"]

log = logging.getLogger("hoard_link.bridge")

# What an app's error envelope may carry that the caller (the model) should see.
FORWARDED_KEYS = ("error", "code", "hint", "issues", "details", "candidates", "key", "params")
_ANNOTATION_KEYS = ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
LOCAL_BRIDGE_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")

NOT_RUNNING = "Open {title} (python -m {package}) so the assistant can reach it."
NO_TOKEN = ("{title} is running, but this bridge has no access token at {path}. The app writes it as mcp-token in its data folder; "
            "point {prefix}_TOKEN_FILE at that file (the data folder is {data_dir_env} when the app was started with one).")
TOKEN_REFUSED = ("{title} is running but refused this bridge's token ({path}): the file belongs to another data folder. "
                 "Point {prefix}_TOKEN_FILE at the mcp-token of the running app's data folder.")
OUTCOME_UNKNOWN = ("No answer was received for {name}. The change may have been applied: read the current state before "
                   "repeating it.")


def _prefix_of(app: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", app.upper()).strip("_")


def tool_timeout(tool: Optional[Mapping[str, Any]], default: float, *, arguments: Optional[Mapping[str, Any]] = None,
                 overrides: Optional[Mapping[str, float]] = None) -> float:
    """Seconds the bridge waits for ``tool`` (a catalogue entry): ``overrides`` (exact names or ``fnmatch`` patterns) first, then
    the entry's ``x-timeout-s``, else ``default``; a numeric ``wait_s`` argument raises it to ``clamp_wait(wait_s) + 30``."""
    name = str((tool or {}).get("name") or "")
    value: Optional[float] = None
    for pattern, seconds in (overrides or {}).items():
        if pattern == name or fnmatch.fnmatchcase(name, pattern):
            value = float(seconds)
            break
    if value is None and tool:
        declared = tool.get("x-timeout-s")
        if declared is None and isinstance(tool.get("inputSchema"), Mapping):
            declared = tool["inputSchema"].get("x-timeout-s")
        try:
            value = float(declared) if declared is not None else None
        except (TypeError, ValueError):
            value = None
    base = value if value and value > 0 else float(default)
    wait = (arguments or {}).get("wait_s")
    if isinstance(wait, (int, float)) and not isinstance(wait, bool):
        base = max(base, clamp_wait(wait) + 30.0)
    return base


def bridge_token(app: str, data_dir: Union[str, "os.PathLike[str]", None] = None, *, token_env: Optional[str] = None,
                 token_file: Union[str, "os.PathLike[str]", None] = None, env_prefix: Optional[str] = None) -> str:
    """The token to send: ``$<APP>_TOKEN`` (or ``token_env``), else the file ``$<APP>_TOKEN_FILE`` / ``token_file`` /
    ``<data_dir>/mcp-token``. Re-read on every call (the app may have created or replaced it since). Raises
    ``FileNotFoundError`` (naming the file) when there is none, so a caller can say which file is missing."""
    prefix = env_prefix or _prefix_of(app)
    given = os.environ.get(token_env or f"{prefix}_TOKEN")
    if given and given.strip():
        return given.strip()
    path = Path(os.environ.get(f"{prefix}_TOKEN_FILE") or token_file or (Path(data_dir) / "mcp-token" if data_dir else "mcp-token"))
    value = tokens.read_token(path, min_len=16)
    if value is None:
        raise FileNotFoundError(str(path))
    return value


# ------------------------------------------------------------------------------------------------ autostart

_launch_lock = threading.Lock()
_children: dict[str, tuple[int, Optional[float]]] = {}


def _healthy(port: int, service: str, host: str = "127.0.0.1") -> bool:
    """The app answers ``/api/health`` as ``service``. Two tries with growing timeouts (a long check or render in flight must
    not look like a dead app) - but a port nobody listens on answers at once."""
    if net.can_listen(port, host):
        return False
    url = f"http://{host}:{port}/api/health"
    for timeout in (4.0, 8.0):
        data = net.fetch_health(url, timeout=timeout)
        if data is not None and data.get("service") == service:
            return True
    return False


def ensure_running(package: str, port: int, *, service: str, data_dir: Union[str, "os.PathLike[str]"], wait_s: float = 45.0,
                   env: Optional[Mapping[str, str]] = None, cwd: Union[str, "os.PathLike[str]", None] = None,
                   port_env: Optional[str] = None, log_name: Optional[str] = None, args: Sequence[str] = ()) -> bool:
    """True once ``service`` answers on ``port``; when it does not, start ``python -m <package>`` detached (no console window,
    ``PORT_STRICT=1``, no browser, ``<port_env>`` = ``port``) from ``cwd`` and wait up to ``wait_s`` seconds. Output goes to
    ``<data_dir>/logs/<log_name or service>-app.log``, rotated at 2 MB. Returns False when the child exits with an error or
    the wait runs out. One child per package per process; a second caller waits for the first."""
    if _healthy(port, service):
        return True
    logs = Path(data_dir) / "logs"
    key = f"{package}:{port}"
    with _launch_lock:
        child = _children.get(key)
        if child is None or not launch.process_alive(*child):
            logs.mkdir(parents=True, exist_ok=True)
            target = logs / f"{log_name or service.removesuffix('-hoard')}-app.log"
            service_mod.rotate_log(target)
            environment = {**os.environ, **{k: str(v) for k, v in (env or {}).items()}, port_env or "HOARD_PORT": str(port),
                           "PORT_STRICT": "1", "PYTHONUNBUFFERED": "1", "HOARD_NO_BROWSER": "1"}
            child_pid = launch.spawn_orphan([sys.executable, "-m", package, *args], str(cwd) if cwd else None,
                                            environment, target)
            created = launch.process_created(child_pid)
            if created is None:
                log.warning("%s exited before its process identity could be recorded; see %s (exit code unavailable)",
                            package, target)
                return False
            child = (child_pid, created)
            _children[key] = child
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        if _healthy(port, service):
            return True
        if not launch.process_alive(*child):
            log.warning("%s exited while starting; see %s (exit code unavailable)", package, target)
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.4)


# ------------------------------------------------------------------------------------------------ transport

class _ConnectFailed(Exception):
    """Nothing was listening: the request never reached the app."""


class _NoAnswer(Exception):
    """The request may have reached the app but no (complete) answer came back."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None


async def _post_httpx(url: str, payload: Any, headers: Mapping[str, str], timeout: float, client: Any = None) -> tuple[int, Any, str]:
    import httpx

    try:
        limits = httpx.Timeout(timeout, connect=min(10.0, timeout))
        if client is None:
            async with httpx.AsyncClient(timeout=limits, trust_env=False) as once:
                response = await once.post(url, json=payload, headers=dict(headers))
        else:
            # Share sockets, never credentials, cookies or the preceding tool's timeout.
            request = client.build_request("POST", url, json=payload, headers=dict(headers), timeout=limits)
            request.headers.pop("cookie", None)
            response = await client.send(request)
    except (httpx.ConnectError, httpx.ConnectTimeout) as error:
        raise _ConnectFailed(str(error)) from error
    except httpx.TimeoutException as error:
        raise _NoAnswer(f"timed out after {timeout:g} s", timed_out=True) from error
    except httpx.HTTPError as error:
        raise _NoAnswer(f"{type(error).__name__}: {error}") from error
    return response.status_code, _parse(response.content), response.text[:300]


def _post_urllib_blocking(url: str, payload: Any, headers: Mapping[str, str], timeout: float) -> tuple[int, Any, str]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json", **dict(headers)})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, _parse(raw), raw.decode("utf-8", "replace")[:300]
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, _parse(raw), raw.decode("utf-8", "replace")[:300]
    except urllib.error.URLError as error:
        reason = error.reason
        if isinstance(reason, (ConnectionRefusedError, ConnectionAbortedError)) or (isinstance(reason, OSError) and getattr(reason, "errno", None) in (111, 10061)):
            raise _ConnectFailed(str(reason)) from error
        if isinstance(reason, TimeoutError):
            raise _NoAnswer(f"timed out after {timeout:g} s", timed_out=True) from error
        raise _ConnectFailed(str(reason)) from error
    except TimeoutError as error:
        raise _NoAnswer(f"timed out after {timeout:g} s", timed_out=True) from error
    except OSError as error:
        raise _NoAnswer(f"{type(error).__name__}: {error}") from error


async def _post(url: str, payload: Any, headers: Mapping[str, str], timeout: float, client: Any = None) -> tuple[int, Any, str]:
    try:
        import httpx  # noqa: F401
    except ImportError:
        return await asyncio.to_thread(_post_urllib_blocking, url, payload, headers, timeout)
    return await _post_httpx(url, payload, headers, timeout, client)


def _get_blocking(url: str, timeout: float) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


# ------------------------------------------------------------------------------------------------ the bridge

@dataclass
class BridgeResult:
    """What one proxied call produced: MCP content parts (``{"type": "text", "text": ...}`` or an image part), whether it is an
    error, and the decoded body (None when there was none)."""

    content: list[dict[str, Any]]
    is_error: bool = False
    body: Any = None


#: Who makes one call, as the MCP client says it in the ``_meta`` of the request: a server answers many conversations at once
#: and each of them is a session of its own (docs/commons/accountable-agents.md).
CALL_META = {"hoard/agent": "HOARD_AGENT_ID", "hoard/session": "HOARD_AGENT_SESSION"}
_SAID: ContextVar[Mapping[str, str]] = ContextVar("bridge_call_identity", default={})


@contextmanager
def called_by(meta: Any) -> Iterator[None]:
    """While it lasts, :func:`agent_headers` tells who made the call whose ``_meta`` this is, before the environment."""
    if not isinstance(meta, Mapping):                                      # the SDK gives a model that keeps what it does not know
        meta = getattr(meta, "model_extra", None) or {}
    said = {name: str(meta[key]) for key, name in CALL_META.items() if isinstance(meta.get(key), str) and meta[key].strip()}
    token = _SAID.set(said)
    try:
        yield
    finally:
        _SAID.reset(token)


def agent_headers(env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """``X-Agent-Id`` / ``X-Agent-Session`` from ``HOARD_AGENT_ID`` / ``HOARD_AGENT_SESSION``: whoever launches the MCP
    server (an editor, a coding agent, the Hub) sets them so the app can tell which agent and which session a call came from
    (journal, reasons, undo of a whole session). ``HOARD_AGENT_MODE=propose`` (``X-Hoard-Mode``) keeps every write of that
    server apart as a proposal, and ``HOARD_PROPOSAL`` (``X-Hoard-Proposal``) names it (docs/commons/proposals.md).
    What the call itself says (:func:`called_by`) comes before the environment.
    Printable ASCII only, 80 / 120 characters at most; empty values are left out."""
    env = {**(os.environ if env is None else env), **_SAID.get()}
    out: dict[str, str] = {}
    for name, header, limit in (("HOARD_AGENT_ID", "X-Agent-Id", 80), ("HOARD_AGENT_SESSION", "X-Agent-Session", 120),
                                ("HOARD_AGENT_MODE", "X-Hoard-Mode", 20), ("HOARD_PROPOSAL", "X-Hoard-Proposal", 80)):
        value = "".join(c for c in str(env.get(name) or "") if " " <= c <= "~").strip()[:limit]
        if value:
            out[header] = value
    return out


def _text(payload: Any) -> dict[str, Any]:
    return {"type": "text", "text": payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)}


Progress = Callable[[float, str], Awaitable[None]]


class CatalogBridge:
    """A stdio MCP server whose tools are the running app's catalogue. See the module docstring; ``run_bridge()`` is the entry point.

    ``app`` short name (``"kafka"``); ``service`` the ``/api/health`` name (``"kafka-hoard"``); ``package`` what ``python -m`` starts;
    ``default_port``; ``data_dir_env`` the variable holding the data folder (default ``<data>`` is ``<root>/data``, ``root`` being the
    folder of ``mcp_server.py``: pass ``root=__file__``). ``token_env`` / ``token_file`` / ``url_file`` override where the token and
    the app's URL come from (``url_file`` is the ``data/url`` the app records; ``<APP>_URL`` wins over it). ``tool_timeouts``,
    ``default_timeout``, ``refresh_tools_s``, ``autostart``, ``image_content`` (a ``_image: {data, mime}`` in a result becomes an MCP
    image part, Lumiere's way), ``title`` (for messages), ``heartbeat_s``.

    ``local``: for an app whose tools need no running server. A callable that gives its ASGI application, asked once and only when
    the app is closed: the same route then answers in this process and nothing is started. Open or closed, a call leaves the same
    history, can be undone and may be asked to propose instead of writing."""

    def __init__(self, *, app: str, service: str, package: str, default_port: int, data_dir_env: Optional[str] = None,
                 token_env: Optional[str] = None, token_file: Union[str, "os.PathLike[str]", None] = None,
                 url_file: Union[str, "os.PathLike[str]", None] = None, default_timeout: float = 90.0, autostart: bool = True,
                 refresh_tools_s: float = 60.0, tool_timeouts: Optional[Mapping[str, float]] = None, image_content: bool = False,
                 title: Optional[str] = None, env_prefix: Optional[str] = None, root: Union[str, "os.PathLike[str]", None] = None,
                 heartbeat_s: float = 10.0, base_url: Optional[str] = None, instructions: str = "",
                 local: Optional[Callable[[], Any]] = None) -> None:
        self.app = app
        self.service = service
        self.package = package
        self.default_port = int(default_port)
        self.data_dir_env = data_dir_env
        self.token_env = token_env
        self.token_file = token_file
        self.url_file = url_file
        self.default_timeout = float(default_timeout)
        self.autostart = autostart and local is None
        self.local = local
        self._local_app: Any = None
        self.refresh_tools_s = float(refresh_tools_s)
        self.tool_timeouts = dict(tool_timeouts or {})
        self.image_content = image_content
        self.title = title or service
        self.prefix = env_prefix or _prefix_of(app)
        self.heartbeat_s = float(heartbeat_s)
        self._base_url = base_url
        self.instructions = instructions
        self.skills: list[dict[str, Any]] = []
        self._shelf_obj: Any = None
        self._local_skills = False
        if root is None:
            root = sys.argv[0] if sys.argv and sys.argv[0] else os.getcwd()
        root_path = Path(root).resolve()
        self.root = root_path.parent if root_path.is_file() or root_path.suffix else root_path
        self._catalog: list[dict[str, Any]] = []
        self._fetched_at: Optional[float] = None
        self._refresh_lock: Optional[asyncio.Lock] = None
        self._session_client: ContextVar[Any] = ContextVar("bridge_session_client", default=None)

    @asynccontextmanager
    async def _stdio_lifespan(self, server: Any):
        """One pool per running server, separate from the prefetch loop and direct calls."""
        try:
            import httpx
        except ImportError:
            yield None
            return
        async with httpx.AsyncClient(trust_env=False) as client:
            token = self._session_client.set(client)
            try:
                yield None
            finally:
                self._session_client.reset(token)

    # ----- where things are
    @property
    def data_dir(self) -> Path:
        configured = os.environ.get(self.data_dir_env) if self.data_dir_env else None
        return Path(configured) if configured else self.root / "data"

    @property
    def base_url(self) -> str:
        if self._base_url:
            return self._base_url.rstrip("/")
        env = os.environ.get(f"{self.prefix}_URL")
        if env and env.strip():
            return env.strip().rstrip("/")
        recorded = tokens.read_url(self.url_file) if self.url_file else None
        if recorded:
            return recorded.rstrip("/")
        port = os.environ.get(f"{self.prefix}_PORT")
        return f"http://127.0.0.1:{int(port) if port and port.isdigit() else self.default_port}"

    @property
    def port(self) -> int:
        return urlparse(self.base_url).port or self.default_port

    def check_local(self) -> None:
        parsed = urlparse(self.base_url)
        if parsed.scheme != "http" or parsed.hostname not in LOCAL_BRIDGE_HOSTS:
            raise SystemExit("The MCP bridge only connects to the local server.")

    def token(self) -> str:
        return bridge_token(self.app, self.data_dir, token_env=self.token_env, token_file=self.token_file, env_prefix=self.prefix)

    def autostart_enabled(self) -> bool:
        """Whether a call may start the app when it is down. ``<APP>_BRIDGE_AUTOSTART`` decides when set; otherwise the
        app's own manifest does: an app that declares ``"x-family": {"auto_start": false}`` (one that opens a device, say)
        is only ever started by the person, so a stray tool call or a catalogue read never wakes it."""
        return bool(self.autostart) and env_flag(f"{self.prefix}_BRIDGE_AUTOSTART", self._manifest_autostart())

    def _manifest_autostart(self) -> bool:
        cached = getattr(self, "_manifest_autostart_value", None)
        if cached is None:
            cached = True
            for folder in (self.root, *list(self.root.parents)[:2]):
                manifest = folder / "faustus-plugin.json"
                if not manifest.is_file():
                    continue
                try:
                    family = json.loads(manifest.read_text(encoding="utf-8")).get("x-family")
                except (OSError, ValueError):
                    family = None
                if isinstance(family, dict) and family.get("auto_start") is False:
                    cached = False
                break
            self._manifest_autostart_value = cached
        return cached

    def message(self, template: str, **extra: Any) -> str:
        return template.format(title=self.title, package=self.package, prefix=self.prefix, data_dir_env=self.data_dir_env or "the data folder variable",
                               path=self._token_path(), **extra)

    def _token_path(self) -> str:
        return os.environ.get(f"{self.prefix}_TOKEN_FILE") or str(self.token_file or self.data_dir / "mcp-token")

    # ----- the app side (blocking helpers run in a thread)
    def healthy(self) -> bool:
        return _healthy(self.port, self.service)

    def start_app(self, wait_s: float = 45.0) -> bool:
        """Start the app unless it is up (or autostart is off); True once it answers."""
        if self.healthy():
            return True
        if not self.autostart_enabled():
            return False
        return ensure_running(self.package, self.port, service=self.service, data_dir=self.data_dir, wait_s=wait_s,
                              cwd=self.root, port_env=f"{self.prefix}_PORT", log_name=self.app)

    # ----- the catalogue
    async def fetch_catalog(self) -> list[dict[str, Any]]:
        """Fetch ``/api/agent/tools`` now (raises on failure)."""
        if self.local is not None and not await asyncio.to_thread(self.healthy):
            _, data, _ = await self._here("GET", "/api/agent/tools")
        else:
            data = await asyncio.to_thread(_get_blocking, f"{self.base_url}/api/agent/tools", 10.0)
        tools = data.get("tools") if isinstance(data, dict) else None
        if not isinstance(tools, list):
            raise ValueError("the app's /api/agent/tools did not return a tool list")
        self._catalog = [t for t in tools if isinstance(t, dict) and t.get("name")]
        if isinstance(data, dict) and isinstance(data.get("instructions"), str):
            self.instructions = data["instructions"]
        self.skills = [s for s in (data.get("skills") or []) if isinstance(s, dict) and s.get("slug")] if isinstance(data, dict) else []
        self._own_skills()
        self._fetched_at = time.monotonic()
        return self._catalog

    def _shelf(self) -> Any:
        """The app's skills shelf as this bridge reads it from the folder its token is in (None when there is no manifest, under
        pytest, or with HOARD_SKILLS=0). It only reads: the app and the hub keep the copies."""
        if self._shelf_obj is None:
            self._shelf_obj = False
            try:
                from . import skills as _skills
                manifest = next((p / "faustus-plugin.json" for p in (self.root, *list(self.root.parents)[:2]) if (p / "faustus-plugin.json").is_file()), None)
                off = ("pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ          # also the bridges an app's tests start
                       or os.environ.get("HOARD_SKILLS", "1").strip().lower() in ("0", "false", "no", "off"))
                if manifest is not None and not off:
                    self._shelf_obj = _skills.Shelf(self.app, lambda: Path(self._token_path()).parent, _skills.wants_of(manifest), max_age_s=float("inf"))
                    self._shelf_obj._checked = time.monotonic()        # never looks the library up from here
            except Exception:  # noqa: BLE001
                self._shelf_obj = False
        return self._shelf_obj or None

    def _own_skills(self) -> None:
        """An app whose own tool list does not hand out skills (it does not use the shared agent router) still gives its
        agents the ones on its shelf: the bridge adds the tools, the instructions and the prompts itself."""
        self._local_skills = False
        names = {str(t.get("name")) for t in self._catalog}
        shelf = self._shelf()
        if self.skills or shelf is None or "skills_list" in names:
            return
        try:
            carried = shelf.list(refresh=False)
        except Exception:  # noqa: BLE001
            carried = []
        if not carried:
            return
        self._local_skills = True
        self.skills = carried
        self._catalog = self._catalog + [e for e in shelf.catalog() if e["name"] not in names and e["name"] != "skills_refresh"]
        extra = shelf.instructions(carried)
        if extra and "Skills." not in (self.instructions or ""):
            self.instructions = (self.instructions or "") + ("\n\n" if self.instructions else "") + extra

    async def tools(self, *, force: bool = False) -> list[dict[str, Any]]:
        """The catalogue, refreshed when ``force`` or older than ``refresh_tools_s``. A failed refresh keeps the last good one;
        with none yet it raises (after trying to start the app)."""
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        stale = self._fetched_at is None or force or (time.monotonic() - self._fetched_at) > self.refresh_tools_s
        if not stale:
            return self._catalog
        async with self._refresh_lock:
            fresh = self._fetched_at is not None and not force and (time.monotonic() - self._fetched_at) <= self.refresh_tools_s
            if fresh:
                return self._catalog
            try:
                return await self.fetch_catalog()
            except Exception as first:  # noqa: BLE001
                if self._catalog:
                    log.warning("could not refresh the tool list (%s); using the last one", first)
                    self._fetched_at = time.monotonic() - self.refresh_tools_s + 5.0       # try again soon, not on every call
                    return self._catalog
                if await asyncio.to_thread(self.start_app):
                    return await self.fetch_catalog()
                raise

    async def list_tools(self) -> list[dict[str, Any]]:
        """The catalogue entries (``{name, description, inputSchema, annotations}``), refreshed when stale."""
        return await self.tools()

    async def call_tool(self, name: str, arguments: Optional[Mapping[str, Any]] = None, progress: Optional[Progress] = None) -> BridgeResult:
        """Alias of :meth:`call`."""
        return await self.call(name, arguments, progress)

    def tool_meta(self, name: str) -> Optional[dict[str, Any]]:
        return next((t for t in self._catalog if t.get("name") == name), None)

    # ----- one call
    async def call(self, name: str, arguments: Optional[Mapping[str, Any]] = None, progress: Optional[Progress] = None) -> BridgeResult:
        """Proxy ``name(arguments)`` to the app and shape the answer as MCP content. Never raises."""
        arguments = dict(arguments or {})
        if getattr(self, "_local_skills", False) and name in ("skills_list", "skill_read", "skills_library", "skills_assign"):
            try:
                body = await asyncio.to_thread(self._shelf().call, name, arguments)
                return BridgeResult(content=[_text(body)], body=body)
            except (KeyError, ValueError) as error:
                body = {"error": str(error.args[0]) if error.args else str(error), "code": "not_found" if isinstance(error, KeyError) else "invalid"}
                return BridgeResult(content=[_text(body)], is_error=True, body=body)
        try:
            if self.tool_meta(name) is None:
                try:
                    await self.tools(force=True)
                except Exception:  # noqa: BLE001 - the app may be down; the call below starts it
                    pass
                if self._catalog and self.tool_meta(name) is None:
                    return self._error({"error": f"Unknown tool: {name}", "code": "unknown_tool"})
            else:
                try:
                    await self.tools()
                except Exception:  # noqa: BLE001
                    pass
            return await self._call(name, arguments, progress, retry=True)
        except Exception as error:  # noqa: BLE001 - keep the bridge alive on any failure
            log.exception("bridge call %s failed", name)
            return self._error({"error": f"{type(error).__name__}: {error}"})

    def _error(self, body: Mapping[str, Any]) -> BridgeResult:
        return BridgeResult([_text(dict(body))], True, dict(body))

    async def _call(self, name: str, arguments: dict[str, Any], progress: Optional[Progress], retry: bool) -> BridgeResult:
        meta = self.tool_meta(name)
        read_only = bool(((meta or {}).get("annotations") or {}).get("readOnlyHint"))
        timeout = tool_timeout(meta or {"name": name}, self.default_timeout, arguments=arguments, overrides=self.tool_timeouts)
        here = self.local is not None and not await asyncio.to_thread(self.healthy)
        try:
            token = "" if here else self.token()
        except FileNotFoundError:
            here = here or self.local is not None
            token = ""
        if not token and not here:
            # A missing token is not a stopped app: say which file is missing instead of offering to start it.
            if await asyncio.to_thread(self.healthy):
                return self._error({"error": self.message(NO_TOKEN), "code": "no_token"})
            if retry and await asyncio.to_thread(self.start_app):
                return await self._call(name, arguments, progress, retry=False)
            return self._error({"error": self.message(NOT_RUNNING), "code": "not_running"})
        beat = asyncio.create_task(self._heartbeat(name, progress)) if progress is not None else None
        try:
            who = agent_headers()
            payload: dict[str, Any] = {"name": name, "arguments": arguments}
            if who.get("X-Agent-Id"):
                payload["caller"] = who["X-Agent-Id"]            # apps that predate the headers still log who called
            headers = {"Authorization": f"Bearer {token}", **who, **modelq.passing()}
            if not here:
                try:
                    status, body, raw = await _post(f"{self.base_url}/api/agent/call", payload, headers, timeout, self._session_client.get())
                except _ConnectFailed:
                    if self.local is None:
                        raise
                    here = True                                      # closed between the question and the call: nothing was sent
                else:
                    here = self.local is not None and status == 401      # the one on that port keeps its data in another folder
            if here:
                headers.pop("Authorization")
                status, body, raw = await self._here("POST", "/api/agent/call", payload, headers)
        except _ConnectFailed:
            if retry and await asyncio.to_thread(self.start_app):
                return await self._call(name, arguments, progress, retry=False)
            return self._error({"error": self.message(NOT_RUNNING), "code": "not_running"})
        except _NoAnswer as error:
            if not read_only:
                return self._error({"error": self.message(OUTCOME_UNKNOWN, name=name), "code": "outcome_unknown", "status": "outcome_unknown",
                                    "outcome_unknown": True, "reconcile_action": "read_current_state_before_retry"})
            return self._error({"error": f"The app did not answer {name}: {error}", "code": "timeout" if error.timed_out else "no_answer"})
        finally:
            if beat is not None:
                beat.cancel()
        return self._shape(status, body, raw)

    async def _here(self, method: str, path: str, payload: Any = None, headers: Optional[Mapping[str, str]] = None) -> tuple[int, Any, str]:
        """The app's own route, answered in this process (``local``). No time limit of its own: the client has one."""
        if self._local_app is None:
            self._local_app = await asyncio.to_thread(self.local)        # type: ignore[arg-type]
        data = b"" if payload is None else json.dumps(payload).encode("utf-8")
        given = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json", "Content-Length": str(len(data)), **dict(headers or {})}
        scope = {"type": "http", tokens.IN_PROCESS: True, "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": method, "scheme": "http", "path": path,
                 "raw_path": path.encode(), "query_string": b"", "root_path": "", "client": ("127.0.0.1", 0), "server": ("127.0.0.1", self.port),
                 "headers": [(k.lower().encode("latin-1"), v.encode("latin-1", "replace")) for k, v in given.items()]}
        status, parts, asked = 500, [], False
        finished = asyncio.Event()

        async def receive() -> dict[str, Any]:
            nonlocal asked
            if asked:
                await finished.wait()                                    # a listener for the end of the connection
                return {"type": "http.disconnect"}
            asked = True
            return {"type": "http.request", "body": data, "more_body": False}

        async def send(message: Mapping[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            elif message["type"] == "http.response.body":
                parts.append(message.get("body", b""))
                if not message.get("more_body"):
                    finished.set()

        await self._local_app(scope, receive, send)
        raw = b"".join(parts)
        return status, _parse(raw), raw.decode("utf-8", "replace")[:300]

    def _shape(self, status: int, body: Any, raw: str) -> BridgeResult:
        if status == 401:
            return self._error({"error": self.message(TOKEN_REFUSED), "code": "token_refused"})
        if status >= 400:
            detail = {k: v for k, v in body.items() if k in FORWARDED_KEYS} if isinstance(body, dict) else {}
            detail.setdefault("error", (raw.strip()[:200] if body is None and raw.strip() else f"Error {status}"))
            return self._error(detail)
        if body is None and raw.strip() != "null":
            return self._error({"error": f"The app answered with something that is not JSON (HTTP {status}): {raw.strip()[:200]}",
                                "code": "bad_response"})
        content: list[dict[str, Any]] = []
        image = body.pop("_image", None) if (self.image_content and isinstance(body, dict)) else None
        content.append(_text(body))
        if isinstance(image, dict) and image.get("data"):
            # a frame the assistant asked to look at travels as a picture, not as a path it may not be allowed to open
            content.append({"type": "image", "data": image["data"], "mimeType": image.get("mime") or image.get("mimeType") or "image/jpeg"})
        return BridgeResult(content, False, body)

    async def _heartbeat(self, name: str, progress: Optional[Progress]) -> None:
        beats = 0
        try:
            while progress is not None:
                await asyncio.sleep(self.heartbeat_s)
                beats += 1
                try:
                    await progress(float(beats), f"{name} is still running...")
                except Exception:  # noqa: BLE001 - a client that cannot take progress must not break the call
                    return
        except asyncio.CancelledError:
            pass

    # ----- the MCP server
    def build_server(self) -> Any:
        """The ``mcp`` server object (``FastMCP`` of mcp 1.x or ``MCPServer`` of 2.x) wired to this bridge. ``mcp`` is imported here."""
        core = self
        try:
            from mcp.server.fastmcp import FastMCP as Base  # mcp 1.x
            version = 1
        except ImportError:
            from mcp.server.mcpserver import MCPServer as Base  # type: ignore[no-redef]  # mcp 2.x
            version = 2
        from mcp.types import CallToolResult, ImageContent, TextContent, Tool as MCPTool, ToolAnnotations
        structured_result = any(name == "structuredContent" or field.alias == "structuredContent"
                                for name, field in CallToolResult.model_fields.items())

        def to_tool(entry: Mapping[str, Any]) -> Any:
            annotations = {k: v for k, v in (entry.get("annotations") or {}).items() if k in _ANNOTATION_KEYS}
            schema = entry.get("inputSchema") or {"type": "object"}
            if "x-timeout-s" in entry:
                # MCP 1.x keeps Tool extras; 2.x filters them on the wire.
                # Preserve the existing JSON Schema fallback as well.
                schema = {**schema, "x-timeout-s": entry["x-timeout-s"]}
            return MCPTool(name=entry["name"], description=entry.get("description") or "", inputSchema=schema,
                           annotations=ToolAnnotations(**annotations) if annotations else None,
                           **({"x-timeout-s": entry["x-timeout-s"]} if "x-timeout-s" in entry else {}))

        def to_result(result: BridgeResult) -> Any:
            parts = [TextContent(type="text", text=p["text"]) if p["type"] == "text"
                     else ImageContent(type="image", data=p["data"], mimeType=p["mimeType"]) for p in result.content]
            body: dict[str, Any] = {"content": parts, "isError": result.is_error}
            if structured_result and isinstance(result.body, dict):
                body["structuredContent"] = result.body
            return CallToolResult.model_validate(body)

        async def skill_prompts() -> list[Any]:
            """The app's skills as prompts: an agent's person can call one up by name."""
            from mcp.types import Prompt
            await core.tools()
            return [Prompt(name=f"skill-{s['slug']}", description=str(s.get("description") or "")[:900]) for s in core.skills]

        async def skill_prompt(name: str) -> Any:
            from mcp.types import GetPromptResult, PromptMessage
            result = await core.call("skill_read", {"slug": str(name).removeprefix("skill-")})
            body = result.body if isinstance(result.body, dict) else {}
            if result.is_error or not body.get("text"):
                raise ValueError(str(body.get("error") or f"No skill called {name}."))
            procedure = str(body["text"])
            if procedure.startswith("---") and "\n---" in procedure[3:]:
                procedure = procedure[procedure.index("\n---", 3) + 4:].lstrip("\n")       # the front matter is for the library
            text = f"Follow this procedure with the tools of {core.service}.\n\n{procedure}"
            return GetPromptResult(description=str(body.get("name") or name),
                                   messages=[PromptMessage(role="user", content=TextContent(type="text", text=text))])

        if version == 1:
            class Server(Base):  # type: ignore[misc, valid-type]
                def _setup_handlers(self) -> None:
                    super()._setup_handlers()
                    from mcp.types import CallToolRequest, ServerResult

                    async def typed_call(request: Any) -> Any:
                        return ServerResult(await self.call_tool(request.params.name, request.params.arguments or {}))

                    # SDK1.9's call_tool decorator accepts an iterable, rebuilds
                    # CallToolResult and forces isError=False. Its native typed
                    # dispatcher preserves the full protocol result instead.
                    # This same dispatcher contract is retained by SDK1.30.
                    self._mcp_server.request_handlers[CallToolRequest] = typed_call

                async def list_tools(self) -> list[Any]:
                    return [to_tool(t) for t in await core.tools()]

                async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
                    context = self.get_context()
                    with _asked_for(context):
                        return to_result(await core.call(name, arguments, _progress_of(context)))

                async def list_prompts(self) -> list[Any]:
                    return await skill_prompts()

                async def get_prompt(self, name: str, arguments: Optional[dict[str, Any]] = None) -> Any:
                    return await skill_prompt(name)
        else:
            class Server(Base):  # type: ignore[no-redef, misc, valid-type]
                async def list_tools(self) -> list[Any]:
                    return [to_tool(t) for t in await core.tools()]

                async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
                    with _asked_for(context):
                        return to_result(await core.call(name, arguments, _progress_of(context)))

                async def list_prompts(self, *args: Any, **kwargs: Any) -> list[Any]:
                    return await skill_prompts()

                async def get_prompt(self, name: str, arguments: Optional[dict[str, Any]] = None, *args: Any, **kwargs: Any) -> Any:
                    return await skill_prompt(name)

        options = {"lifespan": self._stdio_lifespan} if version == 1 else {}
        return Server(name=self.service, instructions=self.instructions or None, **options)

    def run_bridge(self) -> None:
        """Entry point: check the URL is local, make sure the app is up (autostart), read the catalogue, serve over stdio.
        Exits with a message naming what to open when the app cannot be reached."""
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr)  # stdout belongs to the protocol
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self.check_local()
        try:
            asyncio.run(self._prefetch())
        except Exception as error:  # noqa: BLE001
            raise SystemExit(f"{self.message(NOT_RUNNING)} ({error})") from error
        self.build_server().run(transport="stdio")

    async def _prefetch(self) -> None:
        await asyncio.to_thread(self.start_app)
        await self.fetch_catalog()


@contextmanager
def _asked_for(context: Any) -> Iterator[None]:
    """Who makes this call and who waits for it, when the client says it (``_meta``): the app keeps it as of that agent and
    session, and what it asks the model for it is served as theirs."""
    try:
        meta = context.request_context.meta
    except (AttributeError, ValueError, LookupError):
        meta = None
    with called_by(meta), modelq.incoming(modelq.of_meta(meta)):
        yield


def _progress_of(context: Any) -> Optional[Progress]:
    """``context.report_progress`` as a ``(beat, message)`` coroutine function, or None without a context."""
    if context is None or not hasattr(context, "report_progress"):
        return None

    async def progress(beat: float, message: str) -> None:
        await context.report_progress(beat, None, message)

    return progress
