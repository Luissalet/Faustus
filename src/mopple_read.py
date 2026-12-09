"""`<lane>_backend = mopple`: memory recall and project concepts read from Mopple's Hoard, the local read as the fallback.

Two lanes read for real (`core.READ_LANES`): ``memory`` (`MemoryManager.get_relevant_memories` and the retrieved
memories of the turn context) and ``context`` (`project_concepts.Store.understand`). The brain and document lanes keep
behaving as ``shadow`` under ``mopple`` (`core.READ_UNAVAILABLE` says why).

Mopple ranks, the local store answers. The question goes to ``mopple_recall`` through the Hub (`core.mopple_call`) in a
background thread, in the scope the importer used, with a strict deadline (`mopple_read_timeout_ms`, 800 ms by default).
Each hit's URI is turned back into the local record it was imported from, by hashing the local ids the caller already
holds: the memories the caller passed in (the owner's own, already filtered), or the concepts of the project's own
database. A hit that maps to nothing local, or that carries another scope, is dropped, so an answer can never bring in
another owner's or another project's data. The answer has exactly the local shape: the same memory dicts the local
recall would return, or ``{query, concepts: [{score, **concept}], neighbors}`` with the neighbours computed locally,
and never more than the local budget (``k``).

As soon as Mopple answers with at least one record that maps, that answer is served and the local read never runs. The
local read runs, and is served, when Mopple fails, outlives the deadline, answers nothing that maps, the Hub is down,
`MAX_IN_FLIGHT` questions are already waiting ("busy"), the circuit breaker is open, or the caller's candidates mix
owners. When the local answer is empty too, the empty answer counts as served (nothing anywhere). After
`mopple_read_breaker_failures` failures in a row (errors and timeouts, not empty answers) the breaker opens for
`mopple_read_breaker_cooldown_s` seconds; then one question is let through to probe it.

One JSON line per read goes to ``data/brain/mopple-read-<lane>.jsonl`` (2000-line cap): time, lane, operation,
outcome, fallback reason, latencies, count and a 12-character hash and the length of the query; never the query, an
owner, a project key or any text. The status is computed from that log, so it is right across processes; the breaker
state is the one of the process that answers the status. Nothing here writes to Mopple.

Standard library only at import time.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from src.brain import mopple_shadow as core

logger = logging.getLogger(__name__)

READ_LANES = core.READ_LANES
SETTING_KEYS = {"memory": "memory_backend", "context": "context_backend"}
SOURCE_APP = "faustus"
DEFAULT_TIMEOUT_MS = 800
MIN_TIMEOUT_MS, MAX_TIMEOUT_MS = 100, 5000
DEFAULT_BREAKER_FAILURES = 3
DEFAULT_BREAKER_COOLDOWN_S = 60
MAX_IN_FLIGHT = 4
MAX_RECALL_LIMIT = 100
THREAD_NAME = "mopple-read"
#: failures that count towards the breaker (an empty or unmapped answer is Mopple working)
_BREAKER_REASONS = ("timeout", "error", "hub_down", "app_down", "app_missing", "auth", "tool_error", "bad_answer",
                    "client_error")


# -- settings ----------------------------------------------------------------

def _int_setting(key: str, default: int, low: int, high: int) -> int:
    try:
        from src.settings import get_setting
        value = int(get_setting(key, default))
    except Exception:  # noqa: BLE001 - a bad value never costs the read
        value = default
    return max(low, min(high, value))


def timeout_ms() -> int:
    return _int_setting("mopple_read_timeout_ms", DEFAULT_TIMEOUT_MS, MIN_TIMEOUT_MS, MAX_TIMEOUT_MS)


def breaker_failures() -> int:
    return _int_setting("mopple_read_breaker_failures", DEFAULT_BREAKER_FAILURES, 1, 100)


def breaker_cooldown_s() -> int:
    return _int_setting("mopple_read_breaker_cooldown_s", DEFAULT_BREAKER_COOLDOWN_S, 1, 3600)


def reads_from_mopple(lane: str) -> bool:
    """Is ``lane`` set to ``mopple`` and able to read for real? One setting read; never raises."""
    try:
        if lane not in READ_LANES:
            return False
        from src.settings import get_setting
        return core.normalize_backend(get_setting(SETTING_KEYS[lane], core.DEFAULT_BACKEND)) == "mopple"
    except Exception:  # noqa: BLE001
        return False


# -- the circuit breaker -----------------------------------------------------

class Breaker:
    """Closed until ``failures()`` failures in a row; open for ``cooldown()`` seconds; then half open: one probe."""

    def __init__(self, failures: Callable[[], int] = breaker_failures, cooldown: Callable[[], int] = breaker_cooldown_s,
                 clock: Callable[[], float] = time.monotonic):
        self._failures, self._cooldown, self._clock = failures, cooldown, clock
        self._lock = threading.Lock()
        self.streak = 0
        self.opened_at: Optional[float] = None
        self.probing = False

    def state(self) -> str:
        with self._lock:
            return self._state()

    def _state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if self._clock() - self.opened_at >= self._cooldown() else "open"

    def allow(self) -> bool:
        with self._lock:
            state = self._state()
            if state == "closed":
                return True
            if state == "half_open" and not self.probing:
                self.probing = True
                return True
            return False

    def success(self) -> None:
        with self._lock:
            self.streak, self.opened_at, self.probing = 0, None, False

    def failure(self) -> None:
        with self._lock:
            self.streak += 1
            if self.probing or self.streak >= self._failures():
                self.opened_at = self._clock()
            self.probing = False

    def release(self) -> None:
        """A probe that ended without a verdict (busy, mixed owners): let the next one through."""
        with self._lock:
            self.probing = False


# -- per-lane state, log -----------------------------------------------------

_lock = threading.Lock()
_breakers: Dict[str, Breaker] = {}
_slots: Dict[str, threading.BoundedSemaphore] = {}


def _reset() -> None:
    """Forget the breakers and the in-flight slots (tests and tooling)."""
    with _lock:
        _breakers.clear()
        _slots.clear()
        for lane in READ_LANES:
            _breakers[lane] = Breaker()
            _slots[lane] = threading.BoundedSemaphore(MAX_IN_FLIGHT)


_reset()


def breaker(lane: str) -> Breaker:
    return _breakers[lane]


def log_path(lane: str) -> str:
    from src.brain import db
    return os.path.join(db.brain_dir(), f"mopple-read-{lane}.jsonl")


def _query_tag(query: str) -> Dict[str, Any]:
    from hashlib import sha256
    return {"query_sha": sha256(query.encode("utf-8")).hexdigest()[:12], "query_chars": len(query)}


def _record(lane: str, op: str, query: str, outcome: str, reason: Optional[str], *, mopple_ms: Optional[float],
            local_ms: Optional[float], total_ms: float, count: int) -> None:
    """One line per read. Never raises: a log that cannot be written never costs the read."""
    try:
        core._append({  # noqa: SLF001 - the shared, size-capped JSONL writer of the shadow lanes
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "lane": lane, "op": str(op),
            "outcome": outcome, "reason": reason, **_query_tag(query),
            "mopple_ms": mopple_ms, "local_ms": local_ms, "total_ms": round(total_ms, 1), "count": int(count),
            "breaker": _breakers[lane].state(),
        }, log_path(lane))
    except Exception:  # noqa: BLE001
        logger.debug("mopple read: %s record lost", lane, exc_info=True)


# -- asking Mopple -----------------------------------------------------------

def _ask(lane: str, args: Dict[str, Any], deadline_s: float) -> Dict[str, Any]:
    """``{"envelope", "ms"}`` or ``{"reason"}`` when the question could not even start (busy)."""
    slots = _slots[lane]
    if not slots.acquire(blocking=False):
        return {"reason": "busy"}
    box: Dict[str, Any] = {}
    done = threading.Event()

    def run() -> None:
        started = time.perf_counter()
        try:
            box["envelope"] = core.mopple_call(core.MOPPLE_TOOL, args, deadline_s)
        except BaseException as exc:  # noqa: BLE001 - handed to the request thread
            box["error"] = f"client_error: {type(exc).__name__}"
        finally:
            box["ms"] = round((time.perf_counter() - started) * 1000.0, 1)
            slots.release()
            done.set()

    try:
        threading.Thread(target=run, name=f"{THREAD_NAME}-{lane}", daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        slots.release()
        return {"reason": f"client_error: {type(exc).__name__}"}
    if not done.wait(deadline_s):
        return {"reason": "timeout", "ms": round(deadline_s * 1000.0, 1)}
    if "error" in box:
        return {"reason": box["error"], "ms": box.get("ms")}
    return {"envelope": box.get("envelope"), "ms": box.get("ms")}


def _hits_of(envelope: Any) -> Any:
    """The hit list of a `mopple_call` envelope, or a reason string when there is none."""
    if not isinstance(envelope, dict):
        return "bad_answer"
    if not envelope.get("ok"):
        return str(envelope.get("kind") or "error")[:60]
    data = envelope.get("data")
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return "bad_answer"
    return [h for h in hits if isinstance(h, dict)]


# -- serving -----------------------------------------------------------------

def _is_failure(reason: str) -> bool:
    return any(reason == r or reason.startswith(r + ":") for r in _BREAKER_REASONS)


def _empty(answer: Any) -> bool:
    if isinstance(answer, dict):
        return not answer.get("concepts")
    return not answer


def serve(lane: str, op: str, query: str, args: Dict[str, Any], hydrate: Callable[[List[Dict[str, Any]]], Any],
          local: Callable[[], Any], *, refuse: Optional[str] = None) -> Any:
    """Mopple's answer hydrated in the local shape, or ``local()`` (run only now) when Mopple cannot answer.

    ``hydrate(hits)`` returns the local-shape answer, empty when no hit maps. ``refuse`` is a reason to skip Mopple
    for this read (the caller saw a scope it cannot express). Raises only what ``local()`` itself raises.
    """
    started = time.perf_counter()
    text = str(query or "").strip()
    reason: Optional[str] = None
    mopple_ms: Optional[float] = None
    answer: Any = None
    brk = _breakers[lane]
    try:
        if not text:
            result = local()
            _record(lane, op, text, "local_only", "blank_query", mopple_ms=None, local_ms=None,
                    total_ms=(time.perf_counter() - started) * 1000.0, count=_count(result))
            return result
        if refuse:
            reason = refuse
        elif not brk.allow():
            reason = "breaker_open"
        else:
            asked = _ask(lane, {**args, "query": text[:2000]}, timeout_ms() / 1000.0)
            mopple_ms = asked.get("ms")
            reason = asked.get("reason")
            if reason is None:
                hits = _hits_of(asked.get("envelope"))
                if isinstance(hits, str):
                    reason = hits
                else:
                    try:
                        answer = hydrate(hits)
                    except Exception as exc:  # noqa: BLE001 - a mapping bug must never cost the read
                        reason = f"hydrate_error: {type(exc).__name__}"
                    else:
                        reason = None if not _empty(answer) else ("empty" if not hits else "unmapped")
            if reason is None or reason in ("empty", "unmapped") or reason.startswith("hydrate_error"):
                brk.success()  # Mopple answered
            elif _is_failure(reason):
                brk.failure()
            else:
                brk.release()
    except Exception as exc:  # noqa: BLE001 - this module never costs the read
        reason, answer = f"error: {type(exc).__name__}", None
        brk.release()
    if reason is None:
        _record(lane, op, text, "mopple", None, mopple_ms=mopple_ms, local_ms=None,
                total_ms=(time.perf_counter() - started) * 1000.0, count=_count(answer))
        return answer
    local_started = time.perf_counter()
    result = local()
    local_ms = round((time.perf_counter() - local_started) * 1000.0, 1)
    if reason == "empty" and _empty(result):  # nothing anywhere: Mopple's empty answer stands
        outcome = "mopple"
    else:
        outcome = "fallback"
    _record(lane, op, text, outcome, None if outcome == "mopple" else reason, mopple_ms=mopple_ms, local_ms=local_ms,
            total_ms=(time.perf_counter() - started) * 1000.0, count=_count(result))
    return result


def _count(answer: Any) -> int:
    if isinstance(answer, dict):
        return len(answer.get("concepts") or [])
    try:
        return len(answer or [])
    except TypeError:
        return 0


def _hit_score(hit: Dict[str, Any]) -> float:
    try:
        return round(float(hit.get("score") or 0.0), 4)
    except (TypeError, ValueError):
        return 0.0


def _same_scope(hit: Dict[str, Any], scope: Dict[str, Any]) -> bool:
    """A hit that says which scope it came from must say the asked one (the URI digest already binds it)."""
    got = hit.get("scope")
    if not isinstance(got, dict):
        return True
    return all((got.get(key) or None) == (scope.get(key) or None) for key in ("sphere", "project", "world"))


def recall_limit(k: int) -> int:
    """Hits asked of Mopple: room for the hits that map to nothing local (other families, stale records)."""
    return min(MAX_RECALL_LIMIT, max(3 * max(1, int(k)), 20))


# -- the memory lane ---------------------------------------------------------

def serve_memory(op: str, owner: Optional[str], query: str, candidates: Sequence[Any], k: Any,
                 local: Callable[[], List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """`memory_backend = mopple`: the candidates Mopple ranks first, at most ``k``, as the same dicts.

    ``candidates`` are the memories the local recall would choose from (the owner's own). ``owner`` falls back to
    theirs; candidates of more than one owner are never sent to one scope: the local recall answers.
    """
    from src import knowledge_shadow as ks
    pool = [m for m in list(candidates or []) if isinstance(m, dict) and m.get("id")]
    owners = {str(m.get("owner")) for m in pool if m.get("owner")}
    refuse = None
    if not owner:
        if len(owners) > 1:
            refuse = "mixed_owners"
        owner = next(iter(owners)) if len(owners) == 1 else None
    owner = str(owner) if owner else None
    by_uri = {ks.memory_uri(str(m["id"])): m for m in pool if not m.get("owner") or str(m.get("owner")) == owner}
    try:
        limit = max(1, int(k))
    except (TypeError, ValueError):
        limit = 8
    scope = ks.owner_scope(owner)
    args = {"kinds": ["memory"], "limit": recall_limit(limit), "scope": scope, "source_app": SOURCE_APP}

    def hydrate(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for hit in hits:
            memory = by_uri.get(str(hit.get("uri") or ""))
            if memory is None or not _same_scope(hit, scope) or id(memory) in seen:
                continue
            seen.add(id(memory))
            out.append(memory)
            if len(out) >= limit:
                break
        return out

    return serve("memory", op, query, args, hydrate, local, refuse=refuse)


# -- the project concepts lane -----------------------------------------------

def serve_concepts(store: Any, op: str, query: str, k: int, local: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """`context_backend = mopple`: the project's own concepts Mopple ranks first, at most ``k``, with Mopple's score,
    and their graph neighbours computed locally: the shape of `Store._understand_local`."""
    from src import context_shadow as cs
    project = os.path.splitext(os.path.basename(str(store.path)))[0]
    text = str(query or "").strip()
    scope = cs.project_scope(project)
    args = {"kinds": list(cs.KINDS), "limit": recall_limit(k), "scope": scope, "source_app": SOURCE_APP}

    def hydrate(hits: List[Dict[str, Any]]) -> Dict[str, Any]:
        by_uri = {cs.concept_uri(project, c["id"]): c for c in store.all_concepts()}
        top: List[Dict[str, Any]] = []
        seen = set()
        for hit in hits:
            concept = by_uri.get(str(hit.get("uri") or ""))
            if concept is None or not _same_scope(hit, scope) or concept["id"] in seen:
                continue
            seen.add(concept["id"])
            top.append({"score": _hit_score(hit), **concept})
            if len(top) >= k:
                break
        if not top:
            return {"query": text, "concepts": [], "neighbors": []}
        return {"query": text, "concepts": top, "neighbors": store.neighbors({c["id"] for c in top})}

    return serve("context", op, query, args, hydrate, local)


# -- status ------------------------------------------------------------------

def _percentile(values: Sequence[float], share: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))], 1)


def summarize(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Served by Mopple, fallbacks, local-only reads, last fallback and latencies of a run of read records."""
    served = [r for r in records if r.get("outcome") == "mopple"]
    fallbacks = [r for r in records if r.get("outcome") == "fallback"]
    mopple_ms = [float(r["mopple_ms"]) for r in served if isinstance(r.get("mopple_ms"), (int, float))]
    total_ms = [float(r["total_ms"]) for r in records if isinstance(r.get("total_ms"), (int, float))]
    reasons: Dict[str, int] = {}
    for r in fallbacks:
        key = str(r.get("reason") or "unknown").split(":")[0]
        reasons[key] = reasons.get(key, 0) + 1
    return {
        "reads": len(records),
        "served_by_mopple": len(served),
        "fallbacks": len(fallbacks),
        "local_only": sum(1 for r in records if r.get("outcome") == "local_only"),
        "last_fallback_reason": fallbacks[-1].get("reason") if fallbacks else None,
        "last_fallback_ts": fallbacks[-1].get("ts") if fallbacks else None,
        "fallback_reasons": reasons,
        "mopple_ms_p50": _percentile(mopple_ms, 0.5),
        "mopple_ms_p95": _percentile(mopple_ms, 0.95),
        "total_ms_p95": _percentile(total_ms, 0.95),
        "last_ms": records[-1].get("total_ms") if records else None,
        "last_ts": records[-1].get("ts") if records else None,
        "last_outcome": records[-1].get("outcome") if records else None,
    }


def lane_status(lane: str) -> Dict[str, Any]:
    """The real-read block of one lane: available or not (and why), and, when available, its counters."""
    if lane not in READ_LANES:
        code, reason = core.READ_UNAVAILABLE.get(lane, ("unknown", "no real read for this lane"))
        return {"read_available": False, "read_unavailable_code": code, "read_unavailable_reason": reason}
    try:
        records = core.read_log(core.STATUS_WINDOW, log_path(lane))
    except Exception:  # noqa: BLE001
        records = []
    brk = _breakers[lane]
    return {
        "read_available": True,
        "read": {**summarize(records), "timeout_ms": timeout_ms(), "breaker": brk.state(),
                 "breaker_streak": brk.streak, "breaker_failures": breaker_failures(),
                 "breaker_cooldown_s": breaker_cooldown_s(), "window": core.STATUS_WINDOW},
    }


def decorate(lanes: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """`mopple_lanes` of the brain status with each lane's real-read block merged in. Never raises."""
    out = {}
    for name, status in lanes.items():
        try:
            out[name] = {**status, **lane_status(name)}
        except Exception:  # noqa: BLE001
            out[name] = status
    return out


__all__ = ["READ_LANES", "serve", "serve_memory", "serve_concepts", "reads_from_mopple", "lane_status", "decorate",
           "summarize", "Breaker", "timeout_ms", "recall_limit", "log_path"]
