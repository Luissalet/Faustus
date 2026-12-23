"""What an app needs to be a good citizen of the family — from inside the app.

Standard library only (no ``httpx``), so any app that vendors
``hoard_link/`` can import this even where the rest of the library's
optional bits are not installed. Three things:

* :func:`emit` — post an event to the hub's bus, fire-and-forget: a
  daemon thread does the HTTP, the caller never waits and never fails
  because the hub is down (the event is dropped; events are hints, the
  app's own database is the truth);
* :func:`call` — call a tool of another app *through the hub* with this
  app's own token: no sibling ports, no reading other apps' token files
  (``Funes`` used to do that; this replaces it);
* :func:`health_block` and :func:`record_call` — what the app adds to its
  ``/api/health`` answer and to its ``/api/agent/call`` handler so the
  hub's audit can see it is on the contract, and so every agent call
  lands in the bus as ``agent.call`` (the audit trail Cassandra keeps).

Configure once at startup with :func:`configure` (app id + data dir; the
token file is ``<data>/mcp-token`` by convention) — or set
``HOARD_APP_ID`` / ``HOARD_TOKEN_FILE``. For FastAPI apps
:func:`install_fastapi` does the whole thing: configuration, an ASGI
middleware that records the per-tool agent routes of the older apps, and
(``contract=True``) the shared ``/api/agent/tools`` + ``/api/agent/call``
routes on top of ``/api/agent/<tool>`` routes, so those apps answer the
same contract as the rest without touching their existing endpoints.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import json
import http.client
import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from ._hubclient import fetch, fetch_detailed, hub_url
from . import trace

log = logging.getLogger("hoard_link.family")

try:  # only for install_fastapi; the rest of the module is standard library
    from fastapi import Request as _Request
    from fastapi.responses import JSONResponse as _JSONResponse
except Exception:  # noqa: BLE001
    _Request = Any  # type: ignore[misc,assignment]
    _JSONResponse = None  # type: ignore[assignment]

FAMILY_VERSION = "0.8.2"
_state: dict[str, Any] = {"app": "", "data_dir": "", "token_file": "", "hub_url": None, "enabled": True, "sent": 0, "dropped": 0,
                          "last_error": ""}
_lock = threading.Lock()


def configure(app: str, data_dir: Optional[str] = None, *, token_file: Optional[str] = None,
              hub: Optional[str] = None, enabled: Optional[bool] = None) -> dict[str, Any]:
    with _lock:
        _state["app"] = str(app or os.environ.get("HOARD_APP_ID") or "").strip()
        _state["data_dir"] = os.path.abspath(data_dir) if data_dir else ""
        tf = token_file or os.environ.get("HOARD_TOKEN_FILE") or (os.path.join(str(data_dir), "mcp-token") if data_dir else "")
        _state["token_file"] = str(tf or "")
        _state["hub_url"] = hub or os.environ.get("HOARD_HUB_URL") or None
        if enabled is None:
            enabled = os.environ.get("HOARD_EVENTS", "1").strip().lower() not in ("0", "false", "no", "off")
        _state["enabled"] = bool(enabled)
    return status()


def status() -> dict[str, Any]:
    with _lock:
        return dict(_state)


def _token() -> str:
    """This app's family token. An app that never served the shared routes has no token file yet: it is created the
    first time the app needs to speak to the hub, so every app can use the family's services."""
    path = _state.get("token_file") or ""
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        try:
            return _write_token_if_missing(path)
        except Exception:  # noqa: BLE001 - a read-only folder leaves the app without token, as before
            return ""
    except OSError:
        return ""


def _hub() -> str:
    return hub_url(_state.get("hub_url"))


def _headers() -> dict[str, str]:
    tok = _token()
    if not tok:
        return {}
    app = str(_state.get("app") or "")       # a module that shares its host's token says which of them is calling
    return {"Authorization": "Bearer " + tok, **({"X-Hoard-App": app} if app else {})}


def _post(path: str, body: dict[str, Any], timeout: float, *, trace_call: bool = False) -> tuple[Optional[int], Any]:
    base, headers = _hub(), _headers()
    if trace_call and trace.enabled() and trace.loopback(base):
        headers[trace.HEADER] = trace.current_header(new=True)
    if trace_call:
        from . import modelq

        headers = {**headers, **modelq.passing()}          # what it asks the model there is waited for by whoever waits here
    return fetch(base + path, body, method="POST", timeout=timeout, headers=headers)


class Muted(BaseException):
    """Code running inside :func:`muted` tried to reach the hub or another app. Not an ``Exception``: a tool that
    catches everything must not swallow it."""


_muted: contextvars.ContextVar[bool] = contextvars.ContextVar("hoard_family_muted", default=False)


@contextlib.contextmanager
def muted():
    """While the block runs (a rehearsal that will be rolled back), events are not sent and asking the hub, another app
    or the model raises :class:`Muted`: neither could be taken back."""
    mark = _muted.set(True)
    try:
        yield
    finally:
        _muted.reset(mark)


