#!/usr/bin/env python3
"""faustus_run.py — one turn of the Faustus agent from a terminal or a script.

Talks to a running Faustus server (the same `/api/chat_stream` the app uses),
so the turn gets everything the app gives it: the tool gates, the harness
checks, memory, skills, the model router, sub-agents.

    python scripts/faustus_run.py -p "Fix the failing test in tests/test_x.py" \\
        --workspace D:/code/proj --json > run.ndjson

    echo "summarise README.md" | python scripts/faustus_run.py -p - --workspace .

New chats can select an owned native project with --project-id. Without it,
an exact unique --workspace match inherits the project automatically. Resumed
chats retain their existing project and coordination identity. --agent-id is
an optional owner configuration for a new chat, using the project's saved
coordination scope. The CLI does not send actor/grant fields in the chat form;
the native runtime supplies the saved coordination context.

Output:
  * default: the answer text on stdout, a one-line summary on stderr.
  * --json: NDJSON on stdout. First record `{"type": "run_start", ...}`, then
    every event of the turn as the app receives it (`--events` narrows them),
    then `{"type": "run_summary", ...}` with the answer, the tools run, the
    rounds, the usage (prompt cache included) and why it stopped.

Approvals: without --approve a tool that needs approval stops the run (exit 2)
and the summary carries the card, so a script can decide and resume it with
--session S --resume-approval ID. With --approve every card of the run is
approved for the task (the app's "allow for this task"), up to --max-legs.

Use --no-timeout to disable the total deadline, --idle-timeout SECONDS to stop
only after inactivity (heartbeat/ping events do not count as progress), and
--max-legs 0 for unlimited approval continuations. Existing defaults remain.

Deadline: --timeout is the whole run's wall clock, not an idle limit between
reads — a stream that keeps sending progress or heartbeats still ends at it.
On expiry the CLI asks the app to cancel exactly the run it was reading, by
that run's own X-Odysseus-Run-Id, and the summary's `cancel` record repeats
what the app answered: `stopped` is true only when it confirmed. With no run
identity known, no stop is requested and `reason` says `run_id_unknown`; the
CLI never claims a run it did not see stopped.
Cancellation has a separate, bounded two-second cleanup allowance. A setup
request already sent at expiry may have an unknown outcome; it is not retried.

Exit codes: 0 answered, 1 error, 2 stopped on an approval, 3 timed out.

Environment: FAUSTUS_URL (default http://127.0.0.1:7000), FAUSTUS_API_TOKEN
(a token with the `sessions` scope) or FAUSTUS_USER/FAUSTUS_PASS (sign-in),
FAUSTUS_MODEL, FAUSTUS_ENDPOINT_URL, FAUSTUS_RUN_INPUT_TOKEN_BUDGET (optional
per-turn input cap; --input-token-budget takes precedence).
"""
from __future__ import annotations

import argparse
import http.cookiejar
import itertools
import json
import math
import os
import queue
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional

EXIT_OK, EXIT_ERROR, EXIT_APPROVAL, EXIT_TIMEOUT = 0, 1, 2, 3

#: `--events tools`: the events a script usually wants, without the token
#: deltas.
TOOL_EVENTS = {"tool_start", "tool_output", "tool_progress", "ask_user", "harness_check", "round_info",
               "error", "cancelled", "metrics", "usage", "subagent", "harness_summary"}


class DeadlineExceeded(TimeoutError):
    """The run's whole budget ran out while its stream was still open."""


def _within_deadline(call: Callable[[], Any], deadline: float,
                     close_late: Optional[Callable[[Any], None]] = None) -> Any:
    """Bound an HTTP operation even if its peer keeps trickling bytes.

    Socket timeouts are idle limits. Daemon readers do not hold CLI exit open;
    a late stream response is closed, never retried or mistaken for a run we
    observed. A request already sent can have an unknown server-side outcome.
    """
    left = deadline - time.monotonic()
    if left <= 0:
        raise DeadlineExceeded("the run deadline expired")
    results: "queue.Queue" = queue.Queue(maxsize=1)

    def read() -> None:
        try:
            if time.monotonic() >= deadline:
                raise DeadlineExceeded("the run deadline expired before dispatch")
            results.put((True, call()))
        except BaseException as exc:
            results.put((False, exc))

    threading.Thread(target=read, name="faustus-run-http", daemon=True).start()
    try:
        ok, value = results.get(timeout=max(0, deadline - time.monotonic()) if math.isfinite(deadline) else None)
    except queue.Empty:
        if close_late:
            def discard() -> None:
                ok, value = results.get()
                if ok:
                    close_late(value)
            threading.Thread(target=discard, name="faustus-run-late-response", daemon=True).start()
        raise DeadlineExceeded("the run deadline expired; an in-flight request may have completed") from None
    if not ok:
        raise value
    return value


