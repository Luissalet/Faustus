"""Shadow read of the project concepts against Mopple's Hoard (`context_backend`).

A fourth lane beside the brain one (`src/brain/mopple_shadow.py`) and the
document and memory ones (`src/knowledge_shadow.py`), with the same three
values:

* ``local``  - today's behaviour. The hook reads one setting and returns: no
  import of this module, no thread, no network.
* ``shadow`` - the project concepts answer exactly as before
  (`project_concepts.Store.understand`: the turn injection, the
  ``concepts_understand`` tool and the concepts route). Afterwards the ids of
  the chosen concepts go to this lane's own background worker (bounded queue,
  same size, timeout and hub transport as the other lanes, separate counters),
  which asks ``mopple_recall`` for ``kinds`` ``["concept"]`` in the project's
  scope and appends one JSON line per comparison to
  ``data/brain/mopple-shadow-context.jsonl``.
* ``mopple`` - the concepts are read from Mopple for real, the local read as
  the fallback (`src/mopple_read.py`); no comparison is made then.

A line holds ids, URIs, counts, overlap and times: never the query or a
concept's text (the query is kept as a short hash and its length).

Id mapping follows the importer that put the concept graph in Mopple: the
concept ``id`` of the project database ``<project_key>.db`` is
``hoard://faustus/concept/<sha256 of [project_key, id]>`` in the scope
``{sphere: work, project: <project_key>, world: null}``. Comparisons are made
in URI space, as in the other lanes; Mopple hits of another family are only
counted. The graph neighbours the local answer adds are only counted too.

Standard library only at import time.
"""

from __future__ import annotations

import json
import logging
import os
import time
from hashlib import sha256
from typing import Any, Dict, List, Optional, Sequence

from src import knowledge_shadow as ks
from src.brain import mopple_shadow as core

logger = logging.getLogger(__name__)

LANE = "context"
SETTING_KEY = "context_backend"
KINDS = ["concept"]
CONCEPT_URI_PREFIX = "hoard://faustus/concept/"


# -- the setting ------------------------------------------------------------

def configured_backend() -> str:
    from src.settings import get_setting
    return core.normalize_backend(get_setting(SETTING_KEY, core.DEFAULT_BACKEND))


def effective_backend(configured: Optional[str] = None) -> str:
    """What actually runs: ``mopple`` reads the concepts from Mopple (`src/mopple_read.py`)."""
    value = core.normalize_backend(configured if configured is not None else configured_backend())
    if value == "mopple" and LANE in core.READ_LANES:
        return "mopple"
    return "local" if value == "local" else "shadow"


# -- id mapping -------------------------------------------------------------

def concept_uri(project: str, concept_id: str) -> str:
    """The importer's URI: sha256 of ``[project_key, concept id]`` as canonical JSON."""
    encoded = json.dumps([str(project), str(concept_id)], ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return CONCEPT_URI_PREFIX + sha256(encoded.encode("utf-8")).hexdigest()


def project_scope(project: str) -> Dict[str, Any]:
    return {"sphere": "work", "project": str(project), "world": None}

# -- the comparison ---------------------------------------------------------

def _process(item: Dict[str, Any]) -> Dict[str, Any]:
    project = item["project"]
    record: Dict[str, Any] = {
        "ts": item["ts"], "lane": LANE, "op": item["op"], "project": project,
        **ks._query_tag(item["query"]), "limit": item["limit"],
        "local_count": len(item["local_ids"]), "local_ids": list(item["local_ids"]),
        "neighbor_count": item.get("neighbor_count", 0), "local_ms": item.get("local_ms"),
    }
    local_uris = list(dict.fromkeys(concept_uri(project, i) for i in item["local_ids"]))
    record["local_uris"] = local_uris
    args = {"query": item["query"], "kinds": list(KINDS), "limit": item["limit"],
            "scope": project_scope(project)}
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
    record.update(ks.compare_uris(local_uris, uris, CONCEPT_URI_PREFIX))
    return record


def log_path() -> str:
    from src.brain import db
    return os.path.join(db.brain_dir(), f"mopple-shadow-{LANE}.jsonl")


#: this lane's own queue, worker and counters (`core.Lane`)
_lane: core.Lane = core.register_lane(LANE, _process, log_path)
_counters: Dict[str, int] = _lane.counters


def reset() -> None:
    """Stop the lane's worker, drop what is queued and zero its counters (tests and tooling)."""
    _lane.reset()


# -- observing --------------------------------------------------------------

def observe(op: str, project: str, query: str, concepts: Sequence[Dict[str, Any]], *, k: Any = 6,
            neighbors: Sequence[Any] = (), local_ms: Optional[float] = None,
            backend: Optional[str] = None) -> bool:
    """Hand one answered project-concepts read to the shadow worker. True when it was queued.

    ``concepts`` are the chosen concepts (each with its ``id``); ``project`` is
    the project key the concepts database is named after. Never raises, never
    blocks.
    """
    try:
        if effective_backend(backend) != "shadow":
            return False
        if not project or not str(query or "").strip():
            return False
        ids = [str(c["id"]) for c in list(concepts or []) if isinstance(c, dict) and c.get("id")]
        item = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "op": str(op),
                "project": str(project), "query": str(query)[:500], "limit": ks._limit(k),
                "local_ids": ids[:ks.MAX_LIMIT], "neighbor_count": len(list(neighbors or [])),
                "local_ms": None if local_ms is None else round(float(local_ms), 1)}
        return _lane.enqueue(item)
    except Exception:  # noqa: BLE001
        logger.debug("mopple shadow: context observe failed", exc_info=True)
        return False


# -- status -----------------------------------------------------------------

def read_log(limit: int = core.STATUS_WINDOW) -> List[Dict[str, Any]]:
    return core.read_log(limit, log_path())


def status() -> Dict[str, Any]:
    """The same summary as the other lanes'."""
    try:
        configured = configured_backend()
    except Exception:  # noqa: BLE001
        configured = core.DEFAULT_BACKEND
    effective = effective_backend(configured)
    out: Dict[str, Any] = {
        "setting": SETTING_KEY, "backend": configured, "effective": effective,
        "note": (core.shadow_note(LANE) if configured == "mopple" and effective == "shadow" else ""),
        "comparisons": 0, "mean_overlap": None, "errors": 0, "last_error": None,
        "mopple_reachable": None, "dropped": _counters["dropped"], "queue_max": core.QUEUE_MAX,
    }
    try:
        records = read_log()
    except Exception:  # noqa: BLE001
        records = []
    if records:
        out.update(core.summarize(records))
    return out