def _reach(what: str) -> None:
    if _muted.get():
        raise Muted(what)


def emit(type: str, data: Optional[dict[str, Any]] = None, *, block: bool = False, timeout: float = 3.0) -> bool:
    """Send an event. Returns True when it was *accepted* (only meaningful
    with ``block=True``); otherwise True means "queued"."""
    if _muted.get() or not _state.get("enabled", True) or not _state.get("app"):
        return False
    body = {"type": str(type), "source": _state["app"], "data": data or {}}

    def send() -> bool:
        status_, resp = _post("/api/events", body, timeout)
        with _lock:
            if status_ == 200:
                _state["sent"] += 1
                return True
            _state["dropped"] += 1
            _state["last_error"] = (resp or {}).get("error", f"HTTP {status_}") if isinstance(resp, dict) else f"HTTP {status_}"
            return False

    if block:
        return send()
    threading.Thread(target=send, name="hoard-family-emit", daemon=True).start()
    return True


def call(app: str, tool: str, arguments: Optional[dict[str, Any]] = None, *, timeout: float = 120.0) -> dict[str, Any]:
    """Call ``tool`` of ``app`` through the hub. Same result shape as the
    hub's proxy: ``{ok, app, tool, status, result|error, ms}``."""
    _reach(f"{app}.{tool}")
    endpoint = "/api/agent/call" if app == "hub" else f"/api/apps/{app}/call"
    status_, body = _post(endpoint, {"tool": tool, "arguments": arguments or {}, "timeout_s": timeout},
                          timeout + 5.0, trace_call=True)
    if status_ is None:
        return {"ok": False, "app": app, "tool": tool, "status": None, "error": f"hub not reachable at {_hub()}"}
    if isinstance(body, dict):
        body.setdefault("status", status_)
        if status_ == 401:
            body["error"] = "the hub refused this app's token (" + (_state.get("token_file") or "no token file") + ")"
        return body
    return {"ok": 200 <= status_ < 300, "app": app, "tool": tool, "status": status_, "result": body}


def chat(messages: list[dict[str, Any]], *, capability: str = "llm", images: Optional[list[Any]] = None,
         json: Any = None, effort: Optional[str] = None, max_tokens: Optional[int] = None,
         temperature: Optional[float] = None, timeout: float = 300.0,
         chat_template_kwargs: Optional[dict[str, Any]] = None, task: Optional[str] = None, need: Optional[str] = None,
         due: Optional[float] = None, work: Optional[str] = None, fresh: Optional[bool] = None,
         on_wait: Optional[Callable[[dict[str, Any]], None]] = None) -> dict[str, Any]:
    """Ask the local model through the hub (``POST /api/link/chat``), for apps that cannot load models
    themselves (standard library only; apps that have :class:`hoard_link.Link` should use it directly).

    ``messages`` is ``[{"role": "system"|"user"|"assistant", "content": str}]``; ``capability`` is ``"llm"`` or
    ``"vision"`` (vision needs ``images``: bytes or base64 strings, attached to the last user message);
    ``json`` is True, or a JSON Schema dict, to also get the parsed answer; ``effort`` is
    off|low|medium|high|max. Never raises. Returns ``{ok, text, json, model, provider, ms, error, detail}``;
    when ``ok`` is False, ``error`` is ``no_model`` (nothing can serve it), ``timeout``, ``hub_down`` or
    ``http_<code>`` and ``code`` carries the hub's own word (``gpu_busy``, ``bad_request``...). Same semantics
    as the Node helper ``chat()`` in ``hoard-link.js``. ``task``, ``need``, ``due``, ``work`` and ``fresh`` say what
    it is for in the model's queue (:mod:`hoard_link.modelq`); with the model unloaded ``code`` is ``model_away`` and
    ``detail`` says when it is back. ``on_wait`` is called with each place and time while it waits there.
    An interrupted HTTP error body is reported as ``http_<code>``."""
    _reach("the model")
    body: dict[str, Any] = {"capability": capability, "messages": list(messages or []), "timeout_s": timeout}
    if images:
        body["images"] = [i if isinstance(i, str) else base64.b64encode(bytes(i)).decode("ascii") for i in images]
    if json is not None and json is not False:
        body["json"] = json
    if effort:
        body["effort"] = effort
    if chat_template_kwargs is not None:
        body["chat_template_kwargs"] = chat_template_kwargs
    if max_tokens:
        body["max_tokens"] = max_tokens
    if temperature is not None:
        body["temperature"] = temperature
    from . import modelq

    with modelq.task(task or "", need=need, due=due, work=work, fresh=fresh):
        body.update(modelq.body())
        patient = on_wait is not None or modelq.need_of() in modelq.MACHINE
    blank = {"text": "", "json": None, "model": None, "provider": None}
    if patient and capability == "llm" and modelq.remembered() is not None:
        # It may wait for as long as people are asking, so it is asked for in pieces: what it waits is not time of the call.
        d = {}
        for d in _stream(body, timeout, 120.0, None):
            if d.get("type") == "status" and d.get("es") and on_wait is not None:
                on_wait(d)
        return _answer_of(200 if d.get("type") == "finish" and d.get("ok") else d.get("status") or 500, d, blank)
    status_, resp, why = fetch_detailed(_hub() + "/api/link/chat", body, method="POST", timeout=timeout + 15.0,
                                        headers=_headers())
    if status_ is None:
        if why == "timeout":
            return {"ok": False, "error": "timeout", "detail": f"no answer from the hub within {timeout:.0f}s", **blank}
        return {"ok": False, "error": "hub_down", "detail": f"hub not reachable at {_hub()}", **blank}
    return _answer_of(status_, resp if isinstance(resp, dict) else {}, blank, cut=bool(why))


