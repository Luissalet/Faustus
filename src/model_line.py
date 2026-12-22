"""What Faustus tells the family's model queue about each call, and what it hears from it while the call waits.

The queue stands in front of the model of the Sparks (Prometheus, `docs/QUEUE.md` there; `src/hoard_link/modelq.py` is the
part every app shares). A turn a person has just started goes in at once; the work nobody is waiting for says so, gives way
and is paused half way without losing a word. What a call waits in that line is not the model failing to answer, so none
of the turn's deadlines counts it.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import re
import sys
import time
from typing import Any, Dict, Iterator, Optional, Set

import httpx

from src.hoard_link import modelq

logger = logging.getLogger(__name__)

APP = "faustus"
IN_LINE = ("waiting", "paused", "away")
TELL_AFTER_S = 1.5         # a shorter wait is not worth a line in the conversation
WAIT_LIMIT_S = 12 * 3600.0  # a night with the model put away fits in; what waits longer is said to have failed, not left there for days
SILENCE_S = 60.0           # the queue speaks every few seconds; more than this without a word is a dead connection
#: Files a call goes through on its way out: the one before them is the one that knows what it is for.
_HELPERS = {"llm_core", "model_line", "fresh_llm", "llm_trace", "utility_model", "model_hedge", "runner", "tasks", "events", "base_events", "brain", "first_token_deadline",
            "stream_recovery", "agent_mailbox"}


# ── who is waiting ──────────────────────────────────────────────────────────

def person_asks(request: Any, how: str = "chat", *, fresh: bool = False) -> None:
    """A person has just asked for what this request starts: the run it leaves behind goes on being theirs. Nothing when it
    is the model's own tools, or a program with a key, that ask."""
    from core.middleware import is_agent_channel

    if is_agent_channel(request) or getattr(getattr(request, "state", None), "api_token", False):
        return
    modelq.open_turn(how, APP)
    # Asking for the same again on purpose is not wanting the answer it gave before.
    modelq._context.set({**modelq._context.get(), "where": how, **({"fresh": True} if fresh else {})})             # noqa: SLF001


def somebody(how: str) -> Any:
    """Somebody has just asked for this where there is no page: ``with somebody("phone"):``."""
    return modelq.person_turn(how, modelq.new_turn(how, APP))


def person_headers(how: str) -> Dict[str, str]:
    """What a call to our own chat takes with it when it goes in with the token of the house and there is a person behind: the
    phone, an answer to a question. The turn that is already open, or a new one."""
    if modelq.current().get("turn"):
        return modelq.passing()
    with somebody(how):
        return modelq.passing()


def _purpose(default: str = "") -> str:
    """The name of the part of Faustus that makes the call, for a call that says nothing: the first file outside the ones that
    only carry it."""
    frame = sys._getframe(2)
    for _ in range(60):
        if frame is None:
            break
        path = frame.f_code.co_filename.replace("\\", "/")
        name = path.rsplit("/", 1)[-1].removesuffix(".py")
        if ("/src/" in path or "/routes/" in path or "/services/" in path) and name not in _HELPERS:
            return "chat" if name in ("agent_loop", "agent_runs", "chat_routes", "chat_handler") else re.sub(r"_routes$", "", name).replace("_", "-")
        frame = frame.f_back
    return default


def headers(workload: Optional[str] = None, purpose: str = "") -> Dict[str, str]:
    """The headers of one call to the model of the Sparks."""
    background = str(workload or "").lower() == "background"
    said = modelq.current()
    own = said.get("task") if modelq._context.get().get("task") else ""        # noqa: SLF001 - the name of the route is not the function's
    task = own or purpose or _purpose(str(said.get("task") or "") or ("" if background else "chat"))
    if background and said.get("need") in (None, "person", "sight"):
        with modelq.nobody(), modelq.task(need="back"):                          # a title, a memory: the person is not waiting for it
            return modelq.headers(task=task, app=APP)
    return modelq.headers(task=task, app=APP)


_family: contextvars.ContextVar[bool] = contextvars.ContextVar("model_line_family", default=False)


@contextlib.contextmanager
def calling(family: bool) -> Iterator[None]:
    """While a tool is called: only an app of the family is told who waits for its answer."""
    mark = _family.set(bool(family))
    try:
        yield
    finally:
        _family.reset(mark)


def tool_options() -> Dict[str, Any]:
    said = modelq.tool_meta() if _family.get() else {}
    return {"meta": said} if said else {}


# ── what is waiting now ─────────────────────────────────────────────────────

#: The run of an automation that everything called from here belongs to.
_automation: contextvars.ContextVar[str] = contextvars.ContextVar("model_line_automation", default="")
_in_line: Dict[int, str] = {}


