"""What an app says when it asks the language model for something, and what it is told while it waits (``docs/commons/model-queue.md``).

Everything that uses the family's model goes through one queue. This module is the caller's side of it, for any client: ``link.chat``, the Hub or a
plain ``httpx.post(..., headers=modelq.headers(task="ocr-fix"))``.

* :func:`task` names what the calls inside it are for and how much they can wait. Nothing has to be said: inside a request that came from the page
  after a click or a key it is ``person``; from the page on its own, ``sight``; from a thread, a schedule or an agent with nobody in front, ``back``.
* :func:`person_turn` opens the turn of a person where there is no page (a voice, a message from the phone).
* The turn travels: :func:`passing` is what a call to another app carries, and :func:`incoming` what it puts back on the other side.
* :func:`waits` lists the calls of this app that are waiting, with their place and time; :func:`cancel` stops one, also in the server.
* :func:`served` says what became of a piece of work.

The standard library only."""

from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

NEEDS = ("person", "sight", "due", "back", "night")
MACHINE = ("due", "back", "night")
TURN_HEADER, CLASS_HEADER, TASK_HEADER, WORK_HEADER = "X-Hoard-Turn", "X-Hoard-Class", "X-Hoard-For", "X-Hoard-Work"
TICKET_HEADER = "X-Hoard-Ticket"
NOTE = ": hoard "
SEEN_S = 900.0              # a turn older than this is no longer somebody waiting
JOB_S = 180.0               # and in a job it left running, not even that: by then the person has gone to do something else
_TURN = re.compile(r"[a-z0-9-]{1,20}\.[a-z0-9._-]{1,60}\.(\d{9,11})\.[A-Za-z0-9]{6,40}")
_TAILNET = ipaddress.ip_network("100.64.0.0/10")
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_context: contextvars.ContextVar[Mapping[str, Any]] = contextvars.ContextVar("hoard_modelq", default={})


def _app() -> str:
    from . import family

    return str(family.status().get("app") or "")


# ---------------------------------------------------------------------------------------------- what this call is for
def current() -> dict[str, Any]:
    """What is known here of the call that would be made: ``{task, need, turn, due, work, fresh, title}``."""
    c = dict(_context.get())
    if c.pop("job", None) and c.get("turn") and turn_age(str(c["turn"])) > JOB_S:
        del c["turn"]
        if c.get("need") in ("person", "sight"):
            del c["need"]
    where, auto = c.pop("where", None), c.pop("auto", None)
    if where and not c.get("task"):
        c["task"] = where
    if auto and not c.get("work"):
        c["work"] = auto
    return c


def _piece() -> str:
    """One request, or one run of a job, is a piece of work of its own: what it proposes is told apart by it, and so is what it spent."""
    return "r_" + secrets.token_hex(6)


def within(name: str) -> contextlib.AbstractContextManager[dict[str, Any]]:
    """Inside a tool, a route or a job: its name is the function's when nobody gives a better one."""
    return _with(where=str(name or "")[:60] or None)


def kept() -> dict[str, Any]:
    """What a job takes with it when it is left for later: ``with modelq.resumed(kept, "index"):`` when it runs."""
    return {**{k: v for k, v in _context.get().items() if k not in ("where", "task", "auto")}, "job": True} if _context.get() else {}


def resumed(values: Optional[Mapping[str, Any]], name: str = "") -> contextlib.AbstractContextManager[dict[str, Any]]:
    return _replaced({**(values or {}), "auto": _piece(), **({"where": name[:60]} if name else {})})


@contextlib.contextmanager
def _with(**values: Any) -> Iterator[dict[str, Any]]:
    now = {**_context.get(), **{k: v for k, v in values.items() if v is not None}}
    mark = _context.set(now)
    try:
        yield now
    finally:
        _context.reset(mark)


