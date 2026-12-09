"""Shadow read of the second brain against Mopple's Hoard (`brain_backend`).

`brain_backend` has three values:

* ``local``  - today's behaviour. Nothing here runs: no thread, no network.
* ``shadow`` - the local brain answers exactly as before. After the answer is
  computed, the same question is handed to a background worker that asks
  Mopple and appends one JSON line per comparison to
  ``data/brain/mopple-shadow.jsonl``.
* ``mopple`` - behaves as ``shadow`` for this lane, and the status says why
  (`READ_UNAVAILABLE`). The memory and project-concept lanes read from Mopple
  for real under ``mopple`` (`READ_LANES`, `src/mopple_read.py`).

Only the read paths of `brain_search` and `brain_read_note` call
:func:`observe`. It never raises, never blocks and drops the sample when the
queue is full. The Mopple call goes through the PC Hub proxy
(`hoard_link._famsvc.call_tool`), the same transport family clients use.

A legacy note is identified by ``(owner, vault path)``. The import into Mopple
gave it the URI ``hoard://faustus/note/<sha256 of [owner, path]>`` in the
staging world ``legacy-brain-<sha256 of [owner]>``. The digest is one way, so
the reverse map is built by hashing the local notes of that owner.

Document search and memory recall are further lanes (:func:`register_lane`,
`src/knowledge_shadow.py`), each with its own bounded queue, worker and
counters; the brain lane keeps its queue, log and format.

Standard library only at import time.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from hashlib import sha256
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

logger = logging.getLogger(__name__)

BACKENDS = ("local", "shadow", "mopple")
DEFAULT_BACKEND = "local"
MOPPLE_APP = "mopple"
MOPPLE_TOOL = "mopple_recall"
URI_PREFIX = "hoard://faustus/note/"

QUEUE_MAX = 64
CALL_TIMEOUT_S = 5.0
READ_TOP_K = 10
LOG_NAME = "mopple-shadow.jsonl"
LOG_MAX_BYTES = 1_000_000
LOG_KEEP_LINES = 2000
STATUS_WINDOW = 500
INDEX_TTL_S = 300.0
INDEX_MISS_REFRESH_S = 30.0
UNREACHABLE_KINDS = ("hub_down", "app_down", "app_missing", "timeout", "auth")

#: lanes whose `mopple` value reads from Mopple for real (`src/mopple_read.py`); the others keep it as `shadow`
READ_LANES = ("memory", "context")
#: why a lane has no real read yet: (code, reason), shown in the status
READ_UNAVAILABLE = {
    "brain": ("brain_live_vault",
              "the vault search is a millisecond lexical index of the owner's live notes and returns a search "
              "snippet; the central memory holds a one-off import of the vault in a staging world that no refresh "
              "keeps current, and cannot give that snippet"),
    "rag": ("rag_scores",
            "document results carry the vector store's distance and similarity, which the chat and the context "
            "engine filter with fixed thresholds the central memory's score does not share; its passages would "
            "have to be mapped back to chunk ids through the vector store's metadata, and a search without an "
            "owner spans every owner's documents, which no single scope can express"),
}


def shadow_note(lane: str) -> str:
    """The status note of a lane set to `mopple` that still behaves as `shadow`."""
    code, _ = READ_UNAVAILABLE.get(lane, ("", ""))
    return f"the real read is not implemented for this lane ({code}): `mopple` behaves as `shadow`"


# -- the setting ------------------------------------------------------------

def normalize_backend(value: Any) -> str:
    """The backend a stored value means; anything unknown reads as ``local``."""
    text = str(value or "").strip().lower()
    return text if text in BACKENDS else DEFAULT_BACKEND


def validate_backend(value: Any) -> str:
    """Strict form for writers: ValueError unless the value is one of :data:`BACKENDS`."""
    text = str(value if value is not None else "").strip().lower()
    if text not in BACKENDS:
        raise ValueError(f"brain_backend must be one of {', '.join(BACKENDS)}; got {value!r}")
    return text


def configured_backend() -> str:
    from src.settings import get_setting
    return normalize_backend(get_setting("brain_backend", DEFAULT_BACKEND))


def effective_backend(configured: Optional[str] = None) -> str:
    """What actually runs: ``mopple`` is shadow until the cutover exists."""
    value = normalize_backend(configured if configured is not None else configured_backend())
    return "local" if value == "local" else "shadow"


# -- id mapping -------------------------------------------------------------

def _digest(*parts: Any) -> str:
    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


def note_uri(owner: str, path: str) -> str:
    """The Mopple URI the brain import gave the legacy note ``(owner, path)``."""
    return f"{URI_PREFIX}{_digest(str(owner or ''), str(path or ''))}"


def legacy_world(owner: str) -> str:
    return f"legacy-brain-{_digest(str(owner or ''))}"


def _local_paths(owner: str) -> List[str]:
    from src.brain import notes
    return [str(n["path"]) for n in (notes.tree(owner).get("notes") or [])]


class ReverseIndex:
    """URI -> vault path for one owner, rebuilt from the local notes (the digest is one way)."""

    def __init__(self, paths_provider: Callable[[str], Iterable[str]] = _local_paths):
        self._provider = paths_provider
        self._lock = threading.Lock()
        self._maps: Dict[str, Dict[str, str]] = {}
        self._built: Dict[str, float] = {}

    def _build(self, owner: str) -> Dict[str, str]:
        mapping = {note_uri(owner, p): p for p in self._provider(owner)}
        self._maps[owner] = mapping
        self._built[owner] = time.monotonic()
        return mapping

    def resolve(self, owner: str, uris: Sequence[str], *, refresh_misses: bool = False) -> List[Optional[str]]:
        with self._lock:
            mapping = self._maps.get(owner)
            age = time.monotonic() - self._built.get(owner, 0.0)
            if mapping is None or age > INDEX_TTL_S:
                mapping = self._build(owner)
            elif any(u not in mapping for u in uris) and (refresh_misses or age > INDEX_MISS_REFRESH_S):
                mapping = self._build(owner)  # a note created since the last build
            return [mapping.get(u) for u in uris]

    def clear(self) -> None:
        with self._lock:
            self._maps.clear()
            self._built.clear()


# -- the comparison ---------------------------------------------------------

def overlap_at_k(local: Sequence[str], remote: Sequence[Optional[str]], k: Optional[int] = None) -> Optional[float]:
    """Share of the local ids found in the first ``k`` remote ids (``k`` defaults to the local count)."""
    wanted = list(dict.fromkeys(local))
    if not wanted:
        return None
    k = len(local) if k is None else k
    top = {r for r in list(remote)[:k] if r}
    return round(len([i for i in wanted if i in top]) / len(wanted), 4)


def note_path(owner: str, uri: str) -> Optional[str]:
    """Resolve the imported note address against this owner's current vault."""
    if not uri.startswith(URI_PREFIX):
        return None
    return _index.resolve(owner, [uri], refresh_misses=True)[0]