def automation(run_id: str) -> None:
    """From here on, in this task, the calls are made by that run of an automation."""
    _automation.set(str(run_id or ""))


def _enter(call: Any, who: str) -> None:
    _in_line[id(call)] = who


def _leave(call: Any) -> None:
    _in_line.pop(id(call), None)


@contextlib.contextmanager
def away() -> Iterator[None]:
    """While nothing is asked because the model is not there."""
    call = object()
    _enter(call, _automation.get())
    try:
        yield
    finally:
        _leave(call)


def automations_waiting() -> Set[str]:
    """The runs of automations with a call that waits for the model at this moment."""
    return {who for who in _in_line.values() if who}


def gave_up() -> str:
    return f"El modelo no ha vuelto en {round(WAIT_LIMIT_S / 3600)} h. Cárgalo y vuelve a intentarlo"


# ── what the queue says ─────────────────────────────────────────────────────

class Wait:
    """One call while it is in the line: how long it has been there, and what is worth telling the person."""

    def __init__(self, workload: Optional[str] = None, purpose: str = "") -> None:
        self.workload = workload
        self.purpose = purpose      # who makes the call, seen from here: the task that reads the stream no longer knows
        self.state = ""
        self.since = 0.0            # since when, while it is there
        self.total = 0.0            # and what it was there before
        self.told = ""
        self.who = _automation.get()

    def waited(self) -> float:
        return self.total + (time.monotonic() - self.since if self.state in IN_LINE else 0.0)

    def _now(self, state: str) -> None:
        if (state in IN_LINE) != (self.state in IN_LINE):
            self.total, self.since = self.waited(), time.monotonic()
        self.state = state
        (_enter if state in IN_LINE else lambda call, _who: _leave(call))(self, self.who)

    def answered(self) -> None:
        """The model is writing, or the call is over: from here on, the time counts."""
        self._now("")

    def too_long(self) -> bool:
        return self.state in IN_LINE and self.waited() > WAIT_LIMIT_S

    def heard(self, line: str, model: str = "") -> Optional[str]:
        """The event for the conversation when `line` says something new of the wait; None for any other line."""
        note = modelq.note_of(line)
        if note is None:
            return None
        state = str(note.get("state") or "")
        self._now(state)
        if state not in IN_LINE or self.told == state or time.monotonic() - self.since < TELL_AFTER_S:
            return None
        self.told = state
        return event(str(note.get("es") or ""), model=model)


def event(text: str, *, model: str = "", attempt: int = 0) -> str:
    """A line of the conversation about the model's queue, on the road the notices of the Sparks already take."""
    return "data: " + json.dumps({"type": "harness_check", "status": "model_notice", "reason": "sparks_service_unavailable", "retry": attempt,
                                  "waiting": True, "model": model, "detail": text, "message": text}, ensure_ascii=False) + "\n\n"


_wait: contextvars.ContextVar[Optional[Wait]] = contextvars.ContextVar("model_line_wait", default=None)


def begin(workload: Optional[str] = None) -> Wait:
    """A new call. The object is shared by the task that reads the stream and the one that keeps its deadline."""
    wait = Wait(workload, _purpose())
    _wait.set(wait)
    return wait


def waiting() -> Optional[Wait]:
    return _wait.get()


def away_text(raw: Any) -> str:
    """What the queue says when it will not be now, inside an error of a call: «Modelo descargado, vuelve a las 7:00», or that the person
    stopped it."""
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    found = re.search(r"(Modelo descargado|El modelo (?:se está cargando|no responde|no ha vuelto)|Parado por ti en la cola)[^\"\\}]*", text)
    return found.group(0).split(". ")[0].strip().rstrip(".") if found else ""


# ── a whole answer, asked for in pieces ─────────────────────────────────────

def _seconds(timeout: Any) -> float:
    read = getattr(timeout, "read", timeout)
    return float(read) if isinstance(read, (int, float)) else 600.0


class _Reader:
    """The lines of the stream, put together; `patience` is how long the next one may take."""

    def __init__(self, timeout: Any):
        self.whole, self.limit, self.wait = modelq.Whole(), _seconds(timeout), Wait()
        self.waiting, self.done, self.error = False, False, None

    @property
    def patience(self) -> float:
        return max(SILENCE_S, 1.0) if self.waiting else self.limit

    def line(self, line: str) -> None:
        note = modelq.note_of(line)
        if note is not None:
            self.waiting = note.get("state") in IN_LINE
            self.wait._now(str(note.get("state") or ""))
            if self.wait.too_long():
                self.error, self.done = (504, {"error": {"code": "model_away", "message": gave_up()}}), True
            return
        if not line.startswith("data:"):
            return
        self.waiting = False
        self.wait.answered()
        raw = line[5:].strip()
        if raw == "[DONE]":
            self.done = True
            return
        chunk = json.loads(raw)
        if chunk.get("error"):
            code = chunk["error"].get("code") if isinstance(chunk["error"], dict) else None
            self.error, self.done = (code if isinstance(code, int) else {"model_away": 503, "cancelled": 499, "paused_by_person": 429}.get(str(code), 502), chunk), True
        else:
            self.whole.add(chunk)

    def response(self, request: httpx.Request) -> httpx.Response:
        if self.error is not None:
            return httpx.Response(self.error[0], json=self.error[1], request=request)
        if self.whole.finish is None:
            raise httpx.RemoteProtocolError("the stream ended without a finish reason", request=request)
        return httpx.Response(200, json=self.whole.body(), request=request)