def task(name: str = "", *, need: Optional[str] = None, due: Optional[float] = None, work: Optional[str] = None, fresh: Optional[bool] = None,
         title: Optional[str] = None) -> contextlib.AbstractContextManager[dict[str, Any]]:
    """``with modelq.task("chapter-summary", need="back"):`` for every call to the model made inside, with whatever client.

    ``need``: ``person``, ``sight``, ``due`` (with ``due``, seconds since 1970), ``back`` or ``night``. ``work``: the piece of work it is part of,
    so that keeping or discarding it counts for or against this function. ``fresh``: another answer to the same question."""
    if need is not None and need not in NEEDS:
        raise ValueError(f"need is one of {', '.join(NEEDS)}")
    return _with(task=name or None, need=need or ("due" if due else None), due=due, work=work, fresh=fresh, title=title)


def said(*, turn: Optional[str] = None, title: Optional[str] = None) -> contextlib.AbstractContextManager[dict[str, Any]]:
    """What came written in a request instead of in its headers: the turn of the person and a title for the line of the queue."""
    return _with(turn=turn if turn and _TURN.fullmatch(turn) else None, title=title or None)


def new_turn(how: str = "page", app: str = "") -> str:
    clean = lambda text, n: re.sub(r"[^a-z0-9_-]+", "-", str(text or "").lower()).strip("-")[:n]      # noqa: E731
    return f"{clean(how, 20) or 'page'}.{clean(app or _app(), 60) or 'app'}.{int(time.time())}.{secrets.token_hex(4)}"


def person_turn(how: str = "page", turn: str = "") -> contextlib.AbstractContextManager[dict[str, Any]]:
    """Somebody has just asked for this and waits for it: ``with modelq.person_turn("voice"):``. ``turn`` goes on with one that was already open."""
    return _with(turn=turn or new_turn(how), need="person")


def open_turn(how: str = "page", app: str = "") -> str:
    """The same for the rest of this request, for a route that hands its work to tasks of its own: they take the turn with them. Inside a turn
    that is already open it changes nothing."""
    c = dict(_context.get())
    if not c.get("turn"):
        c.update(turn=new_turn(how, app), need="person")
        _context.set(c)
    return str(c["turn"])


def nobody() -> contextlib.AbstractContextManager[dict[str, Any]]:
    """What is left running after the person has been answered: ``with modelq.nobody():``. It is ``back``, without having said that it can wait
    for a model that is not there (``task(need="back")`` says so)."""
    return _replaced({k: v for k, v in _context.get().items() if k not in ("turn", "need")})


@contextlib.contextmanager
def _replaced(values: dict[str, Any]) -> Iterator[dict[str, Any]]:
    mark = _context.set(values)
    try:
        yield values
    finally:
        _context.reset(mark)


def need_of(values: Optional[Mapping[str, Any]] = None) -> str:
    """The class this call will be served as, as far as can be known here."""
    c = current() if values is None else values
    need = str(c.get("need") or "")
    if c.get("turn") and need in ("", "person"):
        return "person" if turn_age(str(c["turn"])) <= SEEN_S else "sight"
    if need == "person":
        return "sight"
    return need or ("due" if c.get("due") else "back")


def turn_age(turn: str) -> float:
    m = _TURN.fullmatch(turn or "")
    return time.time() - int(m.group(1)) if m else float("inf")


def headers(task: str = "", *, need: str = "", due: Optional[float] = None, work: str = "", fresh: Optional[bool] = None, ticket: str = "",
            app: str = "") -> dict[str, str]:
    """The headers of a call to the model: what is said here over what is known from around it."""
    said = {"task": task, "need": need, "due": due, "work": work, "fresh": fresh}
    c = {**current(), **{k: v for k, v in said.items() if v not in (None, "")}}
    out = {"X-Hoard-App": app or _app(), TASK_HEADER: c.get("task"), CLASS_HEADER: c.get("need"), TURN_HEADER: c.get("turn"),
           "X-Hoard-Due": c.get("due"), WORK_HEADER: c.get("work"), "X-Hoard-Fresh": "1" if c.get("fresh") else None, TICKET_HEADER: ticket}
    return {k: _plain(v) for k, v in out.items() if v not in (None, "")}


