"""Shadow reads of document search and memory recall against Mopple's Hoard.

Two more lanes beside the brain one (`src/brain/mopple_shadow.py`), each with
its own setting and the same three values:

* ``rag_backend``    - document search (`VectorRAG.search`: the chat, the
  `/api/rag/search` route, the document tools and the context engine).
* ``memory_backend`` - memory recall (`MemoryManager.get_relevant_memories`:
  the memory tool, the memory routes and the MCP server; and the retrieved
  memories of the turn context, `ChatProcessor.build_context_preface`).

``local`` runs nothing. ``shadow`` answers locally exactly as before and hands
the answered read to a background worker of its own (a bounded queue of the
same size as the brain lane's, same timeout, same hub transport, separate
counters). ``mopple`` reads memories from Mopple for real (`src/mopple_read.py`,
no comparison is made then) and behaves as ``shadow`` for documents. One JSON line per comparison goes to
``data/brain/mopple-shadow-<lane>.jsonl``. A line holds ids, URIs, counts,
overlap and times: never the query, a passage or a memory text (the query is
kept as a short hash and its length).

Id mapping follows the importer that put the data in Mopple:

* a memory of ``memory.json`` is ``hoard://faustus/memory/personal-<sha256 of the id>``
  in the world ``faustus-owner-<sha256 of the owner>``;
* an indexed document is ``hoard://faustus/document/rag-<sha256 of [database id,
  owner, source path]>`` in the same world, where the database id is the vector
  store's database the chunks live in.

Comparisons are made in URI space: the local answer is turned into the URIs
Mopple would use, and overlap@k is the share of them found in Mopple's first
``k`` hits (``k`` = the number of distinct local URIs). Mopple hits of another
family (learned memories, other apps) are only counted.

Standard library only at import time.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from hashlib import sha256
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from src.brain import mopple_shadow as core

logger = logging.getLogger(__name__)

LANES = ("rag", "memory")
SETTING_KEYS = {"rag": "rag_backend", "memory": "memory_backend"}
KINDS = {"rag": ["document"], "memory": ["memory"]}
DOCUMENT_URI_PREFIX = "hoard://faustus/document/rag-"
MEMORY_URI_PREFIX = "hoard://faustus/memory/personal-"
FAMILY_PREFIX = {"rag": DOCUMENT_URI_PREFIX, "memory": MEMORY_URI_PREFIX}
MAX_LIMIT = 50
DATABASE_TTL_S = 300.0


# -- the settings -----------------------------------------------------------

def configured_backend(lane: str) -> str:
    from src.settings import get_setting
    return core.normalize_backend(get_setting(SETTING_KEYS[lane], core.DEFAULT_BACKEND))


def effective_backend(lane: str, configured: Optional[str] = None) -> str:
    """What actually runs for ``lane``: ``mopple`` reads from Mopple on the memory lane (`src/mopple_read.py`) and
    is shadow on the document lane (`core.READ_UNAVAILABLE`)."""
    value = core.normalize_backend(configured if configured is not None else configured_backend(lane))
    if value == "mopple" and lane in core.READ_LANES:
        return "mopple"
    return "local" if value == "local" else "shadow"


# -- id mapping -------------------------------------------------------------

def _digest(value: Any) -> str:
    """The importer's digest: sha256 of one value as canonical JSON."""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


def owner_world(owner: Optional[str]) -> str:
    return f"faustus-owner-{_digest(owner)}" if owner else "faustus-owner-unassigned"


def owner_scope(owner: Optional[str]) -> Dict[str, Any]:
    return {"sphere": "personal", "project": None, "world": owner_world(owner)}


def memory_uri(memory_id: str) -> str:
    return MEMORY_URI_PREFIX + _digest(memory_id)


def document_uri(database_id: str, owner: Optional[str], source: Any) -> str:
    return DOCUMENT_URI_PREFIX + _digest([database_id, owner, source])


def _chroma_database_id() -> Optional[str]:
    """The id of the vector store database the document chunks live in (its HTTP API)."""
    import urllib.request
    host = os.getenv("CHROMADB_HOST", "localhost")
    port = int(os.getenv("CHROMADB_PORT", "8100"))
    tenant = os.getenv("CHROMADB_TENANT", "default_tenant")
    database = os.getenv("CHROMADB_DATABASE", "default_database")
    url = f"http://{host}:{port}/api/v2/tenants/{tenant}/databases/{database}"
    with urllib.request.urlopen(url, timeout=core.CALL_TIMEOUT_S) as resp:  # noqa: S310 - fixed local service URL
        body = json.loads(resp.read().decode("utf-8") or "{}")
    value = body.get("id") if isinstance(body, dict) else None
    return str(value) if value else None


