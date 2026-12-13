"""Learned memory — layer 1: the durable, explainable store (FAUSTUS).

The existing memory (``src/memory.py`` + ``memory.json``) is a flat list of
facts a human or an extractor wrote down. It never changes its mind. This
module is the other half: memory that LEARNS from outcomes and FORGETS on its
own, without touching a single row of the old store.

What makes an item different from a memory
------------------------------------------
* **A level with a half-life.** ``working`` (1 day), ``episodic`` (30),
  ``semantic`` (180) fade on their own; ``procedural`` — the rules the agent
  is supposed to follow — never fade with time. A rule only dies by being
  contradicted, which is the honest model: "always run the tests" does not
  become less true in June.
* **A trust class, not a confidence number the model invented.** Who said it
  decides the ceiling: a human explicitly (0.85), a validated agent claim
  (0.65), a bare agent assertion (0.50), a legacy import (0.30).
* **Evidence and feedback are kept, not summarised.** Every helpful/harmful
  event carries its own timestamp, weight, reason and ref, so the score is a
  pure function of the record and can always be explained.
* **Harm outweighs help 4:1.** ``effective_score = trust × freshness
  − 4 × decayed(harmful) + decayed(helpful)``. A rule that broke three turns
  is gone long before eight good ones could have saved it.
* **Inversion.** When a rule is mostly harmful (>50% of the decayed weight,
  at least 3 harmful events) it is not deleted — it is *inverted* into an
  anti-pattern: ``AVOID: <the original text>``. What the system learned the
  hard way is worth more as a warning than as a gap.

Retrieval is hybrid and degrades explicitly: lexical BM25-lite (0.45) +
semantic vectors (0.45) + evidence-graph overlap (0.10); with no vector store
the lexical lane is renormalised to 0.90 and the result says ``degraded``.
Never an error, because the vector store may simply not be installed.

Storage is its own SQLite file (``DATA_DIR/memory_engine.db``, WAL,
short-lived connections under a module lock) so this feature can never take
the app's database with it. A corrupt file is moved aside and recreated.
:func:`pack`, :func:`note_injected` and :func:`record_outcome` sit on the chat
hot path and NEVER raise — a broken store costs the block, not the turn.

Layer 2 (the deterministic Curator) lives in ``src/memory_curator.py``.
Pure stdlib.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src import two_tier_search
from src.memory import tokenize

logger = logging.getLogger(__name__)

try:  # pragma: no cover - constants always import in the app
    from src.constants import DATA_DIR as _DEFAULT_DATA_DIR
except Exception:  # noqa: BLE001 - standalone use (tests, tooling)
    _DEFAULT_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# Module-level so tests can point the store somewhere disposable.
DATA_DIR = _DEFAULT_DATA_DIR
DB_FILENAME = "memory_engine.db"


# ---------------------------------------------------------------------------
# Vocabulary and constants
# ---------------------------------------------------------------------------

LEVELS: Tuple[str, ...] = ("working", "episodic", "semantic", "procedural")

# Time decay of the ITEM itself. `procedural` is None on purpose: a rule does
# not get less true with age, it only dies by contradiction.
HALF_LIFE_DAYS: Dict[str, Optional[float]] = {
    "working": 1.0,
    "episodic": 30.0,
    "semantic": 180.0,
    "procedural": None,
}

TRUST_CLASSES: Dict[str, float] = {
    "human_explicit": 0.85,
    "agent_validated": 0.65,
    "agent_assertion": 0.50,
    "legacy_import": 0.30,
}

STATUSES: Tuple[str, ...] = ("active", "deprecated", "anti_pattern")
MATURITIES: Tuple[str, ...] = ("candidate", "established", "proven", "deprecated")
EVIDENCE_KINDS: Tuple[str, ...] = ("chat", "file", "dispatch")
FEEDBACK_KINDS: Tuple[str, ...] = ("helpful", "harmful")

# MEM-01: the SHAPE of a memory, independent of `level` (its decay lane) and
# `status` (its lifecycle state). A `preference` and a `procedure` can both be
# `level="procedural"`; keeping them apart is what lets the dashboard ask "why
# do I have this?" and get an answer sharper than "it's a rule".
TYPES: Tuple[str, ...] = ("preference", "fact", "procedure", "decision", "anti_pattern")
# MEM-01: who can see it. `owner`/`project` columns already gate visibility
# (scoped_items); `scope` is the human-readable label of that same gate, plus
# room for a session-local memory the two columns alone cannot express.
SCOPE_GLOBAL = "global"
TOMBSTONE_TABLE = "tombstones"

# MEM-01: how sensitive the CONTENT is, independent of trust/status/type.
# "normal" packs like anything else; "sensitive" is personal data the user
# stated about themselves or someone else (packed, but a caller assembling a
# prompt for a less-trusted destination — a shared workflow, an exported
# report — has an explicit field to filter on instead of guessing from text);
# "secret" is a credential or token-shaped fact and is never included by
# `pack()`/`pack_detail()` regardless of caller, the same way a `SecretInBlock`
# refusal in `context_engine/blocks.py` keeps one out of a compiled packet.
SENSITIVITY_LEVELS: Tuple[str, ...] = ("normal", "sensitive", "secret")

# MEM-01: confirmed/inferred/obsolete, computed from the existing `status` +
# `trust_class` columns rather than stored as a fourth lifecycle field. The
# two are answering different questions — `status` is "is this item still in
# the working set" (active/deprecated/anti_pattern) and MUST keep exactly
# that vocabulary (the Curator, `is_valid_now`, `scoped_items` and every
# existing row all key off it) — `confidence_state` is "how sure are we this
# is true", which the backlog's own three words describe better than
# reusing `status` for both would. See `confidence_state()` below.
CONFIDENCE_STATES: Tuple[str, ...] = ("confirmed", "inferred", "obsolete")

# Feedback events decay with their own half-life, independent of the item's.
FEEDBACK_HALF_LIFE_DAYS = 90.0
# One harmful event cancels four helpful ones.
HARM_WEIGHT = 4.0
# Floor used when a (possibly negative) effective score multiplies relevance,
# and the line under which the Curator deprecates an item.
SCORE_FLOOR = 0.05

# Maturity ladder.
ESTABLISHED_MIN_REFS = 3
PROVEN_MIN_REFS = 8
PROVEN_MAX_HARM_RATIO = 0.20
# Inversion: mostly harmful, and enough events to mean it.
INVERT_HARM_RATIO = 0.50
INVERT_MIN_HARMFUL = 3
# Deprecated items untouched this long are deleted by the Curator.
PRUNE_AFTER_DAYS = 90.0
# Jaccard similarity above which two items are the same item.
DEDUPE_SIMILARITY = 0.85
# A procedural rule with a helpful event this recent survives deprecation.
RECENT_HELPFUL_DAYS = 30.0

# Hybrid retrieval weights, and the renormalised lexical weight used when the
# semantic lane is absent (explicit degradation, never an error).
W_LEXICAL = 0.45
W_SEMANTIC = 0.45
W_GRAPH = 0.10
# Rare-term lane (identifiers read verbatim, see src.two_tier_search): ADDED to
# the three lanes above rather than taken out of them, so a memory that holds
# the identifier the query names outranks any memory the other lanes can reach
# without it (their best case is 0.45 + 0.45 + 0.10 = 1.0). Zero for a query
# with no identifier in it.
W_EXACT = 1.0
W_LEXICAL_DEGRADED = 0.90

BM25_K1 = 1.5
BM25_B = 0.75

MAX_TEXT_CHARS = 2000
MAX_EXCERPT_CHARS = 200
MAX_REF_CHARS = 400
MAX_REASON_CHARS = 300
# A row must not grow without bound: keep the newest N of each list.
MAX_EVENTS = 200
DEFAULT_PACK_CHARS = 1800

# Job B: the hard cap the injected memory block must never exceed, regardless
# of what a caller asks pack_detail() for. `injection_budget()` clamps to
# this; the module-level default doubles as the fallback when the setting
# is unreadable.
DEFAULT_BLOCK_MAX_CHARS = 6000

PACK_RULES_HEADER = "## Learned rules"
PACK_MEMORIES_HEADER = "## Relevant memories"
PACK_ANTI_HEADER = "## Known anti-patterns"


class MemoryEngineError(ValueError):
    """Invalid input or an unusable store — routes map this to a 400."""


# ---------------------------------------------------------------------------
# Time helpers (every scoring function takes an injectable `now`)
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return _iso(_utcnow())


def parse_iso(text: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _days_since(then: Any, now: Optional[datetime] = None) -> float:
    """Whole-and-fractional days between `then` and `now`, never negative.

    An unparseable timestamp counts as "just now" rather than "infinitely
    old": a bad string must not silently delete an item.
    """
    parsed = parse_iso(then)
    if parsed is None:
        return 0.0
    return max(0.0, ((now or _utcnow()) - parsed).total_seconds() / 86400.0)


# ---------------------------------------------------------------------------
# Scoring — pure functions over an item dict, unit-testable, no I/O
# ---------------------------------------------------------------------------


def decayed(events: Optional[Sequence[Dict[str, Any]]],
            now: Optional[datetime] = None) -> float:
    """Σ weight × 0.5 ^ (days_since / 90) over a feedback list."""
    total = 0.0
    for event in events or []:
        if not isinstance(event, dict):
            continue
        try:
            weight = float(event.get("weight", 1.0))
        except (TypeError, ValueError):
            weight = 1.0
        days = _days_since(event.get("ts"), now)
        total += weight * (0.5 ** (days / FEEDBACK_HALF_LIFE_DAYS))
    return total


def freshness(level: str, updated_at: Any, now: Optional[datetime] = None) -> float:
    """0.5 ^ (days_since_updated / half_life); always 1.0 for procedural."""
    half_life = HALF_LIFE_DAYS.get(str(level or ""), HALF_LIFE_DAYS["semantic"])
    if half_life is None:          # procedural: no time decay at all
        return 1.0
    return 0.5 ** (_days_since(updated_at, now) / half_life)


def effective_score(item: Dict[str, Any], now: Optional[datetime] = None) -> float:
    """trust × freshness − 4 × decayed(harmful) + decayed(helpful)."""
    try:
        trust = float(item.get("trust", 0.0) or 0.0)
    except (TypeError, ValueError):
        trust = 0.0
    fresh = freshness(item.get("level"), item.get("updated_at"), now)
    return (trust * fresh
            - HARM_WEIGHT * decayed(item.get("harmful"), now)
            + decayed(item.get("helpful"), now))


def harmful_ratio(item: Dict[str, Any], now: Optional[datetime] = None) -> float:
    """decayed(harmful) / (decayed(helpful) + decayed(harmful)); 0.0 with no
    feedback at all — "no evidence of harm", not "maximum harm"."""
    good = decayed(item.get("helpful"), now)
    bad = decayed(item.get("harmful"), now)
    total = good + bad
    return (bad / total) if total > 0 else 0.0


def distinct_refs(events: Optional[Sequence[Dict[str, Any]]]) -> int:
    """How many DIFFERENT sources vouched for an item. Eight helpful events
    from one runaway loop are one ref, not eight."""
    refs = set()
    for event in events or []:
        if not isinstance(event, dict):
            continue
        ref = str(event.get("ref") or "").strip()
        if ref:
            refs.add(ref)
    return len(refs)


# ---------------------------------------------------------------------------
# Storage — DATA_DIR/memory_engine.db, its own file, never a core migration
# ---------------------------------------------------------------------------

_DB_LOCK = threading.RLock()

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS items (
        id            TEXT PRIMARY KEY,
        owner         TEXT NOT NULL DEFAULT '',
        project       TEXT NOT NULL DEFAULT '',
        level         TEXT NOT NULL DEFAULT 'semantic',
        text          TEXT NOT NULL DEFAULT '',
        category      TEXT NOT NULL DEFAULT '',
        trust_class   TEXT NOT NULL DEFAULT 'agent_assertion',
        trust         REAL NOT NULL DEFAULT 0.5,
        confidence    REAL NOT NULL DEFAULT 0.5,
        status        TEXT NOT NULL DEFAULT 'active',
        maturity      TEXT NOT NULL DEFAULT 'candidate',
        evidence      TEXT NOT NULL DEFAULT '[]',
        helpful       TEXT NOT NULL DEFAULT '[]',
        harmful       TEXT NOT NULL DEFAULT '[]',
        inverted_from TEXT NOT NULL DEFAULT '',
        created_at    TEXT NOT NULL DEFAULT '',
        updated_at    TEXT NOT NULL DEFAULT '',
        last_accessed TEXT NOT NULL DEFAULT '',
        access_count  INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_items_scope ON items(owner, project)",
    "CREATE INDEX IF NOT EXISTS idx_items_status ON items(status, level)",
    """
    CREATE TABLE IF NOT EXISTS injected_turns (
        key TEXT PRIMARY KEY,
        event_id TEXT NOT NULL,
        ids TEXT NOT NULL,
        ts REAL NOT NULL
    )
    """,
    # MEM-02: forget()/correct() leave one row here per deleted item so a
    # later reindex, backup restore or consolidation pass can tell "never
    # existed" apart from "the user removed this on purpose" and refuse to
    # bring it back. Looked up by `text_key`, never by `item_id` — the whole
    # point is to catch the SAME fact being reinserted under a new id.
    f"""
    CREATE TABLE IF NOT EXISTS {TOMBSTONE_TABLE} (
        id            TEXT PRIMARY KEY,
        item_id       TEXT NOT NULL DEFAULT '',
        owner         TEXT NOT NULL DEFAULT '',
        project       TEXT NOT NULL DEFAULT '',
        level         TEXT NOT NULL DEFAULT '',
        text_key      TEXT NOT NULL DEFAULT '',
        reason        TEXT NOT NULL DEFAULT '',
        ref           TEXT NOT NULL DEFAULT '',
        tombstoned_at TEXT NOT NULL DEFAULT ''
    )
    """,
    f"CREATE INDEX IF NOT EXISTS idx_tombstones_key ON {TOMBSTONE_TABLE}(text_key)",
)

_COLUMNS = (
    "id", "owner", "project", "level", "text", "category", "trust_class", "trust",
    "confidence", "status", "maturity", "evidence", "helpful", "harmful",
    "inverted_from", "created_at", "updated_at", "last_accessed", "access_count",
    "type", "scope", "session_id", "valid_from", "valid_until", "provenance",
    "sensitivity", "pinned", "suppressed",
)

_TOMBSTONE_COLUMNS = (
    "id", "item_id", "owner", "project", "level", "text_key", "reason", "ref",
    "tombstoned_at",
)

# MEM-01: additive migration for a store created before these columns
# existed. `(column, ddl, backfill_sql_or_None)` — the backfill runs ONLY the
# first time a column is actually added, never on every open, so a value a
# user or the Curator later wrote to it is never stomped on restart.
_MEM01_MIGRATIONS: Tuple[Tuple[str, str, Optional[str]], ...] = (
    ("type", "TEXT NOT NULL DEFAULT 'fact'",
     "UPDATE items SET type = 'anti_pattern' WHERE status = 'anti_pattern'; "
     "UPDATE items SET type = 'procedure' WHERE level = 'procedural' AND status != 'anti_pattern'"),
    ("scope", "TEXT NOT NULL DEFAULT 'global'",
     "UPDATE items SET scope = 'project:' || project WHERE project != ''"),
    ("session_id", "TEXT NOT NULL DEFAULT ''", None),
    ("valid_from", "TEXT NOT NULL DEFAULT ''",
     "UPDATE items SET valid_from = created_at WHERE valid_from = ''"),
    ("valid_until", "TEXT NOT NULL DEFAULT ''", None),
    ("provenance", "TEXT NOT NULL DEFAULT '{}'", None),
    ("sensitivity", "TEXT NOT NULL DEFAULT 'normal'", None),
    # Job C (owner review panel): a pinned item is always included in
    # pack_detail() ahead of everything else in its section regardless of
    # score; a suppressed one is excluded from every pack section and from
    # search() results used to build one, without being deleted or
    # tombstoned — the owner can un-suppress it later. Neither flag changes
    # effective_score/harmful_ratio, which stay pure functions of feedback.
    ("pinned", "INTEGER NOT NULL DEFAULT 0", None),
    ("suppressed", "INTEGER NOT NULL DEFAULT 0", None),
)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Add any MEM-01 column this database predates it, then backfill it
    once from the fields that already carried the same information
    (`project` → `scope`, `created_at` → `valid_from`, `status`/`level` →
    `type`). Every existing row keeps working; nothing is renamed."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(items)").fetchall()}
    for column, ddl, backfill in _MEM01_MIGRATIONS:
        if column in existing:
            continue
        conn.execute(f"ALTER TABLE items ADD COLUMN {column} {ddl}")
        if backfill:
            conn.executescript(backfill if backfill.rstrip().endswith(";") else backfill + ";")


def db_path() -> str:
    return os.path.join(DATA_DIR, DB_FILENAME)


def _quarantine(path: str, reason: Any) -> None:
    """Move an unreadable database aside so a fresh one can be created.

    Nothing is deleted while it can be kept: a `.corrupt` copy stays on disk
    for anyone who wants to try `sqlite3 .recover` on it later.
    """
    for suffix in ("", "-wal", "-shm"):
        victim = path + suffix
        if not os.path.exists(victim):
            continue
        try:
            os.replace(victim, victim + ".corrupt")
        except OSError:
            try:
                os.unlink(victim)
            except OSError:
                pass
    logger.warning("memory_engine.db was unusable (%s); moved aside and recreated", reason)


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            # A filesystem that refuses WAL (some network mounts) is not a
            # reason to lose the feature — the default journal works fine.
            pass
        for statement in _SCHEMA:
            conn.execute(statement)
        _migrate_schema(conn)
        conn.execute("SELECT COUNT(*) FROM items").fetchone()
        conn.commit()
        return conn
    except Exception:
        with contextlib.suppress(Exception):
            conn.close()
        raise


def _open() -> sqlite3.Connection:
    path = db_path()
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        return _connect(path)
    except sqlite3.DatabaseError as exc:
        # "file is not a database", a truncated header, a half-written copy:
        # recreate rather than fail every call from here to the next restart.
        _quarantine(path, exc)
        try:
            return _connect(path)
        except sqlite3.Error as exc2:      # pragma: no cover - dead disk
            raise MemoryEngineError(f"memory engine store unusable: {exc2}") from exc2


@contextlib.contextmanager
def _db():
    """Short-lived connection under the module lock, committed on success."""
    with _DB_LOCK:
        conn = _open()
        try:
            yield conn
            conn.commit()
        finally:
            with contextlib.suppress(Exception):
                conn.close()


def _loads(raw: Any) -> List[Dict[str, Any]]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _load_provenance(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _row_to_item(row: sqlite3.Row) -> Dict[str, Any]:
    item = {key: row[key] for key in _COLUMNS}
    for key in ("evidence", "helpful", "harmful"):
        item[key] = _loads(item.get(key))
    item["provenance"] = _load_provenance(item.get("provenance"))
    item["access_count"] = int(item.get("access_count") or 0)
    item["pinned"] = bool(item.get("pinned"))
    item["suppressed"] = bool(item.get("suppressed"))
    for key in ("trust", "confidence"):
        try:
            item[key] = float(item.get(key) or 0.0)
        except (TypeError, ValueError):
            item[key] = 0.0
    return item


def memory_conflict_detection_enabled() -> bool:
    try:
        from src.settings import get_setting
        return bool(get_setting("memory_conflict_detection", True))
    except Exception:  # noqa: BLE001
        return True


def _open_conflict(item: Dict[str, Any], *, connection=None) -> Optional[Dict[str, Any]]:
    """The open conflict in which `item` is the OLDER side, or None. Never
    raises: a broken conflicts table must cost the marker, not the read."""
    if not memory_conflict_detection_enabled():
        return None
    try:
        from src import memory_conflicts
        if connection is not None:
            return memory_conflicts.open_conflict_for(item.get("id"), item.get("owner"),
                                                      connection=connection, strict=True)
        return memory_conflicts.open_conflict_for(item.get("id"), item.get("owner"))
    except Exception as exc:  # noqa: BLE001
        if connection is not None:
            raise
        logger.debug("memory engine: conflict lookup failed (%s)", exc)
        return None


def public_item(item: Dict[str, Any], now: Optional[datetime] = None, *,
                _conflict_connection=None) -> Dict[str, Any]:
    """The item as the API/tool/UI sees it: stored fields plus the COMPUTED
    score fields (never stored — they are a function of the clock).

    src/memory_conflicts.py: when this item is the OLDER side of an open
    contradiction, its effective_score is discounted (never hidden — it
    still ranks, just lower) and its text carries a short marker so a
    packed prompt tells the model these two disagree instead of handing it
    both as if they agreed.
    """
    out = dict(item)
    out["id8"] = str(item.get("id") or "")[:8]
    score = effective_score(item, now)
    if _conflict_connection is not None:
        conflict = _open_conflict(item, connection=_conflict_connection)
    else:
        conflict = _open_conflict(item)
    out["open_conflict"] = conflict
    if conflict:
        from src.memory_conflicts import RANKING_PENALTY
        score *= RANKING_PENALTY
        text = str(out.get("text") or "")
        marker = "(contradicted by a newer memory)"
        if marker not in text:
            out["text"] = f"{text} {marker}".strip()
    out["effective_score"] = round(score, 4)
    out["harmful_ratio"] = round(harmful_ratio(item, now), 4)
    out["helpful_count"] = len(item.get("helpful") or [])
    out["harmful_count"] = len(item.get("harmful") or [])
    out["distinct_helpful_refs"] = distinct_refs(item.get("helpful"))
    out["confidence_state"] = confidence_state(item)
    return out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise MemoryEngineError("text must not be empty")
    return text[:MAX_TEXT_CHARS]


def _valid_level(value: Any, default: str = "semantic") -> str:
    level = str(value or "").strip().lower()
    if not level:
        return default
    if level not in LEVELS:
        raise MemoryEngineError(f"level must be one of {', '.join(LEVELS)}")
    return level


def _valid_trust_class(value: Any, default: str = "agent_assertion") -> str:
    trust_class = str(value or "").strip().lower()
    if not trust_class:
        return default
    if trust_class not in TRUST_CLASSES:
        raise MemoryEngineError(
            f"trust_class must be one of {', '.join(TRUST_CLASSES)}")
    return trust_class


def _valid_status(value: Any) -> str:
    status = str(value or "").strip().lower()
    if status not in STATUSES:
        raise MemoryEngineError(f"status must be one of {', '.join(STATUSES)}")
    return status


def _valid_sensitivity(value: Any, default: str = "normal") -> str:
    sensitivity = str(value or "").strip().lower()
    if not sensitivity:
        return default
    if sensitivity not in SENSITIVITY_LEVELS:
        raise MemoryEngineError(
            f"sensitivity must be one of {', '.join(SENSITIVITY_LEVELS)}")
    return sensitivity


def confidence_state(item: Dict[str, Any]) -> str:
    """MEM-01: confirmed/inferred/obsolete for one item, computed — never
    stored, so it can never drift out of sync with the `status`/`trust_class`
    it is derived from.

    - ``obsolete``: the lifecycle already says so (``status == "deprecated"``)
      — a rule the Curator (or a human) retired stays obsolete no matter who
      originally asserted it.
    - ``confirmed``: still active/anti_pattern AND asserted at the highest
      trust class a human statement gets (``human_explicit``) — the backlog's
      own example, "a hypothesis a human confirmed", maps onto exactly the
      trust class `add_item` already gives a human-written memory.
    - ``inferred``: everything else still in the working set — an agent's own
      assertion or validation, or an imported row, that nobody has confirmed.
    """
    status = str(item.get("status") or "")
    if status == "deprecated":
        return "obsolete"
    if str(item.get("trust_class") or "") == "human_explicit":
        return "confirmed"
    return "inferred"


def _valid_type(value: Any, default: str) -> str:
    item_type = str(value or "").strip().lower()
    if not item_type:
        return default
    if item_type not in TYPES:
        raise MemoryEngineError(f"type must be one of {', '.join(TYPES)}")
    return item_type


def _compute_scope(owner: str, project: str, session_id: str) -> str:
    """The human-readable label of the SAME gate `scoped_items` already
    enforces via the `owner`/`project` columns — session first, since a
    session-scoped memory is the narrowest of the three."""
    if session_id:
        return f"session:{session_id}"
    if project:
        return f"project:{project}"
    return SCOPE_GLOBAL


def is_valid_now(item: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """MEM-01 vigencia: false once `valid_until` has passed or before
    `valid_from` starts. No window at all (both blank, the default for every
    item added before this field existed) is always valid — a refuted
    hypothesis needs an EXPLICIT `valid_until`, an absent one is not treated
    as "already expired"."""
    now = now or _utcnow()
    valid_from = parse_iso(item.get("valid_from"))
    if valid_from and now < valid_from:
        return False
    valid_until = parse_iso(item.get("valid_until"))
    if valid_until and now > valid_until:
        return False
    return True


def normalize_evidence(spans: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for span in (spans if isinstance(spans, (list, tuple)) else []):
        if not isinstance(span, dict):
            continue
        kind = str(span.get("kind") or "chat").strip().lower()
        record: Dict[str, Any] = {"kind": kind if kind in EVIDENCE_KINDS else "chat"}
        if span.get("session_id"):
            record["session_id"] = str(span["session_id"])[:120]
        if span.get("ref"):
            record["ref"] = str(span["ref"])[:MAX_REF_CHARS]
        excerpt = " ".join(str(span.get("excerpt") or "").split())[:MAX_EXCERPT_CHARS]
        if excerpt:
            record["excerpt"] = excerpt
        out.append(record)
    return out[-MAX_EVENTS:]


def _feedback_event(reason: str = "", ref: str = "", weight: float = 1.0,
                    now: Optional[datetime] = None,
                    event_id: str = "") -> Dict[str, Any]:
    try:
        weight = float(weight)
    except (TypeError, ValueError):
        weight = 1.0
    event = {
        "ts": _iso(now or _utcnow()),
        "weight": max(0.0, min(10.0, weight)),
        "reason": " ".join(str(reason or "").split())[:MAX_REASON_CHARS],
        "ref": str(ref or "")[:MAX_REF_CHARS],
    }
    if event_id:
        event["event_id"] = str(event_id)[:MAX_REF_CHARS]
    return event


# ---------------------------------------------------------------------------
# The semantic lane — present only when the vector store is importable AND
# initialized. Absence is a documented degradation, never an error.
# ---------------------------------------------------------------------------

_vector_state: Dict[str, Any] = {"tried": False, "store": None}


def set_vector_store(store: Any) -> None:
    """Install (or clear, with None) the semantic lane explicitly."""
    _vector_state["tried"] = True
    _vector_state["store"] = store


def reset_vector_store() -> None:
    _vector_state["tried"] = False
    _vector_state["store"] = None


def vector_store() -> Any:
    """The engine's own vector collection, or None. Tried once per process."""
    if _vector_state["tried"]:
        return _vector_state["store"]
    _vector_state["tried"] = True
    _vector_state["store"] = None
    try:
        from src.memory_vector import MemoryVectorStore

        class _EngineVectors(MemoryVectorStore):
            # Its own collection: learned items and plain memories must never
            # answer each other's queries.
            COLLECTION_NAME = "odysseus_memory_engine"

        store = _EngineVectors(DATA_DIR)
        if getattr(store, "healthy", False):
            _vector_state["store"] = store
        else:
            logger.info("memory engine: semantic lane unavailable, lexical only")
    except Exception as exc:  # noqa: BLE001 - optional dependency, never fatal
        logger.info("memory engine: semantic lane unavailable (%s), lexical only", exc)
    return _vector_state["store"]