def _plain(value: Any) -> str:
    return str(value).encode("ascii", "ignore").decode("ascii").replace("\r", " ").replace("\n", " ")[:200]


def new_ticket() -> str:
    return "q_" + secrets.token_hex(8)


# ---------------------------------------------------------------------------------------------- from one app to the next
def passing() -> dict[str, str]:
    """What a call to another app takes with it, so that what that one asks the model is waited for by the same person (or by nobody)."""
    c = current()
    need = need_of(c) if c.get("need") or c.get("turn") else ""
    out = {TURN_HEADER: c.get("turn") if need in ("person", "sight") else None, CLASS_HEADER: need, WORK_HEADER: c.get("work")}
    return {k: _plain(v) for k, v in out.items() if v}


def understood(headers: Mapping[str, str]) -> dict[str, Any]:
    """What a request says of who is waiting for it. ``headers`` with lowercase names."""
    turn = str(headers.get("x-hoard-turn") or "")
    need = str(headers.get("x-hoard-class") or "").strip().lower()
    out: dict[str, Any] = {}
    if turn and _TURN.fullmatch(turn):
        out["turn"] = turn
    if need in NEEDS:
        out["need"] = need
    elif not turn and headers.get("sec-fetch-mode") and headers.get("sec-fetch-dest") in ("empty", "", None):
        out["need"] = "sight"                   # the page asks on its own: to be drawn, or because it looks again every so often
    if headers.get("x-hoard-work"):
        out["work"] = str(headers["x-hoard-work"])[:200]
    return out


def incoming(headers: Mapping[str, str]) -> contextlib.AbstractContextManager[dict[str, Any]]:
    """While a request is attended, what it said of who waits for it."""
    return _replaced(understood({str(k).lower(): v for k, v in headers.items()}))


def attend(headers: Mapping[str, str]) -> None:
    """The same for a server that attends each connection in a thread of its own: it holds until the next request of that connection."""
    _context.set({**understood({str(k).lower(): str(v) for k, v in headers.items()}), "auto": _piece()})


def body() -> dict[str, Any]:
    """The same as :func:`headers` for ``POST /api/link/chat`` of the Hub, which takes it in the body."""
    c = current()
    return {k: c[k] for k in ("task", "need", "turn", "due", "work", "fresh", "title") if c.get(k) not in (None, "", False)}


_PART = re.compile(r"[a-z][a-z_-]{1,23}")


def name_of(path: str) -> str:
    """``/api/chapters/3/summary`` is ``chapters-summary``: a name for a function that gave itself none."""
    parts = [p for p in path.lower().split("/") if _PART.fullmatch(p) and p not in ("api", "agent", "call", "ui")]
    return "-".join(parts[-3:]).replace("_", "-")[:60]


_META = {"hoard/turn": TURN_HEADER, "hoard/class": CLASS_HEADER, "hoard/work": WORK_HEADER}


def tool_meta() -> dict[str, str]:
    """The same as :func:`passing` for the ``_meta`` of an MCP call to an app of the family."""
    said = passing()
    return {k: said[h] for k, h in _META.items() if h in said}


def of_meta(meta: Any) -> dict[str, str]:
    """The headers that were said in the ``_meta`` of a call: a mapping, or what the SDK makes of it."""
    if meta is not None and not isinstance(meta, Mapping):
        meta = getattr(meta, "model_extra", None)
    return {h: str(meta[k]) for k, h in _META.items() if meta.get(k)} if isinstance(meta, Mapping) else {}


