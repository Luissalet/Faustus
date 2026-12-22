"""src/live_events.py -- the one connection of events a browser keeps with Faustus, for all the chats its windows show.

A browser opens six connections to an address and no more. With one for the App Dock and another for the whiteboard and the
sheet in every window, the third chat left none and the fourth did not even load. Now one window listens for all of them
(``studio/src/adapters/liveEvents.ts``) and what is told here is the same as before:

    log       what the App Dock and the surfaces tell each chat, numbered in one row and kept for whoever comes back: a window
              that was hidden, or the next one to listen. Cursors are only for who is looking; a ``call`` comes back only while
              somebody waits for its answer
    listener  a browser. It counts as a host of each of its chats in ``app_dock`` and in ``surfaces``, and goes on counting for
              ``GRACE_S`` after it leaves: another window is about to take its place, and a call half way must not fail for that
    position  ``<boot>.<number>``. One of another boot, or older than what is kept, means that all has to be read again

Everything is in memory. ``record`` can be called from any thread.
"""
from __future__ import annotations

import asyncio
import heapq
import json
import secrets
import threading
from collections import deque
from typing import Any, Deque, Dict, Iterable, List, NamedTuple, Optional

KEEP = 2000
KEEP_CHARS = 16_000_000
KEEP_PASSING = 300
GRACE_S = 4.0
MAX_CHATS = 60
BOOT = secrets.token_hex(4)


class Told(NamedTuple):
    id: int
    chat: str
    source: str        # "dock" or "surface"
    event: str
    call: str          # the id of a `call`, "" for the rest
    body: str          # the whole of it as JSON, written once for everybody


_lock = threading.Lock()
_last = 0
_log: Deque[Told] = deque()
_chars = 0
_passing: Deque[Told] = deque(maxlen=KEEP_PASSING)
_dropped: Dict[str, int] = {}          # chat -> the last of its events that is not kept any more


def reset_for_tests() -> None:
    global _last, _chars
    with _lock:
        _last = _chars = 0
        _log.clear()
        _passing.clear()
        _dropped.clear()


def record(source: str, chat: str, event: str, data: Optional[Dict[str, Any]] = None) -> int:
    """Write down what is about to be told to ``chat``. Never raises: telling it matters more."""
    global _last, _chars
    data = data or {}
    try:
        written = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        written = "{}"
    head = f'"chat": {json.dumps(chat)}, "from": {json.dumps(source)}, "event": {json.dumps(event)}'
    call = str(data.get("id") or "") if source == "dock" and event == "call" else ""
    with _lock:
        _last += 1
        row = Told(_last, chat, source, event, call, f'{{"id": {_last}, {head}, "data": {written}}}')
        if event == "cursor":
            _passing.append(row)
            return _last
        _log.append(row)
        _chars += len(row.body)
        while len(_log) > KEEP or (_chars > KEEP_CHARS and len(_log) > 1):
            gone = _log.popleft()
            _chars -= len(gone.body)
            _dropped[gone.chat] = gone.id
        return _last


def newest() -> int:
    with _lock:
        return _last


def position(text: str) -> Optional[int]:
    """The number of ``<boot>.<number>``, or None when it is not of this process."""
    boot, _dot, number = str(text or "").partition(".")
    if boot != BOOT or not number.isdigit() or int(number) > newest():
        return None
    return int(number)


def lost(after: int, chats: Iterable[str]) -> bool:
    """Whether something told to these chats after that is not kept any more."""
    with _lock:
        return any(_dropped.get(chat, 0) > after for chat in chats)


def since(after: int, chats: Iterable[str], *, back: bool = False) -> List[Told]:
    """What was told to these chats after that, in order. ``back``: to somebody who was not there, so without the cursors
    and without the calls that nobody waits for any more."""
    mine = set(chats)
    with _lock:
        rows = [r for r in _log if r.id > after and r.chat in mine]
        passing = [] if back else [r for r in _passing if r.id > after and r.chat in mine]
    if back:
        from src import app_dock
        rows = [r for r in rows if not r.call or app_dock.is_waiting(r.call)]
    return list(heapq.merge(rows, passing, key=lambda r: r.id))


def clean_chats(text: str) -> List[str]:
    """``a,b`` -> the chats, once each."""
    found = list(dict.fromkeys(c for c in (part.strip() for part in str(text or "").split(",")) if c and len(c) <= 200))
    return found[:MAX_CHATS]


class Listener:
    """A browser that listens for ``chats``. ``woken`` is set when there is something new in the log."""

    def __init__(self, chats: List[str], loop: Optional[asyncio.AbstractEventLoop] = None):
        from src import app_dock, surfaces

        self.loop = loop or asyncio.get_running_loop()
        self.woken = asyncio.Event()
        woken = self.woken

        class Bell(app_dock.Subscriber):
            def put(self, event: Dict[str, Any]) -> None:
                if self.closed:
                    return
                try:
                    self.loop.call_soon_threadsafe(woken.set)
                except RuntimeError:                 # loop closed
                    self.closed = True

        self._where = [(where, where.subscribe(chat, sub=Bell(chat, self.loop))) for chat in chats for where in (app_dock, surfaces)]

    def leave(self) -> None:
        """It counts for a little longer: the next window takes its place in the meantime."""
        self.loop.call_later(GRACE_S, self.leave_now)

    def leave_now(self) -> None:
        for where, sub in self._where:
            where.unsubscribe(sub)
        self._where = []