#: replaced by tests; the database id used in document URIs
database_id_provider: Callable[[], Optional[str]] = _chroma_database_id
_database_cache: Dict[str, Any] = {"value": None, "at": 0.0}
_database_lock = threading.Lock()


def database_id() -> Optional[str]:
    with _database_lock:
        if _database_cache["value"] and time.monotonic() - _database_cache["at"] < DATABASE_TTL_S:
            return _database_cache["value"]
        value = database_id_provider()
        _database_cache.update(value=value, at=time.monotonic())
        return value


def _unique(values: Iterable[str]) -> List[str]:
    return list(dict.fromkeys(v for v in values if v))


def _local_uris(item: Dict[str, Any]) -> List[str]:
    if item["lane"] == "memory":
        return _unique(memory_uri(i) for i in item["local_ids"])
    database = database_id()
    if not database:
        raise LookupError("vector store database id unknown")
    out = []
    for chunk_id, owner, source in item["local_docs"]:
        out.append(document_uri(database, owner, source if source else ["source-less", chunk_id]))
    return _unique(out)


# -- the comparison ---------------------------------------------------------

def _query_tag(query: str) -> Dict[str, Any]:
    return {"query_sha": sha256(query.encode("utf-8")).hexdigest()[:12], "query_chars": len(query)}


def compare_uris(local_uris: Sequence[str], remote_uris: Sequence[str], prefix: str) -> Dict[str, Any]:
    """overlap@k in URI space, the URIs missing on each side and the foreign hits."""
    k = max(1, len(local_uris))
    top = list(remote_uris)[:k]
    top_set, local_set = set(top), set(local_uris)
    return {
        "k": k,
        "overlap": core.overlap_at_k(list(local_uris), top, k),
        "missing_in_mopple": [u for u in local_uris if u not in top_set],
        "missing_in_local": [u for u in top if u.startswith(prefix) and u not in local_set],
        "foreign": sum(1 for u in remote_uris if not u.startswith(prefix)),
    }