def _answer_of(status_: int, d: dict[str, Any], blank: dict[str, Any], *, cut: bool = False) -> dict[str, Any]:
    if status_ == 200 and d.get("ok"):
        out = {"ok": True, "text": d.get("text") or "", "json": d.get("json"), "model": d.get("model"),
               "provider": d.get("provider"), "ms": d.get("ms"), "usage": d.get("usage"), "error": None, "detail": None}
        if d.get("finish_reason") is not None:
            out.update(finish_reason=d["finish_reason"], completed=d.get("completed"))
        if d.get("reasoning_controls") is not None:
            out["reasoning_controls"] = d["reasoning_controls"]
        if d.get("json_error"):
            out["json_error"] = d["json_error"]
        return out
    code = str(d.get("error") or "")
    detail = ("the hub refused this app's token (" + (_state.get("token_file") or "no token file") + ")"
              if status_ == 401 else str(d.get("detail") or code))
    if not cut and code == "model_away":
        return {"ok": False, "error": "no_model", "code": code, "detail": detail, **blank, **{k: d[k] for k in ("es", "en", "back_at", "retry_after") if d.get(k) is not None}}
    error = code if not cut and code in ("no_model", "timeout", "hub_down") else f"http_{status_}"
    return {"ok": False, "error": error, "code": code, "detail": detail, **blank}


def stream_chat(messages: list[dict[str, Any]], *, capability: str = "llm", images: Optional[list[Any]] = None,
                json: Any = None, effort: Optional[str] = None, max_tokens: Optional[int] = None,
                temperature: Optional[float] = None, timeout: float = 300.0, idle_timeout: float = 120.0,
                cancel: Optional[threading.Event] = None, tools: Optional[list[dict[str, Any]]] = None, tool_choice: Any = None,
                chat_template_kwargs: Optional[dict[str, Any]] = None, task: Optional[str] = None, need: Optional[str] = None,
                due: Optional[float] = None, work: Optional[str] = None, fresh: Optional[bool] = None):
    """Iterate Hub SSE events using only stdlib. Close the iterator in a finally
    block (or ``contextlib.closing``); ``cancel.set()`` also interrupts a read.
    Heartbeats identify Hub waiting, never tokens. No retry after partial output.
    ``timeout`` includes queue/model; ``idle_timeout`` bounds upstream inactivity.
    What it waits in the model's own queue is not counted; there, ``status`` events
    carry ``place``, ``eta_s`` and the words for it (``es``, ``en``).
    """
    _reach("the model")
    body = {"messages": list(messages or []), "capability": capability, "stream": True,
            "timeout_s": timeout, "idle_timeout_s": idle_timeout}
    if images:
        body["images"] = [i if isinstance(i, str) else base64.b64encode(bytes(i)).decode("ascii") for i in images]
    for key, value in (("json", json), ("effort", effort), ("max_tokens", max_tokens), ("temperature", temperature),
                       ("tools", tools), ("tool_choice", tool_choice), ("chat_template_kwargs", chat_template_kwargs)):
        if value is not None:
            body[key] = value
    from . import modelq

    with modelq.task(task or "", need=need, due=due, work=work, fresh=fresh):
        body.update(modelq.body())
    yield from _stream(body, timeout, idle_timeout, cancel)