class Middleware:
    """Pure ASGI: every request is attended knowing who waits for it. It adds nothing to the answer."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        seen = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or ()
                if k.lower() in (b"x-hoard-turn", b"x-hoard-class", b"x-hoard-work", b"sec-fetch-mode", b"sec-fetch-dest")}
        with _replaced({**understood(seen), "auto": _piece(), "where": name_of(str(scope.get("path") or ""))}):
            await self.app(scope, receive, send)


# ---------------------------------------------------------------------------------------------- the calls of this app that wait
_lock = threading.Lock()
_calls: dict[str, dict[str, Any]] = {}


def note_of(line: str) -> Optional[dict[str, Any]]:
    """What the queue says in a line of the stream, or ``None`` for any other line."""
    if not line.startswith(NOTE):
        return None
    try:
        data = json.loads(line[len(NOTE):])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class Whole:
    """An answer that came in pieces, put together as if it had come in one."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.thought: list[str] = []
        self.calls: dict[int, dict[str, Any]] = {}
        self.head: dict[str, Any] = {}
        self.usage: Any = None
        self.finish: Optional[str] = None

    def add(self, chunk: dict[str, Any]) -> None:
        for key in ("id", "model", "created"):
            self.head.setdefault(key, chunk.get(key))
        self.usage = chunk.get("usage") or self.usage
        choice = next((c for c in chunk.get("choices") or [] if c.get("index", 0) == 0), {})
        self.finish = choice.get("finish_reason") or self.finish
        delta = choice.get("delta") or {}
        if isinstance(delta.get("content"), str):
            self.text.append(delta["content"])
        thought = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(thought, str):
            self.thought.append(thought)
        for i, tool in enumerate(delta.get("tool_calls") or []):
            saved = self.calls.setdefault(tool.get("index", i), {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
            saved["id"] = tool.get("id") or saved["id"]
            for key in ("name", "arguments"):
                saved["function"][key] += (tool.get("function") or {}).get(key) or ""

    def body(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": "".join(self.text)}
        if self.thought:
            message["reasoning_content"] = "".join(self.thought)
        if self.calls:
            message["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        return {**self.head, "object": "chat.completion", "choices": [{"index": 0, "message": message, "finish_reason": self.finish}], "usage": self.usage}


@contextlib.contextmanager
def call(ticket: str, *, base: str = "", stop: Optional[Callable[[], None]] = None, on_wait: Optional[Callable[[dict[str, Any]], None]] = None) -> Iterator[Callable[[dict[str, Any]], None]]:
    """While one call to the model lasts: it is in :func:`waits`, and what the block gets is to be called with each note of the queue."""
    c = current()
    row = {"ticket": ticket, "task": c.get("task") or "", "title": c.get("title") or "", "class": need_of(c), "state": "running", "since": time.time(), "base": base, "stop": stop,
           "turn": c.get("turn") or "", "place": 0, "eta_s": None, "es": "", "en": "", "told": False}
    with _lock:
        _calls[ticket] = row

    def tell(note: dict[str, Any]) -> None:
        with _lock:
            row.update({k: note[k] for k in ("state", "place", "eta_s", "es", "en", "why", "back_at") if k in note}, told=True, at=time.time())
        if on_wait is not None:
            on_wait(dict(note))

    try:
        yield tell
    finally:
        with _lock:
            _calls.pop(ticket, None)


def waits(*, everything: bool = False) -> list[dict[str, Any]]:
    """The calls of this process the queue has said something about (all of them with ``everything``), the ones somebody is looking at first."""
    with _lock:
        rows = [{k: v for k, v in r.items() if k not in ("stop", "base", "told")} for r in _calls.values() if everything or r["told"]]
    return sorted(rows, key=lambda r: (NEEDS.index(r["class"]) if r["class"] in NEEDS else 9, r["since"]))


def cancel(ticket: str) -> bool:
    """Stops one call of this app: here and in the server."""
    with _lock:
        row = _calls.get(ticket)
    if row is None:
        return False
    if row["base"]:
        _post(row["base"], "cancel", {"ticket": ticket, "mine": True})
    if row["stop"] is not None:
        row["stop"]()
    return True


# ---------------------------------------------------------------------------------------------- where the queue is
def _file() -> Path:
    import os

    home = os.environ.get("HOARD_HOME", "").strip()
    return (Path(home).expanduser() if home else Path.home() / ".hoard") / "model-queue.json"


def root_of(url: str) -> str:
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def remember(base: str, model: str) -> None:
    """The queue's address, kept for when the model is unloaded and nobody lists it: what can wait goes and waits there."""
    path = _file()
    row = {"base": base.rstrip("/"), "model": model}
    try:
        if json.loads(path.read_text(encoding="utf-8")) == row:
            return
    except (OSError, ValueError):
        pass
    try:
        from .atomic import write_json_atomic

        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, row)
    except OSError:
        pass


def remembered() -> Optional[dict[str, str]]:
    try:
        row = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) and row.get("base") and row.get("model") else None


def near(url: str) -> bool:
    """Whether an address is of this house: what is said of a call is only said to our own machines."""
    host = (urlsplit(url or "").hostname or "").lower()
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".internal", ".ts.net", ".localhost"))
    return ip.is_private or ip.is_loopback or ip in _TAILNET