def _process(item: Dict[str, Any]) -> Dict[str, Any]:
    lane = item["lane"]
    record: Dict[str, Any] = {
        "ts": item["ts"], "lane": lane, "op": item["op"], "owner": item["owner"],
        **_query_tag(item["query"]), "limit": item["limit"],
        "local_count": len(item["local_ids"]), "local_ids": list(item["local_ids"]),
        "local_ms": item.get("local_ms"),
    }
    try:
        local_uris = _local_uris(item)
    except Exception as exc:  # noqa: BLE001
        record.update(error=f"id map failed: {type(exc).__name__}: {exc}"[:200], error_kind="id_map",
                      local_uris=[], mopple_uris=[], overlap=None)
        return record
    record["local_uris"] = local_uris
    args = {"query": item["query"], "kinds": KINDS[lane], "limit": item["limit"],
            "scope": owner_scope(item["owner"])}
    t0 = time.monotonic()
    try:
        res = core.mopple_call(core.MOPPLE_TOOL, args, core.CALL_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - the call contract is "never raises"; be safe anyway
        res = {"ok": False, "kind": "client_error", "error": f"{type(exc).__name__}: {exc}"[:200]}
    record["mopple_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
    data = res.get("data") if res.get("ok") else None
    hits = data.get("hits") if isinstance(data, dict) else None
    if not res.get("ok") or not isinstance(hits, list):
        record["error"] = str(res.get("error") or res.get("kind") or "unexpected Mopple answer")[:200]
        record["error_kind"] = str(res.get("kind") or "bad_answer")
        record["mopple_uris"] = []
        record["overlap"] = None
        return record
    uris = [str(h.get("uri") or "") for h in hits if isinstance(h, dict)]
    record["mopple_count"] = len(uris)
    record["mopple_uris"] = uris
    record.update(compare_uris(local_uris, uris, FAMILY_PREFIX[lane]))
    return record


def log_path(lane: str) -> str:
    from src.brain import db
    return os.path.join(db.brain_dir(), f"mopple-shadow-{lane}.jsonl")


#: each lane has its own queue, worker and counters (`core.Lane`)
_lanes: Dict[str, core.Lane] = {
    lane: core.register_lane(lane, _process, (lambda name: (lambda: log_path(name)))(lane)) for lane in LANES
}
_counters: Dict[str, Dict[str, int]] = {lane: _lanes[lane].counters for lane in LANES}


def reset() -> None:
    """Stop the lanes' workers, drop what is queued and zero their counters (tests and tooling)."""
    for lane in _lanes.values():
        lane.reset()


# -- observing --------------------------------------------------------------

def _limit(k: Any) -> int:
    try:
        value = int(k)
    except (TypeError, ValueError):
        value = 5
    return max(1, min(MAX_LIMIT, value))


def _submit(lane: str, op: str, owner: Optional[str], query: str, local_ids: List[str],
            local_ms: Optional[float], k: Any, backend: Optional[str], **extra: Any) -> bool:
    try:
        if effective_backend(lane, backend) != "shadow":
            return False
        item = {"lane": lane, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "op": str(op),
                "owner": str(owner or ""), "query": str(query or "")[:500], "limit": _limit(k),
                "local_ids": local_ids[:MAX_LIMIT],
                "local_ms": None if local_ms is None else round(float(local_ms), 1), **extra}
        return _lanes[lane].enqueue(item)
    except Exception:  # noqa: BLE001
        logger.debug("mopple shadow: %s observe failed", lane, exc_info=True)
        return False


def observe_rag(op: str, owner: Optional[str], query: str, rows: Sequence[Dict[str, Any]], *, k: Any = 5,
                local_ms: Optional[float] = None, backend: Optional[str] = None) -> bool:
    """Hand one answered document search to the shadow worker. True when it was queued.

    ``rows`` are the search results (``id`` and ``metadata`` with ``owner`` and
    ``source``). Never raises, never blocks.
    """
    try:
        docs = []
        for row in list(rows or [])[:MAX_LIMIT]:
            if not isinstance(row, dict):
                continue
            meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            owner_value = meta.get("owner")
            docs.append((str(row.get("id") or ""), None if owner_value is None else str(owner_value),
                         str(meta.get("source") or "") or None))
        return _submit("rag", op, owner, query, [d[0] for d in docs], local_ms, k, backend, local_docs=docs)
    except Exception:  # noqa: BLE001
        return False


def observe_memory(op: str, owner: Optional[str], query: str, memories: Sequence[Dict[str, Any]], *,
                   k: Any = 8, local_ms: Optional[float] = None, backend: Optional[str] = None) -> bool:
    """Hand one answered memory recall to the shadow worker. True when it was queued.

    ``memories`` are the chosen entries; ``owner`` falls back to theirs.
    Never raises, never blocks.
    """
    try:
        chosen = [m for m in list(memories or []) if isinstance(m, dict)]
        if not owner:
            owner = next((str(m.get("owner")) for m in chosen if m.get("owner")), "")
        ids = [str(m["id"]) for m in chosen if m.get("id")]
        return _submit("memory", op, owner, query, ids, local_ms, k, backend)
    except Exception:  # noqa: BLE001
        return False


# -- status -----------------------------------------------------------------

def read_log(lane: str, limit: int = core.STATUS_WINDOW) -> List[Dict[str, Any]]:
    return core.read_log(limit, log_path(lane))


def status(lane: str) -> Dict[str, Any]:
    """The same summary as the brain lane's, for ``lane``."""
    try:
        configured = configured_backend(lane)
    except Exception:  # noqa: BLE001
        configured = core.DEFAULT_BACKEND
    effective = effective_backend(lane, configured)
    out: Dict[str, Any] = {
        "setting": SETTING_KEYS[lane], "backend": configured, "effective": effective,
        "note": (core.shadow_note(lane) if configured == "mopple" and effective == "shadow" else ""),
        "comparisons": 0, "mean_overlap": None, "errors": 0, "last_error": None,
        "mopple_reachable": None, "dropped": _counters[lane]["dropped"], "queue_max": core.QUEUE_MAX,
    }
    try:
        records = read_log(lane)
    except Exception:  # noqa: BLE001
        records = []
    if records:
        out.update(core.summarize(records))
    return out


def all_status() -> Dict[str, Any]:
    """The three lanes: brain, rag and memory."""
    return {"brain": core.status(), **{lane: status(lane) for lane in LANES}}