class InactivityExceeded(TimeoutError):
    """No turn event arrived within the configured inactivity allowance."""


class TurnStream:
    """One open `/api/chat_stream` response of a leg.

    Reads on a helper thread and hands the events over a queue: urllib's
    `timeout` bounds a single socket operation, so a stream that keeps sending
    data (or heartbeats) resets it for ever. The caller waits here against the
    run's own absolute deadline instead, which an alive stream cannot extend.
    """

    def __init__(self, response: Any, deadline: float, idle_timeout: float = 0):
        self._response = response
        self._deadline = deadline
        self._idle_timeout = idle_timeout
        self._last_event = time.monotonic()
        self._events: "queue.Queue" = queue.Queue()
        self._closed = threading.Event()
        #: the run this response streams, as the app named it; the fencing
        #: token a stop for this leg must carry.
        self.run_id: Optional[str] = response.headers.get("X-Odysseus-Run-Id") or None
        threading.Thread(target=self._pump, name="faustus-run-stream", daemon=True).start()

    def _pump(self) -> None:
        try:
            for raw in self._response:
                if self._closed.is_set():
                    return
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    self._events.put(("end", None))
                    return
                try:
                    ev = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    if ev.get("type") not in ("heartbeat", "ping", "keepalive") and not ev.get("heartbeat"):
                        self._last_event = time.monotonic()
                    self._events.put(("event", ev))
            self._events.put(("error", ConnectionError("Faustus closed the stream before its terminal event")))
        except BaseException as exc:  # noqa: BLE001 - the caller decides what it means
            self._events.put(("error", exc))
        finally:
            self._response.close()

    def events(self) -> Iterable[Dict[str, Any]]:
        while True:
            left = self._deadline - time.monotonic()
            if left <= 0:
                raise DeadlineExceeded("the run deadline expired with its stream still open")
            idle_left = self._idle_timeout - (time.monotonic() - self._last_event) if self._idle_timeout else math.inf
            wait = min(left, idle_left)
            if idle_left <= 0:
                raise InactivityExceeded(f"no turn events for {self._idle_timeout:g} seconds")
            try:
                kind, payload = self._events.get(timeout=wait if math.isfinite(wait) else None)
            except queue.Empty:
                continue
            if kind == "event":
                yield payload
            elif kind == "end":
                return
            else:
                raise payload

    def close(self) -> None:
        """Let go of the response. The app detaches a run from its stream, so
        this alone stops nothing: `cancel_run` is what asks for that."""
        self._closed.set()
        # HTTPResponse.close takes the reader's lock. A partial line that keeps
        # trickling can otherwise block cancellation indefinitely on that lock.
        def release() -> None:
            try:
                self._response.close()
            except Exception:
                pass
        threading.Thread(target=release, name="faustus-run-close", daemon=True).start()