def _pieces(url: str, body: Any) -> bool:
    return isinstance(body, dict) and not body.get("stream") and (body.get("n") or 1) == 1 and url.endswith("/chat/completions") and modelq.is_queue(url)


def _asked(body: Dict[str, Any]) -> Dict[str, Any]:
    return {**body, "stream": True, "stream_options": {"include_usage": True}}


def learn(url: str, model: Any, headers: Any) -> None:
    """After an answer: the queue signs the ones that go through it, and that is how it is known."""
    if model and headers is not None and url.endswith("/chat/completions"):
        modelq.learn(url, str(model), "x-hoard-ticket" in headers)


def _learn(url: str, body: Any, response: httpx.Response) -> None:
    learn(url, body.get("model") if isinstance(body, dict) else None, response.headers)


async def post(client: httpx.AsyncClient, url: str, *, headers: Optional[Dict[str, str]] = None, json: Any = None, timeout: Any = None, **kwargs: Any) -> httpx.Response:
    """`client.post`, and through the queue the same answer without counting the wait as time of the call."""
    if not _pieces(url, json):
        response = await client.post(url, headers=headers, json=json, timeout=timeout, **kwargs)
        _learn(url, json, response)
        return response
    reader = _Reader(timeout)
    async with client.stream("POST", url, headers=headers, json=_asked(json), timeout=httpx.Timeout(None, connect=15.0), **kwargs) as r:
        _learn(url, json, r)
        if r.status_code != 200 or "text/event-stream" not in r.headers.get("content-type", ""):
            return httpx.Response(r.status_code, content=await r.aread(), headers={k: v for k, v in r.headers.items() if k.lower() in ("content-type", "retry-after")}, request=r.request)
        lines = r.aiter_lines()
        try:
            while not reader.done:
                try:
                    reader.line(await asyncio.wait_for(anext(lines), reader.patience))
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise httpx.ReadTimeout("the model did not go on answering", request=r.request) from exc
        finally:
            reader.wait.answered()
        return reader.response(r.request)


def post_sync(url: str, *, headers: Optional[Dict[str, str]] = None, json: Any = None, timeout: Any = None, **kwargs: Any) -> httpx.Response:
    """The same as `httpx.post`."""
    if not _pieces(url, json):
        response = httpx.post(url, headers=headers, json=json, timeout=timeout, **kwargs)
        _learn(url, json, response)
        return response
    reader = _Reader(timeout)
    # The queue says something every few seconds while one waits, so a plain read timeout is enough here.
    with httpx.stream("POST", url, headers=headers, json=_asked(json), timeout=httpx.Timeout(max(SILENCE_S, reader.limit), connect=15.0), **kwargs) as r:
        _learn(url, json, r)
        if r.status_code != 200 or "text/event-stream" not in r.headers.get("content-type", ""):
            return httpx.Response(r.status_code, content=r.read(), headers={k: v for k, v in r.headers.items() if k.lower() in ("content-type", "retry-after")}, request=r.request)
        try:
            for line in r.iter_lines():
                reader.line(line)
                if reader.done:
                    break
        finally:
            reader.wait.answered()
        return reader.response(r.request)


def orders(url: Optional[str]) -> bool:
    """Whether the queue stands in front of that address: then nobody has to make room by dropping work, because it pauses it."""
    return bool(url) and modelq.is_queue(str(url))


def everything_in_line() -> bool:
    """Whether both what a person asks and what runs on its own go through the queue."""
    try:
        from src.endpoint_resolver import resolve_endpoint
        return all(orders(resolve_endpoint(role, owner=None)[0]) for role in ("default", "task"))
    except Exception:  # noqa: BLE001 - without a route there is nothing in line
        return False


def served(work: str, *, kept: int = 0, discarded: int = 0) -> None:
    """What the person kept and discarded of a piece of work, for the account of whoever spent the model on it."""
    try:
        modelq.served(work, kept=kept, discarded=discarded)
    except Exception:  # noqa: BLE001 - the accounts never stop a decision
        logger.debug("model line: %s not told", work, exc_info=True)
