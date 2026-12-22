"""Bookkeeping that does not have to happen inside the event loop.

``soon(key, work)`` runs ``work`` on one background thread, in order. When it is
called again for the same key before it ran, only the last one runs: each of
these jobs writes the whole state of something, so the newest is enough.
Outside an event loop the work is done on the spot.
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import threading
from collections import OrderedDict
from typing import Callable, Optional

logger = logging.getLogger(__name__)
_wake = threading.Condition()
_waiting: "OrderedDict[str, Callable[[], None]]" = OrderedDict()
_busy = False
_thread: Optional[threading.Thread] = None


def _run() -> None:
    global _busy
    while True:
        with _wake:
            while not _waiting:
                _wake.wait()
            _, work = _waiting.popitem(last=False)
            _busy = True
        try:
            work()
        except Exception:  # noqa: BLE001 - bookkeeping never breaks what it describes
            logger.warning("background bookkeeping failed", exc_info=True)
        finally:
            with _wake:
                _busy = False
                _wake.notify_all()


def soon(key: str, work: Callable[[], None]) -> None:
    global _thread
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        work()
        return
    with _wake:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_run, name="later", daemon=True)
            _thread.start()
        _waiting[key] = work
        _wake.notify_all()


def drain(timeout: float = 5.0) -> bool:
    """Wait for what is queued. Also at exit, so a normal stop loses nothing."""
    with _wake:
        return _wake.wait_for(lambda: not _waiting and not _busy, timeout)


atexit.register(drain)