def _stream(body: dict[str, Any], timeout: float, idle_timeout: float, cancel: Optional[threading.Event]):
    # The argument named json is part of the existing family API.
    import json as jsonlib

    body = {**body, "stream": True}

    target = urlsplit(_hub() + "/api/link/chat")
    cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    connection = cls(target.hostname, target.port, timeout=min(timeout + 15, max(15.0, idle_timeout)))
    stopped = threading.Event()
    started = time.monotonic()
    why = {"error": None}
    active_socket = {"socket": None}
    response = None
    partial = {"text": [], "reasoning": []}
    tool_deltas = []
    line = {"since": None, "total": 0.0}                    # the time in the model's queue

    def waited():
        since = line["since"]
        return line["total"] + (time.monotonic() - since if since is not None else 0.0)

    def in_line(state):
        if state in ("waiting", "paused", "away") and line["since"] is None:
            line["since"] = time.monotonic()
        elif state not in ("waiting", "paused", "away") and line["since"] is not None:
            line["total"], line["since"] = waited(), None

    def interrupt():
        while not stopped.wait(0.05):
            reason = "cancelled" if cancel and cancel.is_set() else "timeout" if time.monotonic() - started - waited() > timeout + 15 else None
            if reason:
                why["error"] = reason
                sock = active_socket["socket"] or connection.sock
                if sock:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                connection.close()
                return

    watcher = threading.Thread(target=interrupt, name="hoard-stream-cancel", daemon=True)
    watcher.start()
    try:
        if cancel and cancel.is_set():
            yield {"type": "error", "ok": False, "error": "cancelled", "partial": False}
            return
        connection.request("POST", target.path, body=jsonlib.dumps(body).encode("utf-8"),
                           headers={**_headers(), "Content-Type": "application/json", "Accept": "text/event-stream"})
        active_socket["socket"] = connection.sock
        response = connection.getresponse()
        if response.status != 200:
            raw = response.read()
            try:
                detail = jsonlib.loads(raw)
            except ValueError:
                detail = {"detail": raw.decode("utf-8", "replace")[:300]}
            yield {**detail, "type": "error", "ok": False, "error": detail.get("error", f"http_{response.status}"), "status": response.status}
            return
        if "text/event-stream" not in response.getheader("Content-Type", ""):
            yield {"type": "error", "ok": False, "error": "protocol_error", "detail": "Hub did not return SSE"}
            return
        lines = []
        while True:
            raw = response.readline()
            if not raw:
                break
            text = raw.decode("utf-8").rstrip("\r\n")
            if text.startswith("data:"):
                lines.append(text[5:].lstrip())
            elif not text and lines:
                item = jsonlib.loads("\n".join(lines))
                lines.clear()
                if item.get("type") != "heartbeat":
                    in_line(item.get("state"))
                if item.get("type") in partial:
                    partial[item["type"]].append(item.get("delta", ""))
                elif item.get("type") == "tool_call":
                    tool_deltas.append(item.get("delta"))
                yield item
                if item.get("type") in ("finish", "error"):
                    return
        yield {"type": "error", "ok": False, "error": why["error"] or "stream_interrupted",
               "partial": bool(partial["text"] or partial["reasoning"] or tool_deltas), "tool_call_deltas": tool_deltas,
               **{k: "".join(v) for k, v in partial.items()}}
    except (OSError, http.client.HTTPException, ValueError) as exc:
        yield {"type": "error", "ok": False, "error": why["error"] or ("timeout" if isinstance(exc, TimeoutError) else "hub_down"),
               "detail": str(exc)[:300], "partial": bool(partial["text"] or partial["reasoning"] or tool_deltas),
               "tool_call_deltas": tool_deltas, **{k: "".join(v) for k, v in partial.items()}}
    finally:
        stopped.set()
        sock = active_socket["socket"]
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if response is not None:
            response.close()
        connection.close()
        watcher.join(0.2)


def link_status(*, force: bool = False, timeout: float = 30.0) -> dict[str, Any]:
    """Which model serves llm / vision / embed / tts now (``GET /api/link/status``): ``{ok, llm: {available,
    model, provider, reason}, ...}``, or ``{ok: False, error: "hub_down" | "timeout" | "http_<code>"}``."""
    status_, resp, why = fetch_detailed(_hub() + "/api/link/status" + ("?force=1" if force else ""), method="GET",
                                        timeout=timeout, headers=_headers())
    if status_ is None:
        return {"ok": False, "error": "timeout" if why == "timeout" else "hub_down", "detail": f"hub at {_hub()}"}
    if status_ == 200 and isinstance(resp, dict):
        return resp
    return {"ok": False, "error": f"http_{status_}", "detail": str((resp or {}).get("error") if isinstance(resp, dict) else "")}


def record_call(tool: str, ok: bool, ms: Optional[int] = None, *, caller: str = "", error: str = "", session: str = "") -> None:
    """One ``agent.call`` event per agent tool call — the audit trail."""
    data: dict[str, Any] = {"tool": str(tool), "ok": bool(ok)}
    if ms is not None:
        data["ms"] = int(ms)
    if caller:
        data["caller"] = str(caller)[:80]
    if session:
        data["session"] = str(session)[:120]
    if error:
        data["error"] = str(error)[:200]
    emit("agent.call", data)


def record_write(entry: dict[str, Any]) -> None:
    """One ``agent.write`` event per journalled agent write (``agentkit.make_agent_router`` calls it): ids and short texts
    only, never the arguments. The full line is in the app's ``agent_journal.jsonl``."""
    data: dict[str, Any] = {"journal_id": entry.get("id"), "tool": entry.get("tool"), "ok": bool(entry.get("ok")),
                            "agent": str(entry.get("agent") or "")[:80], "session": str(entry.get("session") or "")[:120],
                            "reason": str(entry.get("reason") or "")[:200], "undoable": bool(entry.get("undoable")),
                            "objects": list(entry.get("objects") or [])[:8]}
    if entry.get("error"):
        data["error"] = str(entry["error"])[:200]
    emit("agent.write", data)