def compare(local: Sequence[str], remote_uris: Sequence[str], remote_ids: Sequence[Optional[str]],
            k: Optional[int] = None) -> Dict[str, Any]:
    k = len(local) if k is None else k
    top = [r for r in list(remote_ids)[:k] if r]
    return {
        "overlap": overlap_at_k(local, remote_ids, k),
        "k": k,
        "missing_in_mopple": [i for i in local if i not in set(top)],
        "missing_in_local": [i for i in top if i not in set(local)],
        "unmapped_mopple": [u for u, i in zip(remote_uris, remote_ids) if i is None][:20],
    }


# -- the log ----------------------------------------------------------------

def log_path() -> str:
    from src.brain import db
    return os.path.join(db.brain_dir(), LOG_NAME)


_log_lock = threading.Lock()


def _append(record: Dict[str, Any], path: Optional[str] = None) -> None:
    path = path or log_path()
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _log_lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
        try:
            if os.path.getsize(path) > LOG_MAX_BYTES:
                with open(path, "r", encoding="utf-8") as fh:
                    tail = fh.readlines()[-LOG_KEEP_LINES:]
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                    fh.writelines(tail)
                os.replace(tmp, path)
        except OSError:
            logger.debug("mopple shadow: log not trimmed", exc_info=True)


def read_log(limit: int = STATUS_WINDOW, path: Optional[str] = None) -> List[Dict[str, Any]]:
    path = path or log_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-max(1, int(limit)):]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# -- the Mopple call --------------------------------------------------------