_known: tuple[float, float, str] = (0.0, 0.0, "")          # (when it was looked at, the file's time, the queue's root)


def is_queue(url: str) -> bool:
    """Whether what listens there is the queue: it signed an answer before (:func:`learn`)."""
    global _known
    now = time.monotonic()
    if not _known[0] or now - _known[0] > 2.0:
        try:
            changed = _file().stat().st_mtime
        except OSError:
            changed = 0.0
        root = _known[2] if changed and changed == _known[1] else root_of((remembered() or {}).get("base", ""))
        _known = (now, changed, root)
    return bool(_known[2]) and root_of(url) == _known[2]


def learn(url: str, model: str, signed: bool) -> None:
    """After an answer: whoever gave it signs (``X-Hoard-Ticket``) when it is the queue. No request is made to find out."""
    global _known
    known = is_queue(url)
    if signed and near(url):
        if not known or (remembered() or {}).get("model") != model:
            path = urlsplit(url).path
            remember(root_of(url) + (path[: path.index("/v1") + 3] if "/v1" in path else "/v1"), model)
            _known = (0.0, 0.0, "")
    elif known and not signed:
        try:
            _file().unlink()
        except OSError:
            pass
        _known = (0.0, 0.0, "")


_ASKS = ("/chat/completions", "/completions", "/responses", "/api/chat", "/api/generate")


def _to_the_model(method: str, url: str) -> bool:
    path = urlsplit(url).path
    return method == "POST" and path.endswith(_ASKS) and (is_queue(url) or "/api/global-model/" in path and near(url))


def watch_httpx(app: str = "") -> bool:
    """An app that asks the model with a client of its own says who waits too, without a line of code: the headers are put on what goes to the
    queue, and only there. :func:`install` calls it."""
    try:
        import httpx
    except ImportError:
        return False
    if getattr(httpx.Client.send, "hoard_modelq", False):
        return False

    def dress(request: Any) -> None:
        try:
            if "x-hoard-app" not in request.headers and _to_the_model(request.method, str(request.url)):
                request.headers.update(headers(app=app))
        except Exception:  # noqa: BLE001 - it goes as it was
            pass

    def signed(request: Any, response: Any) -> None:
        try:
            if request.method == "POST" and "x-hoard-ticket" in response.headers and not is_queue(str(request.url)):
                model = json.loads(request.content).get("model")
                if model:
                    learn(str(request.url), str(model), True)
        except Exception:  # noqa: BLE001 - it is learnt the next time
            pass

    plain, plain_async = httpx.Client.send, httpx.AsyncClient.send

    def send(self: Any, request: Any, **more: Any) -> Any:
        dress(request)
        response = plain(self, request, **more)
        signed(request, response)
        return response

    async def send_async(self: Any, request: Any, **more: Any) -> Any:
        dress(request)
        response = await plain_async(self, request, **more)
        signed(request, response)
        return response

    for mine, theirs in ((send, plain), (send_async, plain_async)):
        mine.__doc__, mine.__name__, mine.hoard_modelq = theirs.__doc__, "send", True  # type: ignore[attr-defined]
    httpx.Client.send, httpx.AsyncClient.send = send, send_async  # type: ignore[method-assign]
    return True