def record_undo(app: str, result: dict[str, Any], *, reason: str = "") -> None:
    """One ``agent.undo`` event after a session was undone for real (not after a dry run)."""
    counts = result.get("counts") or {}
    emit("agent.undo", {"session": str(result.get("session") or "")[:120], "agent": str(result.get("agent") or "")[:80],
                        "undone": len(result.get("undone") or []), "conflicts": len(result.get("conflicts") or []),
                        "not_undoable": len(result.get("not_undoable") or []), "complete": bool(result.get("complete")),
                        "reason": str(reason)[:200], "writes": counts.get("writes", 0)})


def health_block() -> dict[str, Any]:
    """Add as ``"hoard_link": family.health_block()`` in ``/api/health``."""
    from . import fam_know

    return {"version": _library_version(), "family": FAMILY_VERSION, "events": bool(_state.get("enabled") and _state.get("app")),
            "app": _state.get("app") or None, "hub": _hub(), "know": fam_know._health()}


def _library_version() -> str:
    try:
        from . import __version__
        return str(__version__)
    except Exception:  # noqa: BLE001
        return FAMILY_VERSION


# ---------------------------------------------------------------------------
# FastAPI helpers
# ---------------------------------------------------------------------------

class _ToolTokenMiddleware:
    """Protect direct tool routes without consuming the request body."""

    def __init__(self, app: Any, *, token_file: str) -> None:
        self.app, self.token_file = app, token_file

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "").rstrip("/")
        prefix = "/api/agent/"
        if scope.get("type") == "http" and scope.get("method") == "POST" and path.startswith(prefix) and path not in (prefix + "tools", prefix + "call"):
            from .tokens import check_bearer
            try:
                with open(self.token_file, encoding="utf-8") as handle:
                    expected = handle.read().strip()
            except OSError:
                expected = ""
            header = next((value.decode("latin-1") for key, value in scope.get("headers", ()) if key.lower() == b"authorization"), "")
            if not check_bearer(header, expected):
                body = b'{"error":"Invalid MCP token.","code":"unauthorized"}'
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


class _AgentCallsMiddleware:
    """Pure ASGI: records ``POST /api/agent/<tool>`` (the per-tool shape)
    as ``agent.call`` events from the response status, without touching
    the body. The shared ``/api/agent/call`` route records itself."""

    def __init__(self, app: Any, prefix: str = "/api/agent/") -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            return await self.app(scope, receive, send)
        path = str(scope.get("path") or "")
        if not path.startswith(self.prefix):
            return await self.app(scope, receive, send)
        header = next((value.decode("latin-1") for key, value in scope.get("headers", ())
                       if key.lower() == b"x-hoard-trace"), None)
        with trace.incoming(header if trace.enabled() else None):
            if path in (self.prefix + "call", self.prefix + "tools"):
                return await self.app(scope, receive, send)
            await self._record_per_tool(path[len(self.prefix):].strip("/"), scope, receive, send)

    async def _record_per_tool(self, tool, scope, receive, send):
        """Keep the existing per-tool audit separate from trace propagation."""
        t0 = time.monotonic()
        status_holder = {"status": 0}

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                status_holder["status"] = int(message.get("status") or 0)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            st = status_holder["status"]
            if tool and st:
                record_call(tool, 200 <= st < 300, int((time.monotonic() - t0) * 1000),
                            error="" if 200 <= st < 300 else f"HTTP {st}")


def _write_token_if_missing(path: str) -> str:
    """The app's token at ``path``, created when missing (kept stable across restarts). Since 0.8 this is
    :func:`hoard_link.tokens.read_or_create_token` (atomic, 0600, two starting processes agree on one token);
    any existing token of 16+ characters is kept as it is."""
    from .tokens import read_or_create_token
    return read_or_create_token(path, min_len=16)