def _hub_call(tool: str, args: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
    """Ask the memory app through the hub, at the address Faustus uses for the hub from wherever it runs (the link
    towards the PC when Faustus is on another machine). Same answer shape as the family clients."""
    from src import hoard_hub, hub_link
    try:
        where = hub_link.location()
    except Exception:  # noqa: BLE001 - no link configured: the hub's own default address
        where = None
    status, body, _ = hoard_hub._call("POST", f"/api/apps/{MOPPLE_APP}/call",  # noqa: SLF001
                                      {"tool": tool, "arguments": args, "timeout_s": timeout_s},
                                      timeout=timeout_s + 2.0, where=where)
    if status is None:
        return {"ok": False, "kind": "hub_down", "error": "hub unreachable", "data": None}
    if not isinstance(body, dict) or not body.get("ok"):
        error = str((body or {}).get("error") or f"HTTP {status}")[:200] if isinstance(body, dict) else f"HTTP {status}"
        return {"ok": False, "kind": "app_down" if status in (502, 503, 504) else "tool_error", "error": error, "data": None}
    data = body.get("result")
    for _ in range(2):
        if isinstance(data, dict) and "hits" not in data and isinstance(data.get("result"), dict):
            data = data["result"]
    return {"ok": True, "kind": None, "error": None, "data": data}


#: replaced by tests; same contract as `_famsvc.call_tool`: {"ok", "data", "error", "kind"}
mopple_call: Callable[[str, Dict[str, Any], float], Dict[str, Any]] = _hub_call
#: replaced by tests; the vault paths of one owner
paths_provider: Callable[[str], Iterable[str]] = _local_paths
_index = ReverseIndex(lambda owner: paths_provider(owner))


def _ask_mopple(owner: str, query: str, limit: int) -> Dict[str, Any]:
    args = {"query": query, "kinds": ["note"], "limit": max(1, min(50, int(limit))),
            "scope": {"sphere": "personal", "world": legacy_world(owner)}}
    return mopple_call(MOPPLE_TOOL, args, CALL_TIMEOUT_S)


def _process(item: Dict[str, Any]) -> Dict[str, Any]:
    local = list(item["local_ids"])
    record: Dict[str, Any] = {
        "ts": item["ts"], "op": item["op"], "owner": item["owner"], "query": item["query"],
        "local_ids": local, "local_ms": item.get("local_ms"),
    }
    k = READ_TOP_K if item["op"] == "read_note" else max(1, len(local))
    t0 = time.monotonic()
    try:
        res = _ask_mopple(item["owner"], item["query"], k)
    except Exception as exc:  # noqa: BLE001 - the call contract is "never raises"; be safe anyway
        res = {"ok": False, "kind": "client_error", "error": f"{type(exc).__name__}: {exc}"[:200]}
    record["mopple_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
    data = res.get("data") if res.get("ok") else None
    hits = data.get("hits") if isinstance(data, dict) else None
    if not res.get("ok") or not isinstance(hits, list):
        record["error"] = str(res.get("error") or res.get("kind") or "unexpected Mopple answer")[:200]
        record["error_kind"] = str(res.get("kind") or "bad_answer")
        record["mopple_uris"] = []
        record["mopple_ids"] = []
        record["overlap"] = None
        return record
    uris = [str(h.get("uri") or "") for h in hits if isinstance(h, dict)]
    try:
        ids = _index.resolve(item["owner"], uris)
    except Exception as exc:  # noqa: BLE001
        ids = [None] * len(uris)
        record["error"] = f"reverse map failed: {type(exc).__name__}"[:200]
        record["error_kind"] = "reverse_map"
    record["mopple_uris"] = uris
    record["mopple_ids"] = ids
    record.update(compare(local, uris, ids, k))
    return record


# -- the worker -------------------------------------------------------------

_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=QUEUE_MAX)
_worker: Optional[threading.Thread] = None
_worker_lock = threading.Lock()
_counters = {"queued": 0, "dropped": 0}
_STOP = object()


class Lane:
    """Another read compared against Mopple, with its own bounded queue, worker
    thread and counters, so its traffic never fills the brain's queue or
    counts in the brain's drops. Same queue size, log helpers and transport."""

    def __init__(self, name: str, process: Callable[[Dict[str, Any]], Dict[str, Any]],
                 path: Callable[[], str]):
        self.name, self.process, self.path = str(name), process, path
        self.queue: "queue.Queue[Any]" = queue.Queue(maxsize=QUEUE_MAX)
        self.worker: Optional[threading.Thread] = None
        self.lock = threading.Lock()
        self.counters = {"queued": 0, "dropped": 0}

    def _run(self, q: "queue.Queue[Any]") -> None:
        while True:
            item = q.get()
            try:
                if item is _STOP:
                    return
                _append(self.process(item), self.path())
            except Exception:  # noqa: BLE001 - a bad sample never kills the worker
                logger.debug("mopple shadow: %s sample lost", self.name, exc_info=True)
            finally:
                q.task_done()

    def enqueue(self, item: Dict[str, Any]) -> bool:
        """Queue one prepared item without blocking; False (and counted) when the queue is full."""
        with self.lock:
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._run, args=(self.queue,),
                                               name=f"mopple-shadow-{self.name}", daemon=True)
                self.worker.start()
        try:
            self.queue.put_nowait(item)
        except queue.Full:
            self.counters["dropped"] += 1
            return False
        self.counters["queued"] += 1
        return True

    def idle(self) -> bool:
        return self.queue.unfinished_tasks == 0

    def reset(self, timeout: float = 2.0) -> None:
        """Stop the worker, drop what is queued and zero the counters (tests and tooling)."""
        with self.lock:
            old_queue, worker = self.queue, self.worker
            self.queue = queue.Queue(maxsize=QUEUE_MAX)
            self.worker = None
            self.counters.update(queued=0, dropped=0)
        while True:
            try:
                old_queue.get_nowait()
                old_queue.task_done()
            except queue.Empty:
                break
        if worker is not None and worker.is_alive():
            old_queue.put(_STOP)
            worker.join(timeout)