def _post(base: str, what: str, body: dict[str, Any], timeout: float = 4.0) -> Optional[dict[str, Any]]:
    request = urllib.request.Request(f"{root_of(base)}/hoard/{what}", data=json.dumps(body).encode("utf-8"), method="POST", headers={"Content-Type": "application/json"})
    try:
        with _opener.open(request, timeout=timeout) as answer:
            return json.loads(answer.read() or b"{}")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def queue(timeout: float = 3.0) -> Optional[dict[str, Any]]:
    """The whole queue as it is now, or ``None`` when it does not answer."""
    row = remembered()
    if row is None:
        return None
    try:
        with _opener.open(root_of(row["base"]) + "/hoard/queue", timeout=timeout) as answer:
            data = json.loads(answer.read())
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def served(work: str, *, kept: int = 0, discarded: int = 0) -> bool:
    """What became of a piece of work, in all: saying it again replaces it. In the background and never an error."""
    row = remembered()
    if row is None or not work:
        return False
    threading.Thread(target=_post, args=(row["base"], "served", {"work": work, "kept": kept, "discarded": discarded}), name="hoard-modelq-served", daemon=True).start()
    return True


# ---------------------------------------------------------------------------------------------- the page
WAITS_PATH, CANCEL_PATH, SCRIPT_PATH = "/api/family/model/waits", "/api/family/model/cancel", "/api/family/modelq.js"


def answer(method: str, path: str, body: Any = None) -> Optional[tuple[int, dict[str, Any]]]:
    """``(status, body)`` of the module's routes, for a server that is not Starlette; ``None`` for any other path."""
    if method == "GET" and path == WAITS_PATH:
        return 200, {"ok": True, "waits": waits(), "now": time.time()}
    if method == "POST" and path == CANCEL_PATH:
        done = cancel(str((body or {}).get("ticket") or "")) if isinstance(body, dict) else False
        return (200, {"ok": True}) if done else (404, {"ok": False, "error": "unknown ticket"})
    return None


def install(app: Any) -> bool:
    """The middleware and the two routes in a FastAPI or Starlette app. ``install_spa`` calls it on its own; twice changes nothing."""
    from starlette.responses import JSONResponse

    if getattr(app.state, "hoard_modelq", False):
        return False

    async def seen(request: Any) -> Any:
        status, data = answer("GET", WAITS_PATH) or (404, {})
        return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})

    async def stop(request: Any) -> Any:
        import asyncio

        try:
            body = await request.json()
        except ValueError:
            body = None
        status, data = await asyncio.to_thread(answer, "POST", CANCEL_PATH, body) or (404, {})
        return JSONResponse(data, status_code=status)

    routes = getattr(app.router, "routes", None)
    before = len(routes) if isinstance(routes, list) else 0
    app.add_route(WAITS_PATH, seen, methods=["GET"], include_in_schema=False)
    app.add_route(CANCEL_PATH, stop, methods=["POST"], include_in_schema=False)
    if isinstance(routes, list) and len(routes) > before:
        ours = routes[before:]
        del routes[before:]
        routes[0:0] = ours
    app.add_middleware(Middleware)
    app.state.hoard_modelq = True
    watch_httpx()
    return True


__all__ = ["NEEDS", "MACHINE", "Middleware", "task", "person_turn", "open_turn", "nobody", "current", "need_of", "headers", "passing", "incoming", "attend", "said", "body", "within", "kept", "resumed", "tool_meta", "of_meta", "understood", "new_turn", "new_ticket", "note_of", "Whole", "call",
           "waits", "cancel", "queue", "served", "remember", "remembered", "near", "is_queue", "learn", "watch_httpx", "answer", "install"]