def install_fastapi(app: Any, app_id: str, data_dir: str, *, contract: bool = True, instructions: str = "",
                    descriptions: Optional[dict[str, str]] = None, token: bool = True,
                    mcp_source: Optional[str] = None, protect_tool_routes: bool = False, proposals: Any = None) -> dict[str, Any]:
    """Wire a FastAPI app into the family. With ``contract=True`` also adds
    ``GET /api/agent/tools`` and ``POST /api/agent/call`` built from the
    app's existing ``POST /api/agent/<tool>`` routes (their pydantic body
    model gives the schema; ``descriptions`` or the endpoint docstring the
    text), guarded by a bearer token written to ``<data>/mcp-token``. The
    ``protect_tool_routes=True`` also requires the token on the existing
    per-tool routes. The catalogue remains readable without a token.

    ``proposals`` (:class:`hoard_link.fam_proposals.Proposals`) adds the
    common ``proposal_*`` tools and lets a write be made as a proposal, as in
    ``agentkit.make_agent_router`` (docs/commons/proposals.md). Without it
    such a write is refused with ``proposals_unsupported``, not applied."""
    from pathlib import Path
    data_dir = str(data_dir)
    token_file = str(Path(data_dir) / "mcp-token")
    if mcp_source:
        parsed = descriptions_from_fastmcp_source(mcp_source)
        instructions = instructions or parsed.pop("__instructions__", "")
        descriptions = {**parsed, **(descriptions or {})}
    elif descriptions and "__instructions__" in descriptions:
        descriptions = dict(descriptions)
        instructions = instructions or descriptions.pop("__instructions__")
    configure(app_id, data_dir, token_file=token_file)
    if token:
        _write_token_if_missing(token_file)
    app.add_middleware(_AgentCallsMiddleware)
    from . import modelq
    modelq.install(app)
    if protect_tool_routes:
        if not token:
            raise ValueError("protect_tool_routes requires token=True")
        app.add_middleware(_ToolTokenMiddleware, token_file=token_file)
    installed: dict[str, Any] = {"app": app_id, "token_file": token_file, "contract": False, "tools": []}
    if not contract:
        return installed
    if _JSONResponse is None:
        return installed
    JSONResponse = _JSONResponse

    prefix = "/api/agent/"

    def _routes() -> dict[str, Any]:
        found: dict[str, Any] = {}
        for r in getattr(app, "routes", []):
            path = getattr(r, "path", "")
            methods = getattr(r, "methods", None) or set()
            if path.startswith(prefix) and "POST" in methods and path not in (prefix + "call", prefix + "tools"):
                name = path[len(prefix):]
                if "/" in name or "{" in name:
                    continue
                found[name] = r
        return found

    def _body_model(route: Any) -> Any:
        fn = getattr(route, "endpoint", None)
        if fn is None:
            return None
        import inspect
        import typing
        # FastAPI already resolved the body model when it built the route.
        dep = getattr(route, "dependant", None)
        for field in (getattr(dep, "body_params", None) or []):
            ann = getattr(getattr(field, "field_info", None), "annotation", None) or getattr(field, "type_", None)
            if hasattr(ann, "model_json_schema") and hasattr(ann, "model_validate"):
                return ann
        try:
            hints = typing.get_type_hints(fn)
        except Exception:  # noqa: BLE001
            hints = {}
        try:
            for p in inspect.signature(fn).parameters.values():
                ann = hints.get(p.name, p.annotation)
                if hasattr(ann, "model_json_schema") and hasattr(ann, "model_validate"):
                    return ann
        except (TypeError, ValueError):
            return None
        return None

    def catalogue() -> list[dict[str, Any]]:
        out = []
        for name, route in sorted(_routes().items()):
            model = _body_model(route)
            schema = model.model_json_schema() if model is not None else {"type": "object", "properties": {}}
            schema.pop("title", None)
            doc = (descriptions or {}).get(name) or (getattr(route, "endpoint", None).__doc__ or "").strip() \
                or (getattr(model, "__doc__", "") or "").strip() or name.replace("_", " ")
            out.append({"name": name, "description": doc, "inputSchema": schema,
                        "annotations": {"readOnlyHint": _looks_read_only(name)}})
        return out

    def run_route(name: str, args: Any) -> Any:
        """The tool's own answer (an awaitable when its endpoint is one)."""
        route = _routes()[name]
        model = _body_model(route)
        if model is None:
            return route.endpoint()
        return route.endpoint(model.model_validate(args if isinstance(args, dict) else {}))

    def value_of(result: Any) -> Any:
        """What an endpoint answered as plain data, for the rehearsal to give back."""
        body = getattr(result, "body", None)
        if isinstance(body, bytes) and hasattr(result, "status_code"):
            try:
                return json.loads(body)
            except ValueError:
                return {"ok": 200 <= int(result.status_code) < 300}
        return result.model_dump(mode="json") if hasattr(result, "model_dump") else result

    class _RouteTool:
        undo = capture = track = input_model = None
        capped = True

        def __init__(self, name: str, description: str) -> None:
            self.name, self.description = name, description

    if proposals is not None:
        def listed_tools() -> dict[str, Any]:
            return {t["name"]: _RouteTool(t["name"], t["description"]) for t in catalogue()}

        proposals.wire(listed_tools, lambda _ctx, name, args: value_of(run_route(name, args)))

    async def as_proposal(request: Any, body: dict[str, Any], name: str, args: dict[str, Any], known: bool) -> Any:
        """The answer of a call that belongs to a proposal, or None to run it as always."""
        import asyncio

        def clean(value: Any, limit: int = 80) -> str:
            return "".join(c for c in str(value or "") if c.isprintable()).strip()[:limit]

        head = request.headers
        agent = clean(head.get("x-agent-id") or body.get("agent") or body.get("caller"))
        session = clean(head.get("x-agent-session") or body.get("_session") or body.get("session"), 120)
        mode = clean(args.get("_mode") or body.get("mode") or head.get("x-hoard-mode"), 20).lower()
        wanted = clean(args.get("_proposal") or body.get("proposal") or head.get("x-hoard-proposal"))
        if proposals is None:
            args.pop("_mode", None), args.pop("_proposal", None)
            if known and not _looks_read_only(name) and (mode == "propose" or wanted):
                return JSONResponse({"ok": False, "code": "proposals_unsupported",
                                     "error": f"{app_id} does not keep proposals yet, so {name} was not run.",
                                     "hint": "Tell the person what you would change, or repeat it without the proposal if they agree."},
                                    status_code=409)
            return None
        if not known:
            return await asyncio.to_thread(proposals.call_tool, name, args, agent=agent, session=session)
        reason = clean(body.get("reason") or args.get("reason"), 300)
        work = await asyncio.to_thread(lambda: proposals.plan(name, args, write=not _looks_read_only(name), agent=agent,
                                                              session=session, mode=mode, proposal=wanted, reason=reason))
        return None if work is None else await asyncio.to_thread(work)

    async def _watch(request: Any, body: dict[str, Any], name: str, args: dict[str, Any]) -> Any:
        """Read what a write may change, before it runs; the answer writes its journal line afterwards."""
        import asyncio

        def clean(value: Any, limit: int = 80) -> str:
            return "".join(c for c in str(value or "") if c.isprintable()).strip()[:limit]

        head, engine = request.headers, proposals.changes
        agent = clean(head.get("x-agent-id") or body.get("agent") or body.get("caller"))
        session = clean(head.get("x-agent-session") or body.get("_session") or body.get("session"), 120)
        reason = clean(body.get("reason") or args.get("reason"), 300)
        if _looks_read_only(name):
            engine.looked(name, args, session or agent)
            return None
        try:
            watch = await asyncio.to_thread(lambda: engine.begin(name, args, session=session or agent))
        except Exception:  # noqa: BLE001 - the write goes on; its line says that it was not seen
            log.debug("could not look at what %s will change", name, exc_info=True)
            watch = None

        async def done(result: Any, ok: bool, ms: int, error: str) -> None:
            try:
                await asyncio.to_thread(lambda: engine.note(watch, name, args, value_of(result) if ok else None, agent=agent, session=session,
                                                            reason=reason, ok=ok, error=error, ms=ms))
            except Exception:  # noqa: BLE001 - the journal never breaks a write that already happened
                engine.drop(watch)
                log.debug("could not journal %s", name, exc_info=True)

        return done

    async def tools_route(_request: _Request) -> Any:
        cat = catalogue()
        if proposals is not None:                                  # whether each write can be taken back is said before it is made
            cat = [t if t["annotations"].get("readOnlyHint") else {**t, "x-undo": proposals.changes.promise(t["name"], t["annotations"])} for t in cat]
        text = instructions
        if proposals is not None:
            taken = {t["name"] for t in cat}
            cat += [t for t in proposals.catalog() if t["name"] not in taken]
            text = (text + "\n\n" if text else "") + (
                "To change something without touching it until the person decides, call proposal_open first: your next writes are "
                "kept apart as changes, reads show them, and proposal_ready hands them over.")
        installed["tools"] = [t["name"] for t in cat]
        return {"instructions": text, "tools": cat, "contract": "shared", "app": app_id}

    async def call_route(request: _Request) -> Any:
        import secrets as _secrets
        header = request.headers.get("authorization", "")
        given = header[7:].strip() if header.lower().startswith("bearer ") else ""
        expected = _token()
        if token and (not given or not expected or not _secrets.compare_digest(given, expected)):
            return JSONResponse({"ok": False, "error": "Invalid MCP token."}, status_code=401)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        name = str(body.get("name") or body.get("tool") or "")
        args = body.get("arguments") or body.get("args") or {}
        routes = _routes()
        route = routes.get(name)
        if route is None and not (proposals is not None and proposals.has_tool(name)):
            return JSONResponse({"ok": False, "error": f"unknown tool: {name}", "tools": sorted(routes)}, status_code=404)
        model = _body_model(route) if route is not None else None
        args = dict(args) if isinstance(args, dict) else {}
        t0 = time.monotonic()
        watched: Any = None
        try:
            apart = await as_proposal(request, body, name, args, route is not None)
            if apart is None and proposals is not None:
                watched = await _watch(request, body, name, args)
            if apart is not None:
                result = apart
            elif model is not None:
                parsed = model.model_validate(args if isinstance(args, dict) else {})
                result = route.endpoint(parsed)
            else:
                result = route.endpoint()
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:  # noqa: BLE001
            ms = int((time.monotonic() - t0) * 1000)
            status_ = getattr(exc, "status", None) or getattr(exc, "status_code", None) or 400
            msg = getattr(exc, "message", None) or str(exc)
            if type(exc).__name__ == "ValidationError":
                status_ = 400
            record_call(name, False, ms, caller=str(body.get("caller") or ""), error=msg)
            if watched is not None:
                await watched(None, False, ms, msg)
            return JSONResponse({"ok": False, "error": msg, "code": getattr(exc, "code", None)}, status_code=int(status_))
        ms = int((time.monotonic() - t0) * 1000)
        record_call(name, True, ms, caller=str(body.get("caller") or ""))
        if watched is not None:
            await watched(result, int(getattr(result, "status_code", 200)) < 400, ms, "")
        if hasattr(result, "body") and hasattr(result, "status_code"):
            return result  # already a Response
        return result

    async def changes_route(request: _Request) -> Any:
        """What the agents changed, and undoing any of it (:mod:`hoard_link.fam_undo`)."""
        import asyncio
        import secrets as _secrets
        from .fam_undo import answer
        header = request.headers.get("authorization", "")
        given = header[7:].strip() if header.lower().startswith("bearer ") else ""
        expected = _token()
        if token and (not given or not expected or not _secrets.compare_digest(given, expected)):
            return JSONResponse({"ok": False, "error": "Invalid MCP token."}, status_code=401)
        verb = {"plan": "plan", "apply": "apply"}.get(request.url.path.rstrip("/").rsplit("/", 1)[-1], "list")
        asked: Any = dict(request.query_params)
        if verb != "list":
            try:
                asked = await request.json()
            except Exception:  # noqa: BLE001
                asked = {}
        found, status_ = await asyncio.to_thread(answer, proposals.changes, verb, asked if isinstance(asked, dict) else {})
        return JSONResponse(found, status_code=status_, headers={"Cache-Control": "no-store"})

    before = len(getattr(getattr(app, "router", None), "routes", None) or [])
    app.add_api_route(prefix + "tools", tools_route, methods=["GET"], include_in_schema=False)
    app.add_api_route(prefix + "call", call_route, methods=["POST"], include_in_schema=False)
    if proposals is not None:
        app.add_api_route(prefix + "changes", changes_route, methods=["GET"], include_in_schema=False)
        app.add_api_route(prefix + "changes/plan", changes_route, methods=["POST"], include_in_schema=False)
        app.add_api_route(prefix + "changes/apply", changes_route, methods=["POST"], include_in_schema=False)
    # Routes match in order, and an app that serves a built frontend usually
    # ends with a catch-all (GET /{path:path} → index.html, or /api/{rest} →
    # 404). Installed last, ours would never be reached: move them first.
    routes = getattr(getattr(app, "router", None), "routes", None)
    if isinstance(routes, list) and len(routes) > before:
        ours = routes[before:]
        del routes[before:]
        routes[0:0] = ours
    installed["contract"] = True
    return installed


