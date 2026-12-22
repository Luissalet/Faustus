"""Log records written by a thread of their own.

The console and ``app.log`` are written while a turn is running, dozens of
lines each, and every write used to happen inside the event loop: with the
disk busy one line held the whole server for tenths of a second. The handlers
keep their formatters, filters and rotation; only the thread changes.
"""
from __future__ import annotations

import atexit
import copy
import logging
import queue
import threading
import time
from typing import Iterable, List

_NAMES = ("", "uvicorn", "uvicorn.error", "uvicorn.access")


def _settled(args: object) -> bool:
    """Arguments that cannot change later stay apart: the server's access lines are formatted from them."""
    return isinstance(args, tuple) and all(isinstance(a, (str, int, float, type(None))) for a in args)


class BackgroundHandler(logging.Handler):
    """Hands records over to ``targets`` on one daemon thread, in order."""

    def __init__(self, targets: Iterable[logging.Handler]):
        super().__init__(logging.NOTSET)
        self.targets: List[logging.Handler] = list(targets)
        self._queue: "queue.SimpleQueue[logging.LogRecord]" = queue.SimpleQueue()
        self._pending = 0
        self._count = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="log-writer", daemon=True)
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            ready = copy.copy(record)
            if not _settled(record.args):
                # The text is fixed now: an argument may change before it is written.
                ready.msg, ready.args = record.getMessage(), None
            with self._count:
                self._pending += 1
            self._queue.put(ready)
        except Exception:  # noqa: BLE001 - a line that cannot be built is reported as logging does
            self.handleError(record)

    def _run(self) -> None:
        while True:
            record = self._queue.get()
            for target in self.targets:
                try:
                    if record.levelno >= target.level:
                        target.handle(record)
                except Exception:  # noqa: BLE001 - one target never stops the others
                    target.handleError(record)
            with self._count:
                self._pending -= 1

    def flush(self) -> None:
        """Wait (two seconds at most) for what is queued to be written."""
        if threading.current_thread() is self._thread:
            return
        limit = time.monotonic() + 2.0
        while self._pending > 0 and self._thread.is_alive() and time.monotonic() < limit:
            time.sleep(0.005)
        for target in self.targets:
            try:
                target.flush()
            except Exception:  # noqa: BLE001
                pass


def install(names: Iterable[str] = _NAMES) -> int:
    """Move the handlers of these loggers to the background. Safe to repeat."""
    moved = 0
    for name in names:
        logger = logging.getLogger(name) if name else logging.getLogger()
        direct = [h for h in logger.handlers if not isinstance(h, BackgroundHandler)]
        if not direct:
            continue
        handler = BackgroundHandler(direct)
        logger.handlers = [h for h in logger.handlers if isinstance(h, BackgroundHandler)] + [handler]
        atexit.register(handler.flush)
        moved += len(direct)
    return moved