class Client:
    def __init__(self, base: str, user: Optional[str] = None, password: Optional[str] = None,
                 token: Optional[str] = None, deadline: Optional[float] = None):
        self.base = base.rstrip("/")
        self.deadline = deadline
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        if token:
            # An API token with the `sessions` scope (Settings › API tokens):
            # no password in the environment.
            self._opener.addheaders = [("Authorization", f"Bearer {token}")]
        elif user:
            self.post_json("/api/auth/login", {"username": user, "password": password or ""})

    def post_json(self, path: str, body: Dict[str, Any], timeout: float = 30,
                  headers: Optional[Dict[str, str]] = None, deadline: Optional[float] = None) -> Any:
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
        return self._request_json(req, timeout, deadline)

    def _request_json(self, req: Any, timeout: float, deadline: Optional[float] = None) -> Any:
        end = deadline if deadline is not None else self.deadline
        def read() -> Any:
            with self._opener.open(req, timeout=timeout) as response:
                return _json_or_raw(response.read())
        return read() if end is None else _within_deadline(read, end)

    def get_json(self, path: str, timeout: float = 30) -> Any:
        return self._request_json(urllib.request.Request(self.base + path), timeout)

    def default_route(self) -> Dict[str, str]:
        """The app's default chat model as the composer would send it: a new
        chat opened with no model is refused ("No model selected"), so a run
        without --model uses Settings' default. Empty when it cannot be read."""
        try:
            settings = self.get_json("/api/auth/settings") or {}
            model = str(settings.get("default_model") or "")
            wanted = str(settings.get("default_endpoint_id") or "")
            if not model:
                return {}
            items = (self.get_json("/api/models?background=false", timeout=60) or {}).get("items") or []
            for item in items:
                if not isinstance(item, dict) or item.get("model_type") not in (None, "llm"):
                    continue
                if model in [str(m) for m in (item.get("models") or [])] and (
                        not wanted or str(item.get("endpoint_id") or "") == wanted):
                    return {"model": model, "endpoint_url": str(item.get("url") or "")}
        except DeadlineExceeded:
            raise
        except Exception:  # noqa: BLE001 - the server then says what is missing
            return {}
        return {}

    def post_form(self, path: str, form: Dict[str, Any], timeout: float = 30) -> Any:
        body = urllib.parse.urlencode({k: v for k, v in form.items() if v is not None}).encode()
        return self._request_json(urllib.request.Request(self.base + path, data=body, method="POST"), timeout)

    def put_json(self, path: str, body: Dict[str, Any], timeout: float = 30) -> Any:
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="PUT",
                                     headers={"Content-Type": "application/json"})
        return self._request_json(req, timeout)

    def open_stream(self, form: Dict[str, Any], timeout: Optional[float], deadline: float,
                    idle_timeout: float = 0) -> TurnStream:
        """Start one leg; `timeout` bounds opening it, `deadline` (monotonic)
        bounds reading it."""
        body = urllib.parse.urlencode({k: v for k, v in form.items() if v is not None}).encode()
        req = urllib.request.Request(self.base + "/api/chat_stream", data=body, method="POST")
        idle_deadline = time.monotonic() + idle_timeout if idle_timeout else math.inf
        try:
            response = _within_deadline(lambda: self._opener.open(req, timeout=timeout),
                                        min(deadline, idle_deadline), close_late=lambda late: late.close())
        except DeadlineExceeded as exc:
            if idle_deadline < deadline:
                raise InactivityExceeded(f"no turn events for {idle_timeout:g} seconds") from exc
            raise
        return TurnStream(response, deadline, idle_timeout)


def _json_or_raw(raw: bytes) -> Any:
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text}


def read_prompt(value: str) -> str:
    if value == "-":
        return sys.stdin.read().strip()
    if value.startswith("@"):
        with open(value[1:], encoding="utf-8-sig") as f:
            return f.read().strip()
    return value


