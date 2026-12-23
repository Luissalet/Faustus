"""Local, content-free trace spans for Hoard calls and application stages."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from ipaddress import ip_address
import math
import os
from queue import Empty, Full, Queue
import re
from threading import Lock, Thread
from time import monotonic, time
from urllib.parse import urlsplit
from uuid import uuid4

from ._hubclient import fetch, hub_url

VERSION = "hoard.trace/v1"
EVENT_TYPE = "trace.span"
HEADER = "X-Hoard-Trace"
BATCH_PATH = "/api/events/trace"
BATCH_LIMIT = 32
ROOT_PARENT = "0" * 32
OUTCOMES = frozenset({"ok", "error", "fallback", "cancelled", "timeout"})
LABELS = {
    "call": ("Llamada a herramienta", "Tool call"),
    "transcribe": ("Transcribir", "Transcribe"),
    "understand": ("Entender", "Understand"),
    "speak": ("Hablar", "Speak"),
    "execute": ("Ejecutar", "Execute"),
    "stage": ("Etapa", "Stage"),
}
_ID = re.compile(r"[a-f0-9]{32}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
_FIELDS = frozenset({
    "version", "trace_id", "span_id", "parent_id", "caller", "callee", "operation",
    "label_es", "label_en", "started_at", "duration_ms", "outcome", "detail",
})
_current: ContextVar[tuple[str, str | None] | None] = ContextVar("hoard_trace", default=None)


def _is_id(value):
    return isinstance(value, str) and value != ROOT_PARENT and _ID.fullmatch(value) is not None


def is_name(value):
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _id_or_unknown(value):
    return value if is_name(value) else "unknown"


def parse_header(value):
    """Return the two identifiers, or None for an invalid header."""
    if not isinstance(value, str) or len(value) != 65:
        return None
    trace_id, separator, parent = value.partition("/")
    if separator and _is_id(trace_id) and (_is_id(parent) or parent == ROOT_PARENT):
        return trace_id, None if parent == ROOT_PARENT else parent
    return None


def current_header(*, new=False):
    """Format the current span as a parent, optionally creating a root trace ID."""
    context = _current.get()
    if context is None:
        return f"{uuid4().hex}/{ROOT_PARENT}" if new else None
    trace_id, parent = context
    return f"{trace_id}/{parent or ROOT_PARENT}"


@contextmanager
def incoming(value):
    """Bind a received X-Hoard-Trace for the lifetime of this request."""
    token = _current.set(parse_header(value))
    try:
        yield
    finally:
        _current.reset(token)


def loopback(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None):
            return False
        if parts.hostname == "localhost":
            return True
        return ip_address(parts.hostname).is_loopback
    except ValueError:
        return False


def enabled():
    """Whether the application contributes and propagates trace context."""
    return os.environ.get("HOARD_TRACE", "1").strip().lower() not in ("0", "false", "no", "off")


def _details(raw):
    if not isinstance(raw, dict):
        return {}
    out = {key: raw[key] for key in ("model", "engine") if is_name(raw.get(key))}
    gpu = raw.get("gpu")
    if type(gpu) in (int, float) and 0 <= gpu <= 255 and gpu == int(gpu):
        out["gpu"] = int(gpu)
    if type(raw.get("fallback")) is bool:
        out["fallback"] = raw["fallback"]
    return out


def _nonnegative_number(value):
    return (type(value) in (int, float) and 0 <= value <= 1e15
            and math.isfinite(value))


def validate(record):
    """Reject arbitrary fields, prose and unrestricted metadata at bus ingress."""
    if (not isinstance(record, dict) or record.keys() != _FIELDS
            or record["version"] != VERSION
            or not _is_id(record["trace_id"]) or not _is_id(record["span_id"])
            or (record["parent_id"] is not None and not _is_id(record["parent_id"]))
            or not all(is_name(record[key]) for key in ("caller", "callee", "operation"))
            or (record["label_es"], record["label_en"]) not in LABELS.values()
            or not _nonnegative_number(record["started_at"])
            or not _nonnegative_number(record["duration_ms"])
            or not isinstance(record["outcome"], str) or record["outcome"] not in OUTCOMES
            or not isinstance(record["detail"], dict) or record["detail"] != _details(record["detail"])):
        raise ValueError("invalid hoard.trace/v1 span")


@dataclass
class Span:
    trace_id: str
    span_id: str
    parent_id: str | None
    caller: str
    callee: str
    operation: str
    labels: tuple[str, str]
    started_at: float
    duration_ms: float = 0.0
    outcome: str = "ok"
    detail: dict = field(default_factory=dict)

    def record(self):
        return {
            "version": VERSION, "trace_id": self.trace_id, "span_id": self.span_id, "parent_id": self.parent_id,
            "caller": _id_or_unknown(self.caller), "callee": _id_or_unknown(self.callee),
            "operation": _id_or_unknown(self.operation), "label_es": self.labels[0], "label_en": self.labels[1],
            "started_at": self.started_at, "duration_ms": self.duration_ms,
            "outcome": self.outcome if isinstance(self.outcome, str) and self.outcome in OUTCOMES else "error",
            "detail": _details(self.detail),
        }


@contextmanager
def measure(caller, callee, operation, *, kind=None, detail=None):
    """Measure and propagate a span without sending it anywhere."""
    trace_id, parent = _current.get() or (uuid4().hex, None)
    current = Span(trace_id, uuid4().hex, parent, caller, callee, operation,
                   LABELS.get(_id_or_unknown(kind or operation), LABELS["stage"]), time(), detail=_details(detail))
    token = _current.set((current.trace_id, current.span_id))
    started = monotonic()
    try:
        yield current
    except BaseException as exc:
        if isinstance(exc, asyncio.CancelledError):
            current.outcome = "cancelled"
        elif isinstance(exc, TimeoutError):
            current.outcome = "timeout"
        else:
            current.outcome = "error"
        raise
    finally:
        current.duration_ms = round((monotonic() - started) * 1000, 3)
        _current.reset(token)


class _Exporter:
    """One lazy worker with a bounded, lossy queue and no retries."""

    def __init__(self):
        self._queue = Queue(maxsize=256)
        self._lock = Lock()
        self._worker = None

    def enqueue(self, target, record):
        with self._lock:
            if self._worker is None:
                worker = Thread(target=self._run, name="hoard-trace", daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    return
                self._worker = worker
        try:
            self._queue.put_nowait((target, record))
        except Full:
            pass

    def _run(self):
        while True:
            target, record = self._queue.get()
            batches = defaultdict(list, {target: [record]})
            deadline = monotonic() + 0.05
            for _ in range(BATCH_LIMIT - 1):
                try:
                    target, record = self._queue.get(timeout=max(0, deadline - monotonic()))
                except Empty:
                    break
                batches[target].append(record)
            for target, batch in batches.items():
                try:
                    self._send(target, batch)
                except Exception:  # noqa: BLE001 - a failed batch never stops the worker
                    pass

    @staticmethod
    def _send(target, batch):
        _, base, token_file = target
        base = hub_url(base)
        if not loopback(base):
            return
        with open(token_file, encoding="utf-8-sig") as stream:
            token = stream.read().strip()
        if token:
            fetch(base + BATCH_PATH, {"spans": batch}, method="POST", timeout=0.5,
                  headers={"Authorization": "Bearer " + token})


_exporter = _Exporter()


@contextmanager
def span(operation, *, callee=None, kind=None, detail=None):
    """Measure an app stage and queue it for the local Hub on scope exit."""
    from . import family

    configured = family.status()
    caller = configured["app"]
    token_file = configured["token_file"]
    target = (caller, configured["hub_url"], token_file)
    current = None
    try:
        with measure(caller, callee or caller, operation, kind=kind, detail=detail) as current:
            yield current
    finally:
        if current is not None and is_name(caller) and token_file and enabled() and configured["enabled"]:
            try:
                _exporter.enqueue(target, current.record())
            except Exception:  # noqa: BLE001 - telemetry must not mask app work
                pass