def descriptions_from_fastmcp_source(path: str) -> dict[str, str]:
    """Tool descriptions from a FastMCP adapter's source (``@mcp.tool`` or
    ``@tool`` functions and their docstrings), read with ``ast`` — no import of
    ``mcp`` needed. Used to give ``install_fastapi`` the same texts the
    stdio bridge shows, so the shared catalogue and the MCP one agree."""
    import ast
    try:
        tree = ast.parse(open(path, "r", encoding="utf-8").read())
    except (OSError, SyntaxError):
        return {}
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        # FastMCP("name", instructions="...") → the catalogue's instructions
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "FastMCP":
            for kw in node.keywords:
                if kw.arg == "instructions":
                    try:
                        val = ast.literal_eval(kw.value)
                    except (ValueError, SyntaxError):
                        val = None
                    if isinstance(val, str):
                        out["__instructions__"] = val
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        is_tool = False
        name = node.name
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            # ``@mcp.tool`` / ``@server.tool(...)`` and a plain ``@tool`` (an adapter's own decorator)
            if (isinstance(target, ast.Attribute) and target.attr == "tool") or (isinstance(target, ast.Name) and target.id == "tool"):
                is_tool = True
                if isinstance(dec, ast.Call):
                    for kw in dec.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            name = str(kw.value.value)
        if is_tool:
            doc = ast.get_docstring(node) or ""
            if doc:
                out[name] = doc
    return out


_READ_VERBS = ("search", "list", "get", "read", "lookup", "status", "stats", "info", "find", "recent", "check",
               "libraries", "catalog", "history", "recall", "timeline", "sources", "due", "export", "why")


def _looks_read_only(name: str) -> bool:
    parts = name.lower().split("_")
    return any(p in _READ_VERBS for p in parts) and not any(p in ("add", "set", "delete", "remove", "create", "install",
                                                                  "index", "run", "start", "stop", "write", "save",
                                                                  "update", "review", "import") for p in parts)


__all__ = ["configure", "status", "emit", "muted", "Muted", "call", "chat", "stream_chat", "link_status", "record_call", "health_block", "install_fastapi",
           "descriptions_from_fastmcp_source", "FAMILY_VERSION"]