def select_project(client: Client, args) -> Optional[Dict[str, Any]]:
    """Select only an owned native project; never move an existing chat."""
    if args.session:
        try:
            project = (client.get_json("/api/projects/resolve/session/" + urllib.parse.quote(args.session, safe="")) or {}).get("project")
        except urllib.error.HTTPError as exc:
            if not args.project_id and not args.agent_id and exc.code in (403, 404):
                return None  # Legacy callers still resume without moving the chat.
            raise
        if args.project_id and (not project or project.get("id") != args.project_id):
            raise RuntimeError("The resumed chat is not attached to that project; its project will not be changed.")
        return project
    if args.project_id:
        project = client.get_json("/api/projects/" + urllib.parse.quote(args.project_id, safe=""))
        if not isinstance(project, dict) or not project.get("id") or not project.get("enabled", True):
            raise RuntimeError("The selected project is unavailable or disabled.")
        return project
    if not args.workspace:
        return None
    try:
        projects = client.get_json("/api/projects")
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 404):
            raise
        args.project_warnings.append("Project lookup is unavailable; continuing with the supplied workspace without project inheritance.")
        return None
    canonical = lambda path: os.path.normcase(os.path.realpath(os.path.abspath(path)))
    matches = [p for p in projects if isinstance(p, dict) and p.get("enabled", True)
               and p.get("workspace") and canonical(p["workspace"]) == canonical(args.workspace)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        args.project_warnings.append("Several projects use this exact workspace; continuing without selecting one. Use --project-id to choose.")
    return None


def select_agent_identity(client: Client, args, session: str, project: Optional[Dict[str, Any]]) -> None:
    """An explicit owner configuration, using only the project's saved scope."""
    if not args.agent_id:
        return
    if not re.fullmatch(r"faustus(?:[-_][a-z0-9][a-z0-9_-]{0,38})?", args.agent_id):
        raise RuntimeError("--agent-id must identify Faustus; human or other agent identities are not supported.")
    if not project:
        raise RuntimeError("--agent-id requires a configured project.")
    path = "/api/coordination/" + urllib.parse.quote(session, safe="")
    current = client.get_json(path) or {}
    binding = current.get("binding")
    if binding:
        if binding.get("actor") != args.agent_id:
            raise RuntimeError("The chat already has another coordination identity; it will not be replaced.")
        return
    if args.session:
        raise RuntimeError("The resumed chat keeps its automatic identity; an explicit --agent-id can only configure a new chat.")
    template = current.get("template")
    if not template or not template.get("active"):
        raise RuntimeError("The project has no active coordination configuration.")
    body = {key: template[key] for key in ("connector_id", "operations", "resources", "repos", "thread_ids", "active")}
    body["actor"] = args.agent_id
    body["space_id"] = template.get("space_id", "ecosystem")
    saved = (client.put_json(path, body) or {}).get("binding") or {}
    if (saved.get("actor") != args.agent_id or saved.get("project_id") != project["id"]
            or saved.get("space_id", "ecosystem") != body["space_id"]):
        raise RuntimeError("The server did not confirm the requested project coordination identity.")


class Turn:
    """Folds the event stream into the run summary."""

    def __init__(self) -> None:
        self.text = ""
        self.tools: List[str] = []
        self.rounds = 0
        self.metrics: Dict[str, Any] = {}
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
        self.approval: Optional[Dict[str, Any]] = None
        self.error: Optional[str] = None
        #: the failure the app itself reported for this run, structured: what a
        #: caller reads to decide whether running it again can help.
        self.failure: Optional[Dict[str, Any]] = None
        self.cancelled = False

    def _note_failure(self, source: Dict[str, Any], message: Any) -> None:
        failure = dict(self.failure or {})
        if message:
            failure["message"] = str(message)[:500]
        for key in ("status", "error_class", "retryable"):
            if source.get(key) is not None:
                failure[key] = source[key]
        self.failure = failure

    def feed(self, ev: Dict[str, Any]) -> None:
        t = ev.get("type")
        if isinstance(ev.get("delta"), str) and not ev.get("thinking") and not t:
            self.text += ev["delta"]
        elif t == "response_replace" and isinstance(ev.get("text"), str):
            self.text = ev["text"]
        elif t == "tool_start" and ev.get("tool"):
            self.tools.append(str(ev["tool"]))
        elif t == "metrics" and isinstance(ev.get("data"), dict):
            self.metrics = ev["data"]
        elif t == "usage" and isinstance(ev.get("data"), dict):
            for k in self.usage:
                v = ev["data"].get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    self.usage[k] += v
        elif t == "ask_user" and isinstance(ev.get("data"), dict):
            self.approval = ev["data"]
        elif t == "agent_terminal" and isinstance(ev.get("data"), dict) and ev["data"].get("failed"):
            reported = ev["data"].get("failure")
            reported = reported if isinstance(reported, dict) else {}
            self._note_failure(reported, reported.get("message") or "The run ended in a failure")
        elif t == "error" or ("error" in ev and not t):
            self.error = str(ev.get("error") or ev.get("message") or ev)[:500]
            # The cause stated after the terminal event is the more exact one.
            self._note_failure(ev, self.error)
        elif t == "cancelled":
            self.cancelled = True
        try:
            if t in ("tool_start", "agent_step", "round_info"):
                self.rounds = max(self.rounds, int(ev.get("round") or 0))
        except (TypeError, ValueError):
            pass


def register_mcp_servers(client: "Client", spec: str) -> List[str]:
    """Register the MCP servers a run is handed (a task's own service).

    ``spec`` is a JSON list, or ``@file`` holding one. Each item takes
    ``name``, ``transport`` (``stdio``, ``sse``, ``http``/``streamable-http``),
    and ``url`` or ``command`` + ``args``. Returns the names registered.
    """
    spec = (spec or "").strip()
    if not spec:
        return []
    if spec.startswith("@"):
        with open(spec[1:], encoding="utf-8") as fh:
            spec = fh.read()
    servers = json.loads(spec)
    names: List[str] = []
    forms: List[Dict[str, Any]] = []
    for server in servers if isinstance(servers, list) else []:
        if not isinstance(server, dict) or not server.get("name"):
            continue
        transport = str(server.get("transport") or "stdio").lower()
        if transport in ("streamable-http", "streamable_http"):
            transport = "http"
        form: Dict[str, Any] = {"name": str(server["name"]), "transport": transport}
        if server.get("url"):
            form["url"] = str(server["url"])
        if server.get("command"):
            form["command"] = str(server["command"])
        form["args"] = json.dumps([str(a) for a in server.get("args") or []])
        forms.append(form)
    if not forms:
        return []
    catalog = client.get_json("/api/mcp/servers")
    if not isinstance(catalog, list):
        raise RuntimeError("The MCP catalogue could not be confirmed; registration was not attempted.")
    pending: Dict[str, Dict[str, Any]] = {}
    for form in forms:
        transport = form["transport"]
        if form["name"] in pending:
            if pending[form["name"]] != form:
                raise RuntimeError("The requested MCP batch gives one name different configurations; no server was changed.")
            names.append(form["name"])
            continue
        named = [row for row in catalog if isinstance(row, dict) and row.get("name") == form["name"]]
        if named:
            if len(named) != 1:
                raise RuntimeError("Several MCP servers have the requested name; no server was changed.")
            existing = named[0]
            try:
                argv = existing.get("args") or []
                argv = json.loads(argv) if isinstance(argv, str) else argv
                env = existing.get("env") or {}
                env = json.loads(env) if isinstance(env, str) else env
            except ValueError as exc:
                raise RuntimeError("The existing MCP configuration could not be confirmed.") from exc
            existing_transport = str(existing.get("transport") or "stdio").lower().replace("_", "-")
            if existing_transport == "streamable-http":
                existing_transport = "http"
            equivalent = (existing_transport == transport
                          and (existing.get("url") or "") == form.get("url", "")
                          and (existing.get("command") or "") == form.get("command", "")
                          and isinstance(argv, list) and [str(a) for a in argv] == json.loads(form["args"])
                          and env == {} and not existing.get("inherit_env") and not existing.get("headers"))
            healthy = (existing.get("status") == "connected" and existing.get("is_enabled", True) is True
                       and not any(existing.get(key) for key in ("has_oauth", "needs_oauth",
                                   "manifest_pending_approval", "security_scan_pending_approval")))
            if not equivalent or not healthy:
                raise RuntimeError("The MCP name is already registered with a different configuration or state; no server was changed.")
            names.append(form["name"])
            continue
        pending[form["name"]] = form
        names.append(form["name"])
    # Validate the entire request before the first creation. Transport failures
    # during creation can still have effects; a retry reads the catalogue again.
    for form in pending.values():
        client.post_form("/api/mcp/servers", form, timeout=120)
    return names


def _parse_input_token_budget(value: str) -> int:
    """Mirror the existing API boundary without importing the app into the CLI."""
    try:
        budget = int(value) if str(value).strip().isdigit() else 0
    except (ValueError, TypeError):
        budget = 0
    if not 4096 <= budget <= 200_000:
        raise argparse.ArgumentTypeError(
            "input_token_budget must be an integer between 4096 and 200000")
    return budget


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Run one Faustus agent turn headless.")
    ap.add_argument("-p", "--prompt", required=True, help="the message; '-' reads stdin, '@file' reads a file")
    ap.add_argument("--url", default=os.environ.get("FAUSTUS_URL", "http://127.0.0.1:7000"))
    ap.add_argument("--workspace", default=None, help="folder the agent works in")
    ap.add_argument("--session", default=None, help="continue this chat instead of opening a new one")
    ap.add_argument("--project-id", default=None, help="use this owned project for a new chat; otherwise an exact unique workspace match inherits it")
    ap.add_argument("--agent-id", default=None, help="explicit Faustus coordination identity for a new project chat; defaults to the native per-chat identity")
    ap.add_argument("--model", default=os.environ.get("FAUSTUS_MODEL"))
    ap.add_argument("--endpoint-url", default=os.environ.get("FAUSTUS_ENDPOINT_URL"))
    ap.add_argument("--effort", default=None, help="reasoning: auto|off|low|medium|high|max")
    ap.add_argument("--think-mode", default=None, choices=("auto", "fast", "think", "deep"),
                    help="per-turn reasoning mode (what the composer chip sends)")
    ap.add_argument("--initial-response-timeout", type=float, default=None,
                    help="initial response budget for this turn, 5–900 seconds; includes admission and queue")
    ap.add_argument("--input-token-budget", type=_parse_input_token_budget,
                    default=os.environ.get("FAUSTUS_RUN_INPUT_TOKEN_BUDGET") or None,
                    help="per-turn input budget, 4096–200000; defaults to "
                         "FAUSTUS_RUN_INPUT_TOKEN_BUDGET, otherwise the server policy")
    ap.add_argument("--plan", action="store_true", help="plan mode: read and propose, no changes")
    ap.add_argument("--web", action="store_true", help="allow web search for the turn")
    ap.add_argument("--unattended", action="store_true",
                    help="nobody answers questions during the run: the agent decides instead of asking")
    ap.add_argument("--mcp-servers", default="",
                    help="JSON list of MCP servers to register before the turn: "
                         "[{name, transport: stdio|sse|http, url?, command?, args?}]; '@file' reads a file")
    ap.add_argument("--approve", action="store_true", help="approve every tool card of the run for the task")
    ap.add_argument("--resume-approval", default="", help="resume a stopped run by approving this card id")
    ap.add_argument("--max-legs", type=int, default=12, help="approval legs allowed with --approve; zero means unlimited")
    ap.add_argument("--no-timeout", action="store_true", help="disable the total wall-clock deadline")
    ap.add_argument("--idle-timeout", type=float, default=0, help="seconds without turn events; zero disables the inactivity limit")
    ap.add_argument("--timeout", type=float, default=3600.0, help="seconds for the whole run")
    ap.add_argument("--json", action="store_true", help="NDJSON events and a final summary record")
    ap.add_argument("--events", choices=("all", "tools", "none"), default="all",
                    help="with --json: which events to print")
    args = ap.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout < 0:
        ap.error("--timeout must be a finite, non-negative number")
    if not math.isfinite(args.idle_timeout) or args.idle_timeout < 0:
        ap.error("--idle-timeout must be a finite, non-negative number")
    if args.max_legs < 0:
        ap.error("--max-legs must be non-negative")
    args.project_warnings = []
    args.resolved_project = None

    out = sys.stdout
    # Windows pipes inherit the console code page (often cp1252). NDJSON can
    # contain model/tool Unicode, so keep stdout UTF-8 regardless of locale.
    if hasattr(out, "reconfigure"):
        out.reconfigure(encoding="utf-8", errors="replace")
    started = time.time()
    # The budget is the whole run's wall clock (setup included); monotonic so a
    # clock change cannot stretch it.
    started_monotonic = time.monotonic()
    deadline = math.inf if args.no_timeout else started_monotonic + max(0.0, args.timeout)
    session = args.session
    try:
        client = Client(args.url, os.environ.get("FAUSTUS_USER"), os.environ.get("FAUSTUS_PASS"),
                        os.environ.get("FAUSTUS_API_TOKEN"), deadline=deadline)
        project = select_project(client, args)
        args.resolved_project = project
        if args.agent_id and (not project or not re.fullmatch(r"faustus(?:[-_][a-z0-9][a-z0-9_-]{0,38})?", args.agent_id)):
            raise RuntimeError("--agent-id requires a configured project and a Faustus identity.")
        if not session and not args.model:
            route = client.default_route()
            args.model = route.get("model") or None
            args.endpoint_url = args.endpoint_url or route.get("endpoint_url") or None
        if not session:
            made = client.post_form("/api/session", {
                "name": "faustus run", "origin": "job:faustus-run", "endpoint_url": args.endpoint_url, "model": args.model,
                "skip_validation": "true",
                "project_id": project["id"] if project else None,
            })
            session = (made or {}).get("id") or (made or {}).get("session_id")
            if not session:
                raise RuntimeError(f"could not open a session: {made}")
            if project:
                resolved = (client.get_json("/api/projects/resolve/session/" + urllib.parse.quote(session, safe="")) or {}).get("project")
                if not resolved or resolved.get("id") != project["id"]:
                    raise RuntimeError("The server did not attach the new chat to the selected project.")
        select_agent_identity(client, args, session, project)
        register_mcp_servers(client, args.mcp_servers)
        for warning in args.project_warnings:
            print(warning, file=sys.stderr)
        message = read_prompt(args.prompt)
    except DeadlineExceeded as exc:
        _emit_summary(out, args, session, Turn(), started, "timeout", str(exc),
                      {"requested": None, "stopped": False, "reason": "run_id_unknown"})
        return EXIT_TIMEOUT
    except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
        _emit_summary(out, args, session, Turn(), started, "error", _error_text(exc, deadline))
        return EXIT_ERROR

    def base_form() -> Dict[str, Any]:
        form: Dict[str, Any] = {"session": session, "mode": "agent"}
        if args.model:
            form["model"] = args.model
        if args.workspace:
            form["workspace"] = os.path.abspath(args.workspace)
        if args.effort:
            form["reasoning_effort"] = args.effort
        if args.think_mode:
            form["think_mode"] = args.think_mode
        if args.initial_response_timeout is not None:
            form["initial_response_timeout_s"] = args.initial_response_timeout
        if args.input_token_budget is not None:
            form["input_token_budget"] = args.input_token_budget
        if args.plan:
            form["plan_mode"] = "true"
        if args.web:
            form["allow_web_search"] = "true"
        if args.unattended:
            form["unattended"] = "true"
        return form

    if args.json:
        _write(out, {"type": "run_start", "session": session, "url": args.url, "model": args.model,
                     "workspace": args.workspace, "plan": args.plan, "approve": args.approve,
                     "project_id": (args.resolved_project or {}).get("id"), "agent_id": args.agent_id,
                     "project_warnings": args.project_warnings,
                     "timeout": None if args.no_timeout else args.timeout, "idle_timeout": args.idle_timeout,
                     "input_token_budget": args.input_token_budget,
                     "started": round(started, 3)})
    form = base_form()
    if args.resume_approval:
        form.update({"message": "", "tool_approval_id": args.resume_approval,
                     "tool_approval_decision": "approve_task"})
    else:
        form["message"] = message

    turn = Turn()
    stop = "answered"
    stream_end: Optional[str] = None
    cancel: Optional[Dict[str, Any]] = None
    observed_run_id: Optional[str] = None
    try:
        for _leg in (itertools.count() if args.max_legs == 0 else range(args.max_legs)):
            turn.approval = None
            left = deadline - time.monotonic()
            if left <= 0:
                stop = "timeout"
                break
            observed_run_id = None
            streamed = client.open_stream(form, timeout=left if math.isfinite(left) and not args.idle_timeout else None,
                                          deadline=deadline, idle_timeout=args.idle_timeout)
            try:
                observed_run_id = streamed.run_id
                for ev in streamed.events():
                    turn.feed(ev)
                    if args.json and args.events != "none":
                        if args.events == "all" or ev.get("type") in TOOL_EVENTS:
                            _write(out, ev)
            finally:
                streamed.close()
            if turn.approval and turn.approval.get("kind") == "tool_approval":
                if not args.approve:
                    stop = "approval_required"
                    break
                # The paused leg can stream an approval placeholder as plain
                # text. It is not part of the assistant's final answer after
                # this headless run grants the card and resumes.
                turn.text = ""
                form = base_form()
                form.update({"message": "", "tool_approval_id": turn.approval.get("approval_id"),
                             "tool_approval_decision": "approve_task"})
                continue
            break
        else:
            stop = "max_legs"
    except InactivityExceeded as exc:
        stop = "inactivity"
        turn.error = str(exc)
    except (socket.timeout, TimeoutError):
        stop = "timeout"
    except ConnectionError as exc:
        if turn.failure:
            # The app had already said why the run failed; the stream ending
            # without its closing mark is a detail of that, not the cause.
            stop = "error"
            stream_end = str(exc)
            turn.error = turn.error or turn.failure.get("message")
        else:
            stop = "connection_lost"
            turn.error = str(exc)
    except (urllib.error.URLError, OSError) as exc:
        turn.error = _error_text(exc, deadline)
    if turn.failure and stop == "answered":
        turn.error = turn.error or turn.failure.get("message")
    if turn.error and stop == "answered":
        stop = "error"
    if turn.cancelled and stop == "answered":
        stop = "cancelled"
    if stop in ("timeout", "inactivity"):
        # Letting go of the stream stops nothing server-side: the run is only
        # stopped if the app confirms this exact one.
        cancel = cancel_run(client, session, observed_run_id)
    _emit_summary(out, args, session, turn, started, stop, turn.error, cancel, stream_end)
    return {"answered": EXIT_OK, "approval_required": EXIT_APPROVAL, "timeout": EXIT_TIMEOUT, "inactivity": EXIT_TIMEOUT}.get(stop, EXIT_ERROR)


def cancel_run(client: "Client", session: str, run_id: Optional[str]) -> Dict[str, Any]:
    """Ask the app to stop exactly the run this CLI was reading.

    The stop endpoint without a broader work scope is fail-closed on
    `X-Odysseus-Run-Id`: it cancels only while that id is still the session's
    current run, so a stale CLI cannot stop a newer one. No id known means no
    request at all — an unaddressed stop could hit another run or another
    session. The result repeats the app's own answer; `stopped` is never
    assumed.
    """
    if not run_id:
        return {"requested": None, "stopped": False, "reason": "run_id_unknown"}
    cleanup_deadline = time.monotonic() + 2
    try:
        # Cancellation has its own bounded two-second cleanup allowance after
        # the work budget. Even a busy response cannot extend that allowance.
        answer = client.post_json("/api/chat/stop/" + urllib.parse.quote(session, safe=""), {},
                                  timeout=2, deadline=cleanup_deadline,
                                  headers={"X-Odysseus-Run-Id": run_id})
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"requested": run_id, "stopped": False, "reason": "request_failed",
                "error": _error_text(exc, cleanup_deadline)}
    if not isinstance(answer, dict):
        return {"requested": run_id, "stopped": False, "reason": "unexpected_answer"}
    return {"requested": run_id, "stopped": answer.get("stopped") is True,
            "reason": str(answer.get("reason") or ("cancelled" if answer.get("stopped") is True else "not_stopped"))}