def _index(item_id: str, text: str) -> None:
    store = vector_store()
    if not store:
        return
    try:
        store.add(item_id, text)
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory engine: index of %s failed: %s", item_id, exc)


def _unindex(item_id: str) -> None:
    store = _vector_state.get("store")
    if not store:
        return
    try:
        store.remove(item_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory engine: unindex of %s failed: %s", item_id, exc)


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def add_item(
    text: Any,
    *,
    owner: str = "",
    project: str = "",
    level: Any = "semantic",
    category: Any = "",
    trust_class: Any = "agent_assertion",
    confidence: Optional[float] = None,
    evidence: Any = None,
    status: Any = "active",
    maturity: Any = "candidate",
    type: Any = None,  # noqa: A002 - matches the public vocabulary (MEM-01)
    session_id: Any = "",
    valid_from: Any = None,
    valid_until: Any = None,
    provenance: Any = None,
    sensitivity: Any = "normal",
    respect_tombstones: bool = True,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Store one item. Raises MemoryEngineError on invalid input.

    MEM-02: when `respect_tombstones` is true (the default) and the trust
    class is anything but ``human_explicit``, text matching a forgotten
    memory in the same scope is refused — that is precisely the "resurrected
    by a reindex/import/consolidation" case the store must not allow. A human
    explicitly stating the same fact again is a new decision, not a
    resurrection, and is never blocked by this check.
    """
    clean = _clean_text(text)
    level = _valid_level(level)
    trust_class = _valid_trust_class(trust_class)
    status = _valid_status(status)
    sensitivity = _valid_sensitivity(sensitivity)
    maturity = str(maturity or "candidate").strip().lower()
    if maturity not in MATURITIES:
        raise MemoryEngineError(f"maturity must be one of {', '.join(MATURITIES)}")
    owner = str(owner or "")
    project = str(project or "")
    session_id = str(session_id or "")
    item_type = _valid_type(
        type,
        default=("anti_pattern" if status == "anti_pattern"
                 else ("procedure" if level == "procedural" else "fact")),
    )
    if (respect_tombstones and trust_class != "human_explicit"
            and is_tombstoned(clean, owner, project, level)):
        raise MemoryEngineError(
            "this text matches a memory that was explicitly forgotten in this "
            "scope; only an explicit human statement (trust_class="
            "'human_explicit') can re-add it"
        )
    trust = TRUST_CLASSES[trust_class]
    try:
        conf = float(confidence) if confidence is not None else trust
    except (TypeError, ValueError):
        conf = trust
    stamp = _iso(now or _utcnow())

    # MEM-TEMPORAL: fill valid_from/valid_until from the text itself when the
    # caller did not give either explicitly. Only an EXPLICIT date found in
    # the text is ever used; a bare "ya no"/"used to" with no date attaches
    # nothing but a `temporal_state` breadcrumb to provenance, never an
    # invented `valid_until`. See src/brain/temporal.py.
    temporal_state: Optional[str] = None
    if valid_from is None and valid_until is None:
        try:
            from src.settings import get_setting
            temporal_on = bool(get_setting("memory_temporal_parse", True))
        except Exception:  # noqa: BLE001
            temporal_on = True
        if temporal_on:
            try:
                from src.brain.temporal import parse_temporal
                parsed = parse_temporal(clean, now=(now or _utcnow()))
            except Exception:  # noqa: BLE001 - a broken parser costs the window, not the write
                parsed = None
            if parsed:
                if parsed.get("valid_from"):
                    valid_from = parsed["valid_from"]
                if parsed.get("valid_until"):
                    valid_until = parsed["valid_until"]
                if parsed.get("state") == "past" and not parsed.get("valid_until"):
                    temporal_state = "past"

    prov = dict(provenance) if isinstance(provenance, dict) else {}
    prov.setdefault("who", trust_class)
    if temporal_state:
        prov.setdefault("temporal_state", temporal_state)
    # FAUSTUS §120 B: a text over MAX_TEXT_CHARS is still stored (refusing
    # would lose the whole fact), but no longer silently: the item says how
    # long the original was, so a reader knows the stored text is a cut.
    full_len = len(" ".join(str(text or "").split()))
    if full_len > MAX_TEXT_CHARS:
        prov.setdefault("truncated_from_chars", full_len)
    item = {
        "id": uuid.uuid4().hex,
        "owner": owner,
        "project": project,
        "level": level,
        "text": clean,
        "category": str(category or "")[:80],
        "trust_class": trust_class,
        "trust": trust,
        "confidence": max(0.0, min(1.0, conf)),
        "status": status,
        "maturity": maturity,
        "evidence": normalize_evidence(evidence),
        "helpful": [],
        "harmful": [],
        "inverted_from": "",
        "created_at": stamp,
        "updated_at": stamp,
        "last_accessed": "",
        "access_count": 0,
        "type": item_type,
        "scope": _compute_scope(owner, project, session_id),
        "session_id": session_id,
        "valid_from": _iso(parse_iso(valid_from)) if parse_iso(valid_from) else stamp,
        "valid_until": _iso(parse_iso(valid_until)) if parse_iso(valid_until) else "",
        "provenance": prov,
        "sensitivity": sensitivity,
    }
    save_item(item)
    _index(item["id"], clean)
    from src import memory_journal
    memory_journal.record("rules", "create", item["id"], owner=item.get("owner") or "", after=dict(item),
                          source=str(item.get("trust_class") or ""))
    if memory_conflict_detection_enabled():
        try:
            from src import memory_conflicts
            memory_conflicts.detect_for(item)
        except Exception as exc:  # noqa: BLE001 - never block the write
            logger.debug("memory engine: conflict detection failed (%s)", exc)
        # A supersede can close the NEW item's window (a historical fact
        # arriving after the current one): hand back what is stored, so a
        # caller that re-saves the returned dict cannot undo that.
        stored = get_item(item["id"])
        if stored:
            item = stored
    return item


def _purge_recall(item: Optional[Dict[str, Any]]) -> None:
    """Drop cached recall copies of a memory that just left the context.

    The recall cache re-checks its source on every read anyway; this is the
    belt-and-braces cleanup so nothing lingers until the next prune."""
    if not item:
        return
    try:
        from src.context_engine import recall as _recall
        _recall.purge_source(str(item.get("owner") or ""), f"mem:{item.get('id')}")
    except Exception as exc:  # noqa: BLE001 - never block the write
        logger.debug("memory engine: recall purge skipped (%s)", exc)


def save_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Full upsert of an item dict (the Curator's write path too)."""
    row = dict(item)
    for key in ("evidence", "helpful", "harmful"):
        value = row.get(key) or []
        row[key] = json.dumps(list(value)[-MAX_EVENTS:], ensure_ascii=False)
    row["provenance"] = json.dumps(dict(row.get("provenance") or {}), ensure_ascii=False)
    row.setdefault("inverted_from", "")
    row.setdefault("last_accessed", "")
    row.setdefault("access_count", 0)
    row.setdefault("type", "fact")
    row.setdefault("scope", SCOPE_GLOBAL)
    row.setdefault("session_id", "")
    row.setdefault("valid_from", "")
    row.setdefault("valid_until", "")
    row.setdefault("sensitivity", "normal")
    values = [row.get(column) for column in _COLUMNS]
    placeholders = ", ".join("?" for _ in _COLUMNS)
    with _db() as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO items ({', '.join(_COLUMNS)}) VALUES ({placeholders})",
            values,
        )
    return item


def get_item(item_id: Any) -> Optional[Dict[str, Any]]:
    with _db() as conn:
        row = conn.execute("SELECT * FROM items WHERE id = ?", (str(item_id or ""),)).fetchone()
    return _row_to_item(row) if row else None


def resolve_id(prefix: Any) -> Optional[str]:
    """Full id for an exact id or an unambiguous ``id8`` prefix.

    pack() shows items as ``[id8]``, so that is what the model will quote
    back. An ambiguous prefix resolves to nothing rather than to a guess.
    """
    prefix = str(prefix or "").strip()
    if not prefix:
        return None
    with _db() as conn:
        row = conn.execute("SELECT id FROM items WHERE id = ?", (prefix,)).fetchone()
        if row:
            return str(row["id"])
        rows = conn.execute("SELECT id FROM items WHERE id LIKE ? LIMIT 2",
                            (prefix.replace("%", "") + "%",)).fetchall()
    return str(rows[0]["id"]) if len(rows) == 1 else None


def _set_flag(item_id: Any, column: str, value: bool,
             now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Shared body of `set_pinned`/`set_suppressed`: flip one boolean column,
    bump `updated_at`, return the item as stored, or None if it does not
    exist. Never touches score-bearing fields."""
    item_id = str(item_id or "")
    stamp = _iso(now or _utcnow())
    with _db() as conn:
        cursor = conn.execute(
            f"UPDATE items SET {column} = ?, updated_at = ? WHERE id = ?",
            (1 if value else 0, stamp, item_id),
        )
        if cursor.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    return _row_to_item(row) if row else None


def set_pinned(item_id: Any, pinned: bool,
               now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Job C: always include this item in `pack_detail()`, ahead of the rest
    of its section, for as long as it stays pinned."""
    return _set_flag(item_id, "pinned", bool(pinned), now)


def set_suppressed(item_id: Any, suppressed: bool,
                   now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Job C: stop this item from ever entering a pack or a search result,
    without deleting or tombstoning it — the owner can lift this later. Use
    `forget()` instead when the item should never come back at all."""
    item = _set_flag(item_id, "suppressed", bool(suppressed), now)
    if item and suppressed:
        _purge_recall(item)
    return item


def delete_item(item_id: Any) -> bool:
    item_id = str(item_id or "")
    before = get_item(item_id)
    with _db() as conn:
        cursor = conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
        deleted = cursor.rowcount > 0
    if deleted:
        _unindex(item_id)
        if before is not None:
            from src import memory_journal
            memory_journal.record("rules", "delete", item_id, owner=before.get("owner") or "", before=before)
    return deleted


# ---------------------------------------------------------------------------
# MEM-02: forget() / correct() — tombstoned deletion, no resurrection
# ---------------------------------------------------------------------------


def _text_key(owner: Any, project: Any, level: Any, text: Any) -> str:
    """Same-scope, same-text identity, independent of `id`. Whitespace and
    case are normalised so "Run the tests" and "run  the tests" tombstone the
    same fact — the wording an importer/extractor reproduces is rarely
    byte-identical to what a human originally typed."""
    norm = " ".join(str(text or "").split()).casefold()
    raw = "\x00".join((str(owner or ""), str(project or ""), str(level or ""), norm))
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def is_tombstoned(text: Any, owner: Any = "", project: Any = "", level: Any = "") -> bool:
    """True when `text` (same owner/project/level) was explicitly forgotten
    and never explicitly re-added since. Never raises: an unreadable store
    fails OPEN on this check alone would silently block every future write,
    so — like the rest of this module's hot-path functions — a broken store
    here costs the guard, not the call."""
    key = _text_key(owner, project, level, text)
    try:
        with _db() as conn:
            row = conn.execute(
                f"SELECT 1 FROM {TOMBSTONE_TABLE} WHERE text_key = ? LIMIT 1", (key,)
            ).fetchone()
        return row is not None
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory engine: tombstone check failed (%s); treated as clear", exc)
        return False


def list_tombstones(owner: Optional[str] = None, project: Optional[str] = None,
                    limit: int = 200) -> List[Dict[str, Any]]:
    where: List[str] = []
    params: List[Any] = []
    for column, value in (("owner", owner), ("project", project)):
        if value is not None:
            where.append(f"{column} = ?")
            params.append(str(value))
    sql = f"SELECT * FROM {TOMBSTONE_TABLE}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY tombstoned_at DESC LIMIT ?"
    params.append(max(1, min(2000, int(limit or 200))))
    with _db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [{col: row[col] for col in _TOMBSTONE_COLUMNS} for row in rows]


def forget(item_id: Any, *, reason: str = "", ref: str = "",
          now: Optional[datetime] = None, scrub_journal: bool = True) -> Optional[Dict[str, Any]]:
    """MEM-02: delete the item AND its derivatives, and leave a tombstone.

    "Derivatives" as of this store: the row itself (physical DELETE, same as
    `delete_item`) and its vector-store embedding (`_unindex`, same as
    `delete_item`) — there is no separate summary/consolidation cache in this
    module to clean (`memory_curator` reads `items` fresh on every run, it
    keeps nothing of its own). The tombstone is what makes the deletion
    durable across a REBUILD of either of those: `add_item` refuses to
    resurrect the same text into this scope by anything less than an
    explicit human statement (see `add_item`'s `respect_tombstones`).

    Returns the tombstone record, or None if the item did not exist (forget
    of an already-gone id is a no-op, not an error — the desired end state is
    already reached).
    """
    item = get_item(item_id)
    if not item:
        return None
    stamp = _iso(now or _utcnow())
    tombstone = {
        "id": uuid.uuid4().hex,
        "item_id": str(item["id"]),
        "owner": item.get("owner") or "",
        "project": item.get("project") or "",
        "level": item.get("level") or "",
        "text_key": _text_key(item.get("owner"), item.get("project"),
                              item.get("level"), item.get("text")),
        "reason": " ".join(str(reason or "").split())[:MAX_REASON_CHARS],
        "ref": str(ref or "")[:MAX_REF_CHARS],
        "tombstoned_at": stamp,
    }
    with _db() as conn:
        conn.execute(
            f"INSERT INTO {TOMBSTONE_TABLE} ({', '.join(_TOMBSTONE_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in _TOMBSTONE_COLUMNS)})",
            [tombstone[c] for c in _TOMBSTONE_COLUMNS],
        )
    delete_item(item["id"])
    _purge_recall(item)
    if scrub_journal:
        # A definitive forget: the journal of memory changes (#242) must not
        # keep the text either, or its undo would bring the item back.
        # `correct` keeps it, because the correction itself is undoable.
        from src import memory_journal
        memory_journal.scrub_item("rules", item["id"], owner=item.get("owner") or "")
    return tombstone


def _lenient(validator: Any, value: Any, default: Any) -> Any:
    """`validator(value, default)`, or `default` when the stored value is not
    valid any more — a field copied from an existing row (written before a
    validation existed, or by an older unvalidated path) must never be the
    reason a correction of that row fails."""
    try:
        return validator(value, default)
    except MemoryEngineError:
        return default


def _correction_window(old: Dict[str, Any], clean: str,
                       now: Optional[datetime]) -> Tuple[Any, Any, Optional[str]]:
    """(valid_from, valid_until, temporal_state) for a correction: the
    original's window carries over, and an explicit date in the corrected
    text (same parser and setting as `add_item`) overrides the matching end."""
    valid_from = old.get("valid_from") or None
    valid_until = old.get("valid_until") or None
    state: Optional[str] = None
    try:
        from src.settings import get_setting
        temporal_on = bool(get_setting("memory_temporal_parse", True))
    except Exception:  # noqa: BLE001
        temporal_on = True
    if temporal_on:
        try:
            from src.brain.temporal import parse_temporal
            parsed = parse_temporal(clean, now=(now or _utcnow()))
        except Exception:  # noqa: BLE001 - a broken parser costs the window, not the write
            parsed = None
        if parsed:
            if parsed.get("valid_from"):
                valid_from = parsed["valid_from"]
            if parsed.get("valid_until"):
                valid_until = parsed["valid_until"]
            if parsed.get("state") == "past" and not parsed.get("valid_until"):
                state = "past"
    return valid_from, valid_until, state


def correct(item_id: Any, new_text: Any, *, reason: str = "",
           now: Optional[datetime] = None, **fields: Any) -> Optional[Dict[str, Any]]:
    """MEM-02: replace an item with corrected text, procedure linked back to
    the original it replaces.

    The original is forgotten (tombstoned, same as `forget`) so nothing can
    resurrect the WRONG version; the correction itself is written with
    `respect_tombstones=False` because it is the explicit human act the
    tombstone exists to still allow — otherwise correcting a memory and
    having the corrected text collide with its own tombstone would make
    `correct` unusable. Any field in `fields` (e.g. `trust_class`, `evidence`,
    `pinned`) overrides what is copied from the original. Returns the NEW
    item, or None if `item_id` did not exist.

    A correction changes the text, nothing else the owner decided: `pinned`,
    `suppressed`, `sensitivity` and the validity window carry over (a
    sensitivity silently reset to "normal" would be a privacy regression).
    The replacement is fully built and validated BEFORE the original is
    tombstoned, and if writing it still fails the original is put back, so a
    correction can never lose the memory it was correcting.
    """
    old = get_item(item_id)
    if not old:
        return None
    if not isinstance(new_text, str) or not new_text.strip():
        raise MemoryEngineError("correct(): new_text must be a non-empty string")
    clean = _clean_text(new_text)
    provenance = dict(old.get("provenance") or {})
    provenance["corrected_from"] = str(item_id)
    kwargs: Dict[str, Any] = {
        "owner": old.get("owner", ""),
        "project": old.get("project", ""),
        "level": _lenient(_valid_level, old.get("level"), "semantic"),
        "category": old.get("category", ""),
        "trust_class": _lenient(_valid_trust_class, old.get("trust_class"), "agent_assertion"),
        "confidence": old.get("confidence"),
        "evidence": old.get("evidence") or [],
        "status": "active",
        "maturity": "candidate",
        "type": _lenient(_valid_type, old.get("type"), None),
        "session_id": old.get("session_id", ""),
        "sensitivity": _lenient(_valid_sensitivity, old.get("sensitivity"), "normal"),
        "provenance": provenance,
    }
    if "valid_from" not in fields and "valid_until" not in fields:
        valid_from, valid_until, state = _correction_window(old, clean, now)
        kwargs["valid_from"], kwargs["valid_until"] = valid_from, valid_until
        if state:
            provenance.setdefault("temporal_state", state)
    pinned = bool(fields.pop("pinned", old.get("pinned")))
    suppressed = bool(fields.pop("suppressed", old.get("suppressed")))
    kwargs.update(fields)

    # Validate everything add_item will, while the original is still intact.
    _valid_level(kwargs.get("level"))
    _valid_trust_class(kwargs.get("trust_class"))
    _valid_status(kwargs.get("status"))
    _valid_sensitivity(kwargs.get("sensitivity"))
    _valid_type(kwargs.get("type"), "fact")
    if str(kwargs.get("maturity") or "candidate").strip().lower() not in MATURITIES:
        raise MemoryEngineError(f"maturity must be one of {', '.join(MATURITIES)}")
    for key in ("valid_from", "valid_until"):
        value = kwargs.get(key)
        if value not in (None, "") and parse_iso(value) is None:
            raise MemoryEngineError(f"{key} must be an ISO date or timestamp")

    tombstone = forget(item_id, reason=reason or "corrected", now=now, scrub_journal=False)
    if tombstone:
        provenance["tombstone_id"] = tombstone["id"]
    kwargs["respect_tombstones"] = False
    kwargs["now"] = now
    try:
        new_item = add_item(clean, **kwargs)
    except Exception:
        # Put the original back exactly as it was: a correction that did
        # not land must not have deleted anything.
        save_item(old)
        _index(str(old["id"]), str(old.get("text") or ""))
        if tombstone:
            with _db() as conn:
                conn.execute(f"DELETE FROM {TOMBSTONE_TABLE} WHERE id = ?", (tombstone["id"],))
        raise
    if pinned:
        new_item = _set_flag(new_item["id"], "pinned", True, now) or new_item
    if suppressed:
        new_item = _set_flag(new_item["id"], "suppressed", True, now) or new_item
    return new_item


def list_items(
    *,
    owner: Optional[str] = None,
    project: Optional[str] = None,
    status: Optional[str] = None,
    level: Optional[str] = None,
    limit: int = 200,
    as_of: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Exact-match filtering (this is the dashboard's list). ``None`` for a
    filter means "any"; ``""`` means "the global/unscoped ones only".

    MEM-TEMPORAL: ``as_of`` is opt-in and OFF by default — the dashboard's
    own list must keep showing every matching row (deprecated ones
    included) exactly as it always has. Pass a datetime to additionally
    filter to items whose validity window (``is_valid_now``) covers that
    instant, the same check ``search()`` applies on the recall path.
    """
    where: List[str] = []
    params: List[Any] = []
    for column, value in (("owner", owner), ("project", project),
                          ("status", status), ("level", level)):
        if value is not None:
            where.append(f"{column} = ?")
            params.append(str(value))
    sql = "SELECT * FROM items"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY updated_at DESC, id ASC LIMIT ?"
    params.append(max(1, min(2000, int(limit or 200))))
    with _db() as conn:
        rows = conn.execute(sql, params).fetchall()
    items = [_row_to_item(row) for row in rows]
    if as_of is not None:
        items = [item for item in items if is_valid_now(item, as_of)]
    return items


def context_snapshot(
    owner: str, project: str,
    statuses: Sequence[str] = ("active", "anti_pattern"),
    *, now: Optional[datetime] = None, include_items: bool = False,
) -> list:
    """Strict read of scoped rows and their conflict projections in one snapshot.

    This does not initialize, repair, migrate or touch the store. Missing or
    incompatible stores and conflict tables raise rather than certify absence.
    SQLite may create/use operational WAL/SHM sidecars in read-only mode; this
    promises no application-state writes, not zero filesystem activity.
    The caller can select standing rules from these normal public projections;
    this API does not query or initialize the semantic/vector lane.
    """
    from pathlib import Path
    if not isinstance(owner, str) or not isinstance(project, str):
        raise ValueError("context snapshot requires explicit owner and project strings")
    path = Path(db_path()).absolute()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        # Even an empty scoped result must not certify a missing/incompatible
        # schema. These probes are SELECT-only and share the read transaction.
        connection.execute("SELECT " + ",".join(_COLUMNS) + " FROM items LIMIT 0")
        if memory_conflict_detection_enabled():
            from src import memory_conflicts
            connection.execute("SELECT " + ",".join(memory_conflicts._COLUMNS) +
                               " FROM memory_conflicts LIMIT 0")
        where = ["(owner = ? OR owner = '')", "(project = ? OR project = '')"]
        params = [owner, project]
        if statuses:
            where.append("status IN (%s)" % ", ".join("?" for _ in statuses))
            params.extend(str(status) for status in statuses)
        rows = connection.execute("SELECT * FROM items WHERE " + " AND ".join(where), params).fetchall()
        instant = now or _utcnow()
        out = []
        for row in rows:
            item = _row_to_item(row)
            projection = public_item(item, instant, _conflict_connection=connection)
            out.append((item, projection) if include_items else projection)
        return out
    finally:
        connection.close()


def scoped_items(
    owner: Optional[str] = None,
    project: Optional[str] = None,
    statuses: Sequence[str] = ("active", "anti_pattern"),
) -> List[Dict[str, Any]]:
    """Everything visible from one seat: the caller's own items plus the
    unscoped ones. A rule with no project is a rule everywhere."""
    where: List[str] = []
    params: List[Any] = []
    if owner is not None:
        where.append("(owner = ? OR owner = '')")
        params.append(str(owner))
    if project is not None:
        where.append("(project = ? OR project = '')")
        params.append(str(project))
    if statuses:
        where.append("status IN (%s)" % ", ".join("?" for _ in statuses))
        params.extend(str(s) for s in statuses)
    sql = "SELECT * FROM items"
    if where:
        sql += " WHERE " + " AND ".join(where)
    with _db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_item(row) for row in rows]


def add_feedback(
    item_id: Any,
    kind: Any,
    *,
    reason: str = "",
    ref: str = "",
    weight: float = 1.0,
    now: Optional[datetime] = None,
    event_id: str = "",
) -> Optional[Dict[str, Any]]:
    """Append one helpful/harmful event. Returns the updated item, or None
    when the item is gone. Does NOT re-evaluate maturity — that is the
    Curator's job, so scoring stays a pure function of the record."""
    kind = str(kind or "").strip().lower()
    if kind not in FEEDBACK_KINDS:
        raise MemoryEngineError("kind must be 'helpful' or 'harmful'")
    item = get_item(item_id)
    if not item:
        return None
    events = list(item.get(kind) or [])
    events.append(_feedback_event(reason=reason, ref=ref, weight=weight,
                                  now=now, event_id=event_id))
    item[kind] = events[-MAX_EVENTS:]
    # updated_at is the freshness clock: feedback IS a touch of the item.
    item["updated_at"] = _iso(now or _utcnow())
    save_item(item)
    return item


def add_evidence(item_id: Any, spans: Any) -> Optional[Dict[str, Any]]:
    item = get_item(item_id)
    if not item:
        return None
    item["evidence"] = (list(item.get("evidence") or []) + normalize_evidence(spans))[-MAX_EVENTS:]
    save_item(item)
    return item


def evidence_dependents(ref: str, *, owner: str, project: Optional[str] = None,
                        kind: Optional[str] = None) -> List[Dict[str, Any]]:
    """Active memories citing an exact source ref within one owner's scope.

    This read-only inventory is the first step of source retraction. A shared
    filename, substring or another owner's evidence must never count as the
    same source. ``project=None`` checks all projects of the named owner;
    passing a project selects that exact project, including ``""``.
    """
    if not isinstance(ref, str) or not ref.strip():
        raise MemoryEngineError("evidence ref must be a non-empty string")
    if not isinstance(owner, str) or not owner.strip():
        raise MemoryEngineError("evidence owner must be explicit")
    if kind is not None and kind not in EVIDENCE_KINDS:
        raise MemoryEngineError(f"evidence kind must be one of {', '.join(EVIDENCE_KINDS)}")
    where = "owner = ? AND status IN ('active', 'anti_pattern')"
    params: List[Any] = [owner]
    if project is not None:
        where += " AND project = ?"
        params.append(str(project))
    with _db() as conn:
        rows = conn.execute(f"SELECT * FROM items WHERE {where} ORDER BY id", params).fetchall()
    return [item for item in (_row_to_item(row) for row in rows)
            if any(isinstance(span, dict) and span.get("ref") == ref
                   and (kind is None or span.get("kind") == kind)
                   for span in item.get("evidence") or [])]


def _retraction_decision(item: Dict[str, Any], ref: str,
                         kind: str) -> Tuple[List[Dict[str, Any]], str]:
    """The same support rule for a read-only preview and the actual write."""
    from src.memory_grounding import check_item

    remaining = [span for span in item.get("evidence") or []
                 if not (isinstance(span, dict) and span.get("ref") == ref
                         and span.get("kind") == kind)]
    excerpts = [str(span.get("excerpt") or "") for span in remaining
                if isinstance(span, dict) and str(span.get("excerpt") or "").strip()]
    check = check_item(item.get("text"), excerpts)
    claim = " ".join(str(item.get("text") or "").split()).casefold()
    exact_excerpt = bool(claim) and any(
        claim in " ".join(excerpt.split()).casefold() for excerpt in excerpts)
    # check_item has no specifics to verify for some generic claims; in that
    # case an unrelated surviving excerpt is not sufficient proof.
    grounded = bool(excerpts) and (exact_excerpt or
                                   (check["checked"] > 0 and check["grounded"]))
    return remaining, "retain" if grounded else "forget"


def plan_evidence_retraction(ref: str, *, owner: str, kind: str,
                             project: Optional[str] = None) -> Dict[str, Any]:
    """Read-only preview of which memories a source withdrawal would affect."""
    dependents = evidence_dependents(ref, owner=owner, project=project, kind=kind)
    entries = []
    for item in dependents:
        remaining, action = _retraction_decision(item, ref, kind)
        entries.append({"id": item["id"], "action": action,
                        "remaining_evidence_count": len(remaining)})
    return {"ref": ref, "kind": kind, "owner": owner, "project": project,
            "entries": entries}


def retract_evidence(ref: str, *, owner: str, kind: str,
                     project: Optional[str] = None,
                     now: Optional[datetime] = None) -> Dict[str, Any]:
    """Withdraw one source and forget memories it no longer supports.

    Only exact ref/kind matches for the explicitly named owner are touched.
    A memory with other evidence survives when that evidence still grounds
    its checkable specifics; otherwise ``forget`` removes it and blocks
    automatic resurrection of the same claim through a tombstone.
    """
    dependents = evidence_dependents(ref, owner=owner, project=project, kind=kind)
    retained: List[str] = []
    forgotten: List[str] = []
    for item in dependents:
        remaining, action = _retraction_decision(item, ref, kind)
        if action == "retain":
            item["evidence"] = remaining
            item["updated_at"] = _iso(now or _utcnow())
            save_item(item)
            retained.append(item["id"])
        else:
            forget(item["id"], reason=f"evidence retracted: {kind}:{ref}",
                   ref=ref, now=now)
            forgotten.append(item["id"])
    return {"ref": ref, "kind": kind, "owner": owner, "project": project,
            "retained_ids": retained, "forgotten_ids": forgotten}


def touch(ids: Iterable[str], now: Optional[datetime] = None) -> int:
    """Bump last_accessed / access_count for items actually surfaced."""
    ids = [str(i) for i in (ids or []) if i]
    if not ids:
        return 0
    stamp = _iso(now or _utcnow())
    with _db() as conn:
        cursor = conn.execute(
            "UPDATE items SET last_accessed = ?, access_count = access_count + 1 "
            "WHERE id IN (%s)" % ", ".join("?" for _ in ids),
            [stamp, *ids],
        )
        return cursor.rowcount


# ---------------------------------------------------------------------------
# Hybrid retrieval
# ---------------------------------------------------------------------------


_LANGUAGE_ALIASES = {"js": "javascript", "ts": "typescript"}
_PROGRAMMING_CUES = frozenset({
    "javascript", "typescript", "python", "programming", "code", "coding",
    "compiler", "compilation", "transpile", "syntax", "indent", "indentation",
    "lint", "linting", "frontend", "backend", "react", "npm", "async",
    "programacion", "programación", "codigo", "código", "sangria", "sangría",
})


def _tokens(text: Any) -> List[str]:
    tokens = [tok.lower() for tok in tokenize(str(text or "")) if tok and tok.strip()]
    # Canonicalize only whole abbreviations in an explicit programming context.
    # Initials, TS timestamps, Go/R, identifiers and filenames stay literal.
    # This is BM25-only: persisted hash/neural vectors need no reindexing.
    if _PROGRAMMING_CUES.intersection(tokens):
        return [_LANGUAGE_ALIASES.get(token, token) for token in tokens]
    return tokens


def bm25_scores(query: str, docs: Sequence[Tuple[str, str]]) -> Dict[str, float]:
    """BM25-lite over ``tokenize()``, normalised to 0..1 by the top hit.

    Stdlib only and deliberately small: the corpus is one user's learned
    items, not a web index.
    """
    query_tokens = _tokens(query)
    if not query_tokens or not docs:
        return {}
    tokenised = [(doc_id, _tokens(text)) for doc_id, text in docs]
    lengths = [len(tokens) for _, tokens in tokenised]
    total_docs = len(tokenised)
    avgdl = (sum(lengths) / total_docs) if total_docs else 0.0
    if avgdl <= 0:
        return {}
    df: Dict[str, int] = {}
    for _, tokens in tokenised:
        for term in set(tokens):
            df[term] = df.get(term, 0) + 1
    scores: Dict[str, float] = {}
    for doc_id, tokens in tokenised:
        if not tokens:
            continue
        length = len(tokens)
        total = 0.0
        for term in set(query_tokens):
            freq = tokens.count(term)
            if not freq:
                continue
            idf = math.log(1.0 + (total_docs - df.get(term, 0) + 0.5) / (df.get(term, 0) + 0.5))
            total += idf * (freq * (BM25_K1 + 1.0)) / (
                freq + BM25_K1 * (1.0 - BM25_B + BM25_B * length / avgdl))
        if total > 0:
            scores[doc_id] = total
    top = max(scores.values()) if scores else 0.0
    return {doc_id: value / top for doc_id, value in scores.items()} if top > 0 else {}


_OBJ_RE = re.compile(r"\bOBJ-\d+\b", re.IGNORECASE)
_PATHY_RE = re.compile(r"^[\w./\\-]+\.[A-Za-z0-9]{1,6}$")


def graph_keys(text: Any, *, include_path_basenames: bool = True) -> set:
    """The OBJ-ids and file-path tokens in a string — the join key between a
    query and an item's evidence refs."""
    raw = str(text or "")
    keys = {match.upper() for match in _OBJ_RE.findall(raw)}
    for token in re.split(r"[\s,;:()\[\]{}\"'<>]+", raw):
        token = token.strip().rstrip(".,;:")
        if not token or len(token) < 3:
            continue
        if "/" in token or "\\" in token or _PATHY_RE.match(token):
            lowered = token.lower().replace("\\", "/")
            while lowered.startswith("./"):
                lowered = lowered[2:]
            keys.add(lowered)
            base = lowered.rsplit("/", 1)[-1]
            if base and (include_path_basenames or base == lowered):
                keys.add(base)
    return keys


def _item_graph_keys(item: Dict[str, Any]) -> set:
    keys: set = set()
    for span in item.get("evidence") or []:
        if not isinstance(span, dict):
            continue
        keys |= graph_keys(span.get("ref"))
    return keys


def _semantic_scores(query: str, ids: Sequence[str]) -> Tuple[Dict[str, float], bool]:
    """(scores, available). ``available`` False = the lane is simply absent."""
    store = vector_store()
    if not store or not query.strip() or not ids:
        return {}, bool(store)
    try:
        hits = store.search(query, k=max(8, min(64, len(ids) * 2))) or []
    except Exception as exc:  # noqa: BLE001 - a sick vector store is a degradation
        logger.debug("memory engine: semantic lane failed (%s); lexical only", exc)
        return {}, False
    wanted = set(ids)
    scores: Dict[str, float] = {}
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        mid = str(hit.get("memory_id") or "")
        if mid not in wanted:
            continue
        try:
            score = float(hit.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        scores[mid] = max(scores.get(mid, 0.0), max(0.0, min(1.0, score)))
    return scores, True


def _query_fields(items, query, lexical, semantic, degraded, semantic_enabled):
    """Pure relevance fields, shared by legacy and strict retrieval."""
    w_lex = W_LEXICAL_DEGRADED if (degraded or not semantic_enabled) else W_LEXICAL
    w_sem = 0.0 if (degraded or not semantic_enabled) else W_SEMANTIC
    query_keys = graph_keys(query, include_path_basenames=False)
    # Rare-term lane (OBJ-51): identifiers read verbatim from the raw text,
    # because ``tokenize`` keeps ``(foo_bar.py:42)`` or ``error=0x80070005``
    # glued to its punctuation and so BM25 never sees them as the query's
    # token. Empty for a query without identifiers: nothing below changes.
    try:
        exact_norm = two_tier_search.exact_lane(
            query, [(item['id'], item.get('text')) for item in items])['normalised']
    except Exception as exc:  # noqa: BLE001 - an extra lane must never cost the recall
        logger.debug("memory engine: rare-term lane failed (%s); other lanes only", exc)
        exact_norm = {}
    out = []
    for item in items:
        lex = lexical.get(item['id'], 0.0)
        sem = semantic.get(item['id'], 0.0)
        graph = len(query_keys & _item_graph_keys(item)) / len(query_keys) if query_keys else 0.0
        relevance = w_lex * lex + w_sem * sem + W_GRAPH * graph
        relevance += W_EXACT * exact_norm.get(item['id'], 0.0)
        if relevance <= 0:
            continue
        fields = {'relevance': round(relevance, 6), 'lexical': round(lex, 6),
            'semantic': round(sem, 6), 'graph': round(graph, 6), 'degraded': degraded,
            '_unrounded_relevance': relevance}
        if exact_norm:
            # Present only when the lane ran, so rows for ordinary prose
            # queries keep exactly the fields they always had.
            fields['exact'] = round(exact_norm.get(item['id'], 0.0), 6)
        out.append((item, fields))
    return out


_CONTENT_WORD = re.compile(r"\b[^\W\d_]{4,}\b")
# Overlap is intentional. Keep an optional short connector as part of the
# phrase, so "valley of flowers" and "valley with flowers" cannot join.
_PHRASE = re.compile(r"(?=\b([^\W\d_]{4,})\s+(?:([^\W\d_]{1,3})\s+)?([^\W\d_]{4,})\b)")


def _phrase_chain(rows, query):
    """Find a unique pair of supporting hits for the highest ranked fact.

    The first hit must match a query phrase. A second hit connects it to
    a third hit covering another query word via two different phrases
    absent from the query. Only inspect the existing, filtered shortlist.
    """
    if len(rows) < 3 or rows[0]['score'] == rows[1]['score'] or len(query) > 512:
        return ()
    first = rows[0]
    if first['level'] == 'procedural' or not first['lexical']:
        return ()
    text = query.casefold()
    terms = set(_CONTENT_WORD.findall(text))
    if len(terms) < 3 or graph_keys(query) or two_tier_search.rare_terms(query, plain=False):
        return ()
    anchor = first['text'].casefold()
    subject = set(_PHRASE.findall(text)).intersection(_PHRASE.findall(anchor))
    if not subject:
        return ()
    # Allow a longer form of a word in the question, but never a short
    # prefix or a substring inside another word.
    anchor_words = _CONTENT_WORD.findall(anchor)
    missing = tuple(t for t in terms if len(t) >= 5 and not any(
        word.startswith(t) for word in anchor_words))
    if not missing:
        return ()
    phrases = {}
    ends = set()
    for i, row in enumerate(rows[:32]):
        if (row['status'] != 'active' or row['sensitivity'] != 'normal'
                or row['open_conflict'] or row['suppressed'] or row['harmful_count']
                or row['effective_score'] <= SCORE_FLOOR
                or any(row[key] != first[key] for key in ('owner', 'project', 'scope', 'level'))):
            continue
        body = row['text'].casefold()
        pairs = _PHRASE.findall(body)
        phrases[i] = {p for p in pairs if p[0] not in terms and p[2] not in terms}
        if any(word.startswith(missing) for word in _CONTENT_WORD.findall(body)):
            if subject.intersection(pairs):
                return ()  # a direct hit covers both clues
            ends.add(i)
    if not phrases.get(0):
        return ()
    found = ()
    for mid, middle in phrases.items():
        if mid == 0 or mid in ends:
            continue
        left = middle & phrases[0]
        if not left:
            continue
        for end in ends:
            if phrases[end] & phrases[0]:
                continue  # already directly connected
            right = middle & phrases[end]
            if any({a[0], a[2]}.isdisjoint((b[0], b[2])) for a in left for b in right):
                if found:
                    return ()  # competing explanations: keep the original ranking
                found = (rows[mid], rows[end])
    return found


def _rank_projections(rows, k, query=""):
    """Direct scores use unrounded relevance before bounded phrase linking."""
    for row in rows:
        relevance = row.pop('_unrounded_relevance')
        row['score'] = round(relevance * max(row['effective_score'], SCORE_FLOOR), 6)
    rows.sort(key=lambda row: (-row['score'], row['id']))
    support = _phrase_chain(rows, str(query or ""))
    if support:
        # A complete chain supplies the anchor's relevance, never its trust
        # or freshness. Cap the score one rounding unit below the direct hit.
        first = rows[0]
        for row in support:
            weight = row['effective_score']
            relevance = min(first['relevance'], (first['score'] - 0.000001) / weight)
            if relevance > row['relevance']:
                row['phrase_link'] = round(relevance - row['relevance'], 6)
                row['relevance'] = round(relevance, 6)
                row['score'] = round(relevance * weight, 6)
        rows.sort(key=lambda row: (-row['score'], row['id']))
    return rows[:max(1, min(100, int(k or 8)))]


def _installed_semantic_store():
    from src.memory_vector import MemoryVectorStore
    store = _vector_state.get('store')
    if not _vector_state.get('tried') or not isinstance(store, MemoryVectorStore) or not store.healthy:
        raise MemoryEngineError('strict query requires an installed healthy memory vector store')
    return store


def _context_semantic_scores(query, ids, expected_store, expected_identity):
    from src.embedding_runtime_identity import vector_identity
    store = _installed_semantic_store()
    before = vector_identity(store)
    if store is not expected_store or before != expected_identity:
        raise MemoryEngineError('memory vector runtime changed before strict query')
    hits = store.search(query, k=max(8, min(64, len(ids) * 2)), strict=True)
    if _installed_semantic_store() is not store or vector_identity(store) != before:
        raise MemoryEngineError('memory vector runtime changed during strict query')
    if not isinstance(hits, list):
        raise MemoryEngineError('malformed strict memory vector result')
    wanted = set(ids)
    scores = {}
    for hit in hits:
        if not isinstance(hit, dict) or not isinstance(hit.get('memory_id'), str):
            raise MemoryEngineError('malformed strict memory vector identity')
        score = hit.get('score')
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            raise MemoryEngineError('malformed strict memory vector score')
        mid = hit['memory_id']
        if mid in wanted:
            scores[mid] = max(scores.get(mid, 0.0), max(0.0, min(1.0, score)))
    return scores


def context_search(query: str, owner: str, project: str, k: int = 8, *,
                   now: Optional[datetime] = None, as_of: Optional[datetime] = None,
                   levels: Optional[Sequence[str]] = None,
                   statuses: Sequence[str] = ('active', 'anti_pattern'),
                   semantic_enabled: bool = True) -> List[Dict[str, Any]]:
    """Strict read-only hybrid query; no lazy construction or legacy fallback.

    SQLite rows/conflicts share a snapshot. Chroma is an independently queried,
    already installed runtime, guarded by field/reference identity; there is no
    atomic transaction across stores or universal configuration epoch here.
    SQLite may create its operational WAL/SHM sidecars as in context_snapshot.
    """
    from pathlib import Path
    if not isinstance(query, str) or not query.strip():
        raise ValueError('strict memory query requires a nonempty string')
    if isinstance(k, bool) or not isinstance(k, int) or k <= 0:
        raise ValueError('strict memory query requires a positive integer limit')
    path = str(Path(db_path()).absolute())
    instant = now or _utcnow()
    semantic_store = semantic_identity = None
    if semantic_enabled:
        # Capture before the SQL snapshot without invoking the lazy getter.
        # An unavailable identity remains unknown for nonempty SQL scopes,
        # while actual SQL absence still requires no semantic provider.
        from src.embedding_runtime_identity import vector_identity
        try:
            semantic_store = _installed_semantic_store()
            semantic_identity = vector_identity(semantic_store)
        except Exception:
            pass
    pairs = context_snapshot(owner, project, tuple(statuses), now=instant, include_items=True)
    if str(Path(db_path()).absolute()) != path:
        raise MemoryEngineError('memory database path changed during strict snapshot')
    validity = as_of if as_of is not None else instant
    wanted_levels = {str(level) for level in levels} if levels else None
    pairs = [(item, projection) for item, projection in pairs
             if is_valid_now(item, validity) and item.get('sensitivity') != 'secret'
             and (wanted_levels is None or item.get('level') in wanted_levels)]
    if not pairs:
        return []  # Actual SQL absence needs no semantic query, as in legacy.
    items = [item for item, _ in pairs]
    lexical = bm25_scores(query, [(item['id'], item['text']) for item in items])
    semantic = _context_semantic_scores(query, [item['id'] for item in items],
                                       semantic_store, semantic_identity) if semantic_enabled else {}
    if str(Path(db_path()).absolute()) != path:
        raise MemoryEngineError('memory database path changed during strict query')
    projections = {item['id']: projection for item, projection in pairs}
    rows = [dict(projections[item['id']], **fields) for item, fields in
            _query_fields(items, query, lexical, semantic, False, semantic_enabled)]
    return _rank_projections(rows, k, query)


def search(
    query: Any,
    owner: Optional[str] = None,
    project: Optional[str] = None,
    k: int = 8,
    *,
    now: Optional[datetime] = None,
    as_of: Optional[datetime] = None,
    levels: Optional[Sequence[str]] = None,
    statuses: Sequence[str] = ("active", "anti_pattern"),
    touch_hits: bool = True,
    semantic_enabled: bool = True,
) -> List[Dict[str, Any]]:
    """Hybrid retrieval: lexical 0.45 + semantic 0.45 + evidence graph 0.10,
    multiplied by the item's own ``max(effective_score, 0.05)``.

    A query that names identifiers (``ERR_CONN_RESET``, ``0x80070005``,
    ``foo_bar.py``, ``useEffect``, a commit hash) gains a fourth, rare-term
    lane worth up to ``W_EXACT`` for the items that contain them verbatim; the
    row then also carries ``exact``. A query without identifiers is scored as
    before.

    For prose, a unique chain of two phrases can raise two supporting hits
    below the direct answer. Their additive relevance is in ``phrase_link``.
    No other facts or scopes are fetched.

    With no vector store the lexical lane is renormalised to 0.90 and every
    row carries ``degraded: True`` — the caller can SEE the lane is missing
    instead of silently getting worse answers.

    ``semantic_enabled=False`` skips the semantic getter entirely and gives
    lexical the same 0.90 weight. This is a policy choice, so it is not marked
    degraded; the default preserves the existing provider-failure behavior.

    MEM-TEMPORAL: ``now`` is the CLOCK (it drives scoring/decay and defaults
    to the real time); ``as_of`` is the separate, optional instant the
    validity-window filter is evaluated at, so a caller can ask "what did
    this owner's memory say as of last March" — filtered to the items valid
    THEN — while still scoring/ranking with today's decay. ``as_of`` defaults
    to ``now`` when not given, which is exactly today's behaviour.
    """
    now = now or _utcnow()
    validity_instant = as_of if as_of is not None else now
    items = scoped_items(owner, project, statuses)
    # MEM-01 vigencia: an item outside its validity window is not recalled —
    # this is what keeps a refuted hypothesis from coming back as a fact
    # (list_items/the dashboard still shows it; this is the recall path).
    items = [item for item in items if is_valid_now(item, validity_instant)]
    # MEM-01: a "secret" item (a credential or token-shaped fact) is never
    # surfaced through retrieval — it stays visible in list_items()/the
    # dashboard (the human who owns it can still see and delete it), but it
    # never reaches a model prompt through search() or pack_detail() below.
    items = [item for item in items if item.get("sensitivity") != "secret"]
    if levels:
        wanted_levels = {str(level) for level in levels}
        items = [item for item in items if item.get("level") in wanted_levels]
    if not items:
        return []
    ids = [item["id"] for item in items]
    lexical = bm25_scores(str(query or ""), [(item["id"], item["text"]) for item in items])
    if semantic_enabled:
        semantic, semantic_available = _semantic_scores(str(query or ""), ids)
        degraded = not semantic_available
    else:
        # A policy-disabled lane is not an unavailable provider. Do not even
        # resolve the lazy vector store: doing so can initialize embeddings.
        semantic = {}
        degraded = False
    scored: List[Dict[str, Any]] = []
    for item, fields in _query_fields(items, query, lexical, semantic, degraded, semantic_enabled):
        row = public_item(item, now)
        row.update(fields)
        scored.append(row)
    hits = _rank_projections(scored, k, query)
    if touch_hits and hits:
        with contextlib.suppress(Exception):
            touch([row["id"] for row in hits], now)
    return hits


# ---------------------------------------------------------------------------
# pack() — the deterministic context block
# ---------------------------------------------------------------------------


def _pack_line(item: Dict[str, Any]) -> str:
    """``- [id8] text (maturity)``. Anti-pattern text already reads
    ``AVOID: ...`` because inversion rewrote it, so nothing special here."""
    return f"- [{str(item.get('id') or '')[:8]}] {item.get('text') or ''} ({item.get('maturity')})"


def _truncate_at_sentence(text: str, limit: int) -> str:
    """Job B: cut `text` to at most `limit` chars, backing up to the last
    sentence boundary so the ONE fallback truncation this module ever does
    never ends mid-word. A hard cut with an ellipsis only when no boundary
    exists within the room available; `""` when there is no room at all."""
    limit = max(0, int(limit))
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    window = text[:limit]
    best = -1
    for mark in (". ", "! ", "? "):
        idx = window.rfind(mark)
        if idx > best:
            best = idx
    if best > 0:
        return window[:best + 1]
    if limit > 1:
        return window[:-1] + "…"
    return window


def _pack_facts(candidates):
    """Fill eight places with distinct facts, without changing search or storage.

    Prefer a pin to an identical unpinned item. Never coalesce two pins,
    different trust classes, distinct scopes or truncated originals. Comparing
    the stored text literally preserves identifiers, numbers and negation.
    """
    chosen, seen = [], set()
    folded = 0
    for row in sorted(candidates, key=lambda r: not r.get("pinned")):
        if row.get("suppressed") or not (row.get("pinned") or row["effective_score"] > 0):
            continue
        key = tuple(row.get(k) for k in ("owner", "project", "level", "trust_class",
                                          "type", "category", "text", "valid_until"))
        if not (row.get("provenance") or {}).get("truncated_from_chars"):
            if key in seen and not row.get("pinned"):
                folded += 1
                continue
            seen.add(key)
        chosen.append(row)
        if len(chosen) == 8:
            break
    chosen.sort(key=lambda r: (not r.get("pinned"), -r["effective_score"]))
    return chosen, folded


def _fact_blocks(rows):
    """Keep distinct facts of one episode together, falling back to an explicit topic."""
    groups = {}
    for row in rows:
        session = row.get("session_id")
        if not session:
            sessions = {e["session_id"] for e in row.get("evidence") or [] if e.get("session_id")}
            if len(sessions) == 1:
                session = next(iter(sessions))
        key = (("session", session) if session else ("topic", row["category"])
               if row.get("category") else ("item", row["id"]))
        group = (row.get("owner"), row.get("project"), bool(row.get("pinned")), key)
        groups.setdefault(group, []).append(row)
    return list(groups.values())


def pack_detail(
    owner: Optional[str] = None,
    project: Optional[str] = None,
    query: Any = "",
    char_budget: int = DEFAULT_PACK_CHARS,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the block AND report which item ids went into it.

    Deterministic: same store + same clock → byte-identical output, which is
    what makes it safe to put in a prompt (KV-cache) and to attribute the
    turn's outcome back to exactly these ids.

    Job B: the result never exceeds ``memory_block_max_chars`` (default
    ``DEFAULT_BLOCK_MAX_CHARS``), regardless of what `char_budget` asks for —
    it is clamped, never merely respected. Items that do not fit are dropped
    WHOLE, in the same priority/maturity order the sections are already built
    in (pinned first, then effective_score, then id); nothing is truncated
    mid-item except the very first item overall, when even that alone would
    not fit — that one gets cut at a sentence boundary
    (`_truncate_at_sentence`) so the block is never simply empty. The receipt
    (`dropped_ids`/`dropped_count`/`cap_chars`/`truncated_item`) records how
    many were dropped and why, the same way `note_injected` already records
    which ids went in.
    """
    now = now or _utcnow()
    hard_cap = block_max_chars()
    budget = max(0, min(int(char_budget or 0), hard_cap))
    if budget <= 0:
        return {"text": "", "ids": [], "items": [], "degraded": False,
               "dropped_ids": [], "dropped_count": 0, "cap_chars": hard_cap,
               "truncated_item": False}

    everything = scoped_items(owner, project, ("active", "anti_pattern"))
    everything = [item for item in everything if is_valid_now(item, now)]
    everything = [item for item in everything if item.get("sensitivity") != "secret"]
    # Job C: a suppressed item never enters a pack, pinned or not — that is
    # what "suppress" means. Filtered here, once, so every section below
    # (rules, anti-patterns, search hits) honours it the same way.
    everything = [item for item in everything if not item.get("suppressed")]
    by_id = {item["id"]: item for item in everything}

    rules = [public_item(item, now) for item in everything
             if item.get("status") == "active" and item.get("level") == "procedural"]
    # A pinned rule is kept regardless of score; an unpinned one still needs
    # effective_score > 0 to earn its place.
    rules = [row for row in rules if row["pinned"] or row["effective_score"] > 0]
    rules.sort(key=lambda row: (0 if row["pinned"] else 1, -row["effective_score"], row["id"]))

    # Anti-patterns are never score-filtered: an inverted rule has a deeply
    # negative score BY CONSTRUCTION (that is why it was inverted), and the
    # warning is the whole point of keeping it.
    antis = [public_item(item, now) for item in everything
             if item.get("status") == "anti_pattern"]
    antis.sort(key=lambda row: (0 if row["pinned"] else 1, -row["effective_score"], row["id"]))

    hits: List[Dict[str, Any]] = []
    folded = 0
    fact_groups = []
    degraded = False
    if str(query or "").strip():
        hits = search(query, owner, project, k=100, now=now,
                      levels=("semantic", "episodic", "working"),
                      statuses=("active",), touch_hits=False)
        hits, folded = _pack_facts(hits)
        degraded = bool(hits and hits[0].get("degraded"))

    sections = (
        (PACK_RULES_HEADER, rules),
        (PACK_MEMORIES_HEADER, hits),
        (PACK_ANTI_HEADER, antis),
    )
    lines: List[str] = []
    ids: List[str] = []
    dropped_ids: List[str] = []
    truncated_item = False
    for header, entries in sections:
        section_start = len(lines)
        id_start = len(ids)
        rendered = {}
        pending_header = True
        for i, row in enumerate(entries):
            extra = ([""] if lines else []) + ([header] if pending_header else [])
            extra.append(_pack_line(row))
            if len("\n".join(lines + extra)) > budget:
                if not ids:
                    # Not even the single highest-priority item fits: the
                    # Job B fallback, once, instead of an empty block.
                    prefix = [header] if pending_header else []
                    overhead = len("\n".join(prefix)) + (1 if prefix else 0)
                    fallback = _truncate_at_sentence(_pack_line(row), budget - overhead)
                    if fallback:
                        lines.extend(prefix + [fallback])
                        rendered[row["id"]] = fallback
                        ids.append(row["id"])
                        truncated_item = True
                        pending_header = False
                        continue
                dropped_ids.extend(r["id"] for r in entries[i:] if r["id"] not in ids)
                break               # this section is full; a shorter one may still fit
            lines.extend(extra)
            rendered[row["id"]] = extra[-1]
            ids.append(row["id"])
            pending_header = False

        if entries is hits and len(ids) > id_start:
            # Decide what fits before grouping. Neighbours in the same episode
            # share a paragraph, but cannot displace a higher-ranked fact.
            blocks = _fact_blocks(hits[:len(ids) - id_start])
            fact_groups = [[row["id"] for row in block] for block in blocks]
            if any(len(block) > 1 for block in blocks):
                ids[id_start:] = [mid for group in fact_groups for mid in group]
                lines[section_start:] = ([""] if section_start else []) + [header]
                for i, block in enumerate(blocks):
                    if i:
                        lines.append("")
                    # The first line may already have been shortened to a sentence.
                    lines.extend(rendered[row["id"]] for row in block)

    if not ids:
        return {"text": "", "ids": [], "items": [], "degraded": degraded,
               "dropped_ids": dropped_ids, "dropped_count": len(dropped_ids),
               "cap_chars": hard_cap, "truncated_item": False}
    return {
        "text": "\n".join(lines),
        "ids": ids,
        "degraded": degraded,
        "items": [by_id[i] for i in ids if i in by_id],
        "fact_groups": fact_groups,
        "folded_count": folded,
        "dropped_ids": dropped_ids,
        "dropped_count": len(dropped_ids),
        "cap_chars": hard_cap,
        "truncated_item": truncated_item,
    }


def pack(
    owner: Optional[str] = None,
    project: Optional[str] = None,
    query: Any = "",
    char_budget: int = DEFAULT_PACK_CHARS,
    *,
    now: Optional[datetime] = None,
) -> str:
    """The exact block the model sees, or ``""``. NEVER raises: this is on
    the chat hot path, and a broken store must cost the block, not the turn."""
    try:
        return pack_detail(owner, project, query, char_budget, now=now)["text"]
    except Exception as exc:  # noqa: BLE001 - hot path
        logger.debug("memory engine: pack failed (%s); no block this turn", exc)
        return ""


# ---------------------------------------------------------------------------
# Job A: a frozen memory snapshot per session
#
# `pack_detail()` above is pure and cheap to call, but calling it on every
# turn still means the memory block's TEXT changes turn to turn as feedback
# and the clock move the ranking — which churns the model's prompt prefix
# (and its KV-cache) for no benefit within one session. `pack_for_session`
# builds the block once per session and hands back the same text for every
# later turn of that same session, the same posture the reference agent
# this project was benchmarked against already takes.
#
# Anything written during the session (a new rule, feedback, a pin/suppress)
# still shows up — in the NEXT session, exactly like that reference
# implementation: the snapshot is invalidated on write (`_invalidate_on_write`,
# called from every mutating function below), when the session is reopened
# (`invalidate_snapshot`, called by the caller that detects the reopen), or
# explicitly. A snapshot is never mistaken for live state: every receipt
# carries `snapshot: True` and `snapshot_taken_at`, an ISO timestamp a turn
# can show next to the block.
# ---------------------------------------------------------------------------

_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOTS: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
SNAPSHOT_MAX_SESSIONS = 512
#: A session with no turn for this long reads as "reopened" rather than
#: "still going" — nothing in this module is told when a tab is closed and
#: reopened, so elapsed time is the signal available. A caller that DOES
#: know the moment of reopening should still call `invalidate_snapshot`
#: explicitly rather than wait for this.
SNAPSHOT_IDLE_TTL_S = 1800.0


def snapshot_enabled() -> bool:
    try:
        from src.settings import get_setting
        return bool(get_setting("memory_snapshot_per_session", True))
    except Exception:  # noqa: BLE001
        return True


def invalidate_snapshot(session_id: Any) -> None:
    """Drop one session's frozen block(s) — call this when that session is
    reopened, so the next turn rebuilds fresh instead of reusing whatever
    was frozen last time this session ran. Cache keys are
    ``f"{session_id}\\x00{query}"`` (one snapshot per query a session has
    asked pack_for_session() with), so this drops every key for the
    session, not just the no-query one."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    prefix = sid + "\x00"
    with _SNAPSHOT_LOCK:
        for key in [k for k in _SNAPSHOTS if k == sid or k.startswith(prefix)]:
            _SNAPSHOTS.pop(key, None)


def invalidate_all_snapshots() -> None:
    """Drop every session's frozen block. Called from every function below
    that writes memory a human or the agent explicitly asked for — a
    written item must be visible somewhere; for a live session it will be
    in the NEXT session (Job A's contract), which starting from an empty
    cache guarantees, at the cost of one rebuild per open session."""
    with _SNAPSHOT_LOCK:
        _SNAPSHOTS.clear()


def _sweep_snapshots() -> None:
    """Caller holds the lock. Same bounded-cache shape as `_sweep_injected`."""
    while len(_SNAPSHOTS) > SNAPSHOT_MAX_SESSIONS:
        _SNAPSHOTS.popitem(last=False)


def pack_for_session(
    session_id: Any,
    owner: Optional[str] = None,
    project: Optional[str] = None,
    query: Any = "",
    char_budget: int = DEFAULT_PACK_CHARS,
    *,
    now: Optional[datetime] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """`pack_detail()`, frozen once per session when Job A's setting is on.

    With no `session_id`, the setting off, or `force_refresh=True` (an
    explicit reopen), this is exactly `pack_detail()` plus
    `snapshot: False`. Otherwise the FIRST call for a given `(session_id,
    query)` builds and caches the block; every later call for the same pair
    returns that cached receipt with `snapshot: True` and the original
    `snapshot_taken_at`, until the cache is invalidated. NEVER raises: same
    hot-path posture as `pack()`.
    """
    sid = str(session_id or "").strip()
    if force_refresh and sid:
        invalidate_snapshot(sid)
    if not sid or not snapshot_enabled():
        try:
            detail = pack_detail(owner, project, query, char_budget, now=now)
        except Exception as exc:  # noqa: BLE001 - hot path
            logger.debug("memory engine: pack_for_session failed (%s); no block", exc)
            detail = {"text": "", "ids": [], "items": [], "degraded": False,
                     "dropped_ids": [], "dropped_count": 0,
                     "cap_chars": block_max_chars(), "truncated_item": False}
        out = dict(detail)
        out["snapshot"] = False
        out["snapshot_taken_at"] = None
        return out

    cache_key = f"{sid}\x00{str(query or '')}"
    now_ts = (now or _utcnow()).timestamp()
    with _SNAPSHOT_LOCK:
        cached = _SNAPSHOTS.get(cache_key)
        if cached is not None:
            age = now_ts - float(cached.get("ts") or 0.0)
            if age > SNAPSHOT_IDLE_TTL_S:
                # Idle long enough to read as a reopen (see
                # SNAPSHOT_IDLE_TTL_S) — rebuild instead of reusing it.
                _SNAPSHOTS.pop(cache_key, None)
                cached = None
            else:
                _SNAPSHOTS.move_to_end(cache_key)
    if cached is not None:
        out = dict(cached["detail"])
        out["snapshot"] = True
        out["snapshot_taken_at"] = cached["taken_at"]
        return out

    try:
        detail = pack_detail(owner, project, query, char_budget, now=now)
    except Exception as exc:  # noqa: BLE001 - hot path
        logger.debug("memory engine: pack_for_session failed (%s); no block", exc)
        detail = {"text": "", "ids": [], "items": [], "degraded": False,
                 "dropped_ids": [], "dropped_count": 0,
                 "cap_chars": block_max_chars(), "truncated_item": False}
    stamp = _iso(now or _utcnow())
    with _SNAPSHOT_LOCK:
        _SNAPSHOTS[cache_key] = {"detail": dict(detail), "taken_at": stamp, "ts": now_ts}
        _SNAPSHOTS.move_to_end(cache_key)
        _sweep_snapshots()
    out = dict(detail)
    out["snapshot"] = True
    out["snapshot_taken_at"] = stamp
    return out


# ---------------------------------------------------------------------------
# The learning loop — which ids went into a turn, and how the turn ended
# ---------------------------------------------------------------------------

INJECTED_TTL_S = 3600.0
INJECTED_MAX_KEYS = 256

_injected_lock = threading.Lock()
_outcome_lock = threading.Lock()
_INJECTED: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()


def _sweep_injected(now_ts: float) -> None:
    """Caller holds the lock. Drop expired keys, then the oldest overflow."""
    for key in [k for k, v in _INJECTED.items()
                if now_ts - float(v.get("ts") or 0) > INJECTED_TTL_S]:
        _INJECTED.pop(key, None)
    while len(_INJECTED) > INJECTED_MAX_KEYS:
        _INJECTED.popitem(last=False)


def note_injected(key: Any, ids: Iterable[str], *, now_ts: Optional[float] = None) -> None:
    """Remember that these item ids were put in front of the model for `key`
    (the session/run id). The bounded receipt survives restart so the caller
    can retry a measured outcome; it never invents or replays a result on its
    own. Never raises."""
    try:
        key = str(key or "").strip()
        ids = [str(i) for i in (ids or []) if i]
        if not key or not ids:
            return
        stamp = float(now_ts if now_ts is not None else time.time())
        with _injected_lock:
            entry = {"ids": ids, "ts": stamp, "event_id": uuid.uuid4().hex}
            # Commit the receipt before exposing it to the outcome hook. Its
            # event id survives a crash after only some feedback was written.
            with _db() as conn:
                conn.execute("INSERT OR REPLACE INTO injected_turns VALUES (?, ?, ?, ?)",
                             (key, entry["event_id"], json.dumps(ids), stamp))
                conn.execute("DELETE FROM injected_turns WHERE ts < ?",
                             (stamp - INJECTED_TTL_S,))
                conn.execute("DELETE FROM injected_turns WHERE key NOT IN "
                             "(SELECT key FROM injected_turns ORDER BY rowid DESC LIMIT ?)",
                             (INJECTED_MAX_KEYS,))
            _INJECTED[key] = entry
            _INJECTED.move_to_end(key)
            _sweep_injected(stamp)
        # Retrieval is not use. Only after the caller confirms that these ids
        # were actually placed in the model's prompt do they earn an access.
        # Doing this in pack_detail inflated every candidate that a later
        # budget/compiler pass dropped and taught the curator a false signal.
        touch(ids, datetime.fromtimestamp(stamp, timezone.utc))
    except Exception as exc:  # noqa: BLE001 - prompt path
        logger.debug("memory engine: note_injected failed: %s", exc)


def peek_injected(key: Any) -> List[str]:
    return list(_injected_snapshot(key).get("ids") or [])


def _injected_snapshot(key: Any) -> Dict[str, Any]:
    with _injected_lock:
        key = str(key or "")
        entry = _INJECTED.get(key)
        if entry is None:
            with _db() as conn:
                row = conn.execute("SELECT * FROM injected_turns WHERE key = ?",
                                   (key,)).fetchone()
                if row and time.time() - row["ts"] > INJECTED_TTL_S:
                    conn.execute("DELETE FROM injected_turns WHERE key = ?", (key,))
                    row = None
            if row:
                entry = {"ids": json.loads(row["ids"]), "ts": row["ts"],
                         "event_id": row["event_id"]}
        return dict(entry or {})


def take_injected(key: Any, *, event_id: Optional[str] = None) -> List[str]:
    """Pop the ids for one turn — an outcome is attributed exactly once."""
    with _injected_lock:
        key = str(key or "")
        with _db() as conn:
            row = conn.execute("SELECT * FROM injected_turns WHERE key = ?",
                               (key,)).fetchone()
            if row and (event_id is None or row["event_id"] == event_id):
                conn.execute("DELETE FROM injected_turns WHERE key = ?", (key,))
            else:
                row = None
        entry = _INJECTED.get(key)
        if entry and (event_id is None or entry.get("event_id") == event_id):
            _INJECTED.pop(key, None)
        return json.loads(row["ids"]) if row else []


def clear_injected() -> None:
    with _injected_lock:
        _INJECTED.clear()
        try:
            with _db() as conn:
                conn.execute("DELETE FROM injected_turns")
        except Exception as exc:  # noqa: BLE001 - unavailable store
            logger.debug("memory engine: clearing durable injections failed: %s", exc)


def outcome_from_harness(summary: Optional[Dict[str, Any]]) -> Optional[str]:
    """Read the turn's verification signal: ``"pass"``, ``"fail"`` or None.

    The project's tests are the strongest signal and win; the auto-reviewer's
    verdict is the fallback. Anything inconclusive, skipped or unparsed
    returns None — an unmeasured turn must never manufacture feedback.
    """
    if not isinstance(summary, dict):
        return None
    tests = summary.get("tests")
    if isinstance(tests, dict) and tests.get("ran") and not tests.get("inconclusive"):
        return "pass" if tests.get("ok") else "fail"
    review = summary.get("review")
    if isinstance(review, dict):
        verdict = str(review.get("verdict") or "")
        if verdict == "ok":
            return "pass"
        if verdict == "issues":
            return "fail"
    return None


def _record_outcome_unlocked(
    key: Any,
    outcome: Any,
    *,
    ref: Optional[str] = None,
    reason: str = "",
    weight: float = 1.0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Attribute one turn's verification result to the rules that were in its
    prompt. Feedback lands on PROCEDURAL items only — those are the rules the
    model was asked to follow, so they are the ones a pass or a fail is
    evidence about. Never raises."""
    result: Dict[str, Any] = {"kind": None, "ids": [], "applied": 0}
    try:
        if outcome in (True, "pass", "passed", "ok", "helpful"):
            kind = "helpful"
        elif outcome in (False, "fail", "failed", "issues", "harmful"):
            kind = "harmful"
        else:
            # No signal is not a neutral signal: record nothing at all.
            take_injected(key)
            return result
        injected = _injected_snapshot(key)
        ids = list(injected.get("ids") or [])
        if not ids:
            return result
        result["kind"] = kind
        applied: List[str] = []
        event_ref = str(ref or key or "")[:MAX_REF_CHARS]
        event_id = str(injected.get("event_id") or "")
        for item_id in ids:
            item = get_item(item_id)
            if not item or item.get("level") != "procedural":
                continue
            # The event is stored with the item.  If an earlier attempt wrote
            # it and failed on a later item, retry only the unfinished work.
            if any(event_id and str(event.get("event_id") or "") == event_id
                   for event in item.get(kind, []) if isinstance(event, dict)):
                continue
            if add_feedback(item_id, kind, reason=reason,
                            ref=event_ref, weight=weight, now=now,
                            event_id=event_id):
                applied.append(item_id)
                result["ids"] = list(applied)
                result["applied"] = len(applied)
        take_injected(key, event_id=event_id)
    except Exception as exc:  # noqa: BLE001 - turn-end hook
        logger.debug("memory engine: record_outcome failed: %s", exc)
    return result


def record_outcome(
    key: Any,
    outcome: Any,
    *,
    ref: Optional[str] = None,
    reason: str = "",
    weight: float = 1.0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply one turn's feedback serially so concurrent retries cannot duplicate it."""
    with _outcome_lock:
        return _record_outcome_unlocked(
            key, outcome, ref=ref, reason=reason, weight=weight, now=now)


# ---------------------------------------------------------------------------
# Settings + the Curator entry point
# ---------------------------------------------------------------------------


def injection_enabled() -> bool:
    try:
        from src.settings import get_setting
        return bool(get_setting("agent_learned_memory", True))
    except Exception:  # noqa: BLE001
        return True


def block_max_chars() -> int:
    """Job B: the hard cap `pack_detail()` clamps every call to, no matter
    what `char_budget` asks for. Never raises; an unreadable setting falls
    back to `DEFAULT_BLOCK_MAX_CHARS`, never to "no cap"."""
    try:
        from src.settings import get_setting
        value = int(get_setting("memory_block_max_chars", DEFAULT_BLOCK_MAX_CHARS))
    except Exception:  # noqa: BLE001
        value = DEFAULT_BLOCK_MAX_CHARS
    return max(1, min(50000, value))


def injection_budget() -> int:
    try:
        from src.settings import get_setting
        value = int(get_setting("agent_learned_memory_chars", DEFAULT_PACK_CHARS))
    except Exception:  # noqa: BLE001
        value = DEFAULT_PACK_CHARS
    return max(0, min(block_max_chars(), value))


def curate(owner: Optional[str] = None, project: Optional[str] = None,
           now: Optional[datetime] = None) -> Dict[str, Any]:
    """Run layer 2 (src/memory_curator.py). Imported lazily so the store
    module never depends on the curator at import time."""
    from src.memory_curator import curate as _curate
    return _curate(owner=owner, project=project, now=now)


def stats(owner: Optional[str] = None, project: Optional[str] = None) -> Dict[str, Any]:
    """Counts for the dashboard header. Never raises."""
    try:
        items = scoped_items(owner, project, STATUSES)
    except Exception:  # noqa: BLE001
        return {"total": 0, "active": 0, "anti_pattern": 0, "deprecated": 0,
                "semantic_lane": False}
    return {
        "total": len(items),
        "active": len([i for i in items if i.get("status") == "active"]),
        "anti_pattern": len([i for i in items if i.get("status") == "anti_pattern"]),
        "deprecated": len([i for i in items if i.get("status") == "deprecated"]),
        "semantic_lane": bool(_vector_state.get("store")),
    }