#: further lanes (document search, memory recall): name -> Lane
_lanes: Dict[str, Lane] = {}


def register_lane(name: str, process: Callable[[Dict[str, Any]], Dict[str, Any]],
                  path: Callable[[], str]) -> Lane:
    """A lane of its own for another read (a re-registration replaces the old one)."""
    old = _lanes.get(str(name))
    if old is not None:
        old.reset()
    lane = Lane(name, process, path)
    _lanes[lane.name] = lane
    return lane


def _run() -> None:
    while True:
        item = _queue.get()
        try:
            _append(_process(item))
        except Exception:  # noqa: BLE001 - a bad sample never kills the worker
            logger.debug("mopple shadow: sample lost", exc_info=True)
        finally:
            _queue.task_done()


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="mopple-shadow", daemon=True)
            _worker.start()


def observe(op: str, owner: str, query: str, local_ids: Sequence[str], *,
            local_ms: Optional[float] = None, backend: Optional[str] = None) -> bool:
    """Hand one answered read to the shadow worker. True when it was queued.

    Never raises, never blocks. Does nothing at all unless the effective
    backend is ``shadow``.
    """
    try:
        if effective_backend(backend) != "shadow":
            return False
        item = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "op": str(op),
                "owner": str(owner or ""), "query": str(query or "")[:500],
                "local_ids": [str(i) for i in list(local_ids)[:50]],
                "local_ms": None if local_ms is None else round(float(local_ms), 1)}
        _ensure_worker()
        try:
            _queue.put_nowait(item)
        except queue.Full:
            _counters["dropped"] += 1
            return False
        _counters["queued"] += 1
        return True
    except Exception:  # noqa: BLE001
        logger.debug("mopple shadow: observe failed", exc_info=True)
        return False


def wait_idle(timeout: float = 5.0) -> bool:
    """Block until the queue is drained (tests and tooling only)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _queue.unfinished_tasks == 0 and all(lane.idle() for lane in list(_lanes.values())):
            return True
        time.sleep(0.01)
    return False


# -- status -----------------------------------------------------------------

def summarize(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Comparisons, mean overlap, errors, last error and reachability of a non-empty run of log records."""
    overlaps = [r["overlap"] for r in records if isinstance(r.get("overlap"), (int, float))]
    errors = [r for r in records if r.get("error")]
    return {
        "comparisons": len(records),
        "mean_overlap": round(sum(overlaps) / len(overlaps), 4) if overlaps else None,
        "errors": len(errors),
        "last_error": {"ts": errors[-1].get("ts"), "error": errors[-1].get("error")} if errors else None,
        "mopple_reachable": records[-1].get("error_kind") not in UNREACHABLE_KINDS,
        "last_ts": records[-1].get("ts"),
    }


def status(path: Optional[str] = None) -> Dict[str, Any]:
    """Backend value, comparisons made, mean overlap, last error, Mopple reachable or not.

    Computed from the log (the last :data:`STATUS_WINDOW` lines), so it is
    right across processes: the MCP server writes, the HTTP route reads.
    """
    try:
        configured = configured_backend()
    except Exception:  # noqa: BLE001
        configured = DEFAULT_BACKEND
    out: Dict[str, Any] = {
        "backend": configured, "effective": effective_backend(configured),
        "note": (shadow_note("brain") if configured == "mopple" else ""),
        "comparisons": 0, "mean_overlap": None, "errors": 0, "last_error": None,
        "mopple_reachable": None, "dropped": _counters["dropped"], "queue_max": QUEUE_MAX,
    }
    try:
        records = read_log(STATUS_WINDOW, path)
    except Exception:  # noqa: BLE001
        records = []
    if not records:
        return out
    out.update(summarize(records))
    return out