def _error_text(exc: BaseException, deadline: Optional[float] = None) -> str:
    """An HTTP error with the server's own sentence: "HTTP Error 400: Bad
    Request" alone does not say which parameter it refused."""
    text = str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        try:
            raw = exc.read() if deadline is None else _within_deadline(exc.read, deadline)
            body = raw.decode("utf-8", "replace")[:800]
        except Exception:
            body = ""
        detail = body
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and parsed.get("detail") is not None:
                detail = parsed["detail"] if isinstance(parsed["detail"], str) else json.dumps(parsed["detail"], ensure_ascii=False)
        except ValueError:
            pass
        if detail:
            text = f"{text} — {detail.strip()[:500]}"
    return text


def _write(out, obj: Dict[str, Any]) -> None:
    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    out.flush()


def _emit_summary(out, args, session, turn: Turn, started: float, stop: str, error: Optional[str],
                  cancel: Optional[Dict[str, Any]] = None, stream_end: Optional[str] = None) -> None:
    elapsed = round(time.time() - started, 2)
    usage = dict(turn.usage)
    for key in ("input_tokens", "output_tokens"):
        if not usage.get(key) and isinstance(turn.metrics.get(key), int):
            usage[key] = turn.metrics[key]
    pc = turn.metrics.get("prompt_cache") if isinstance(turn.metrics, dict) else None
    summary = {
        "type": "run_summary", "session": session, "stop": stop, "text": turn.text.strip(),
        "tools": turn.tools, "tool_calls": len(turn.tools), "rounds": turn.rounds, "elapsed_s": elapsed,
        "model": turn.metrics.get("model") or args.model, "usage": usage,
        "prompt_cache": pc if isinstance(pc, dict) else None,
        "approval": turn.approval if stop == "approval_required" else None, "error": error,
        "failure": turn.failure, "stream_end": stream_end,
        "cancel": cancel,
        "project_id": (args.resolved_project or {}).get("id"), "agent_id": args.agent_id,
        "project_warnings": args.project_warnings,
        "timeout": None if args.no_timeout else args.timeout, "idle_timeout": args.idle_timeout,
    }
    if args.json:
        _write(out, summary)
        return
    if summary["text"]:
        out.write(summary["text"] + "\n")
    sys.stderr.write(f"[faustus] {stop} · {elapsed}s · {len(turn.tools)} tools · {turn.rounds} rounds"
                     f" · session {session}" + (f" · approval {turn.approval.get('approval_id')}"
                                                if stop == "approval_required" and turn.approval else "")
                     + (f" · cancel {cancel['reason']} ({cancel['requested']})"
                        if cancel and cancel.get("stopped") else
                        f" · run not stopped: {cancel['reason']}" if cancel else "")
                     + (f" · {error}" if error else "") + "\n")


if __name__ == "__main__":
    sys.exit(main())
