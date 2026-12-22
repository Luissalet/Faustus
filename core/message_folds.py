"""Rows a summary stands for: kept in the chat, left out of the prompt.

Compacting a conversation used to delete the messages it summarized. They now
stay where they were, each one marked with the summary that covers it, and only
what is sent to the model changes. Screen, search, export, fork, undo and the
backups read the same rows as before.

The mark lives in the message's own metadata, so there is no column to add and
no migration to run on a large database:

- the summary row carries ``fold_id``;
- each covered row carries ``folded_into`` with that id.

A row is out of the prompt only while its summary is in the list being read.
Cut the chat before the summary (undo, edit, fork, a side thread anchored
earlier) and the originals are read again, with nothing to repair.

``source`` is also set to ``"slash"`` on covered rows, the value every build
already keeps away from the model, and the real one is kept in
``folded_source``. It is what makes it safe to go back to a build that does not
know these marks: that build shows the rows, does not send them, and so never
picks them for a compaction of its own.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

FOLD_ID = "fold_id"
FOLDED_INTO = "folded_into"
FOLDED_SOURCE = "folded_source"
UNSENT_SOURCE = "slash"


def metadata_of(row: Any) -> Dict[str, Any]:
    """The metadata of a chat message object, a dict or a raw database row."""
    if isinstance(row, dict):
        meta = row.get("metadata")
    elif hasattr(row, "meta_data"):
        # A database row: its `.metadata` is the table registry, not the message's.
        meta = row.meta_data
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = None
    else:
        meta = getattr(row, "metadata", None)
    return meta if isinstance(meta, dict) else {}


def folded_rows(rows: Iterable[Any]) -> Set[int]:
    """Positions of the rows whose summary is also in `rows`."""
    metas = [metadata_of(row) for row in rows]
    present = {str(meta[FOLD_ID]) for meta in metas if meta.get(FOLD_ID)}
    if not present:
        return set()
    return {i for i, meta in enumerate(metas) if str(meta.get(FOLDED_INTO) or "") in present}


def unsent_rows(rows: Sequence[Any]) -> Set[int]:
    """Positions of the rows the model does not read: covered by a summary,
    command chatter, or the empty record of a turn that never answered."""
    folded = folded_rows(rows)
    out = set(folded)
    for i, row in enumerate(rows):
        if i in folded:
            continue
        meta = metadata_of(row)
        source = meta.get(FOLDED_SOURCE) if meta.get(FOLDED_INTO) else meta.get("source")
        if source == UNSENT_SOURCE or meta.get("empty_answer"):
            out.add(i)
    return out


def folded_metadata(meta: Optional[Dict[str, Any]], fold_id: str) -> Dict[str, Any]:
    """A copy of `meta` marked as covered by the summary `fold_id`."""
    out = open_metadata(meta)
    if out.get("source") is not None:
        out[FOLDED_SOURCE] = out["source"]
    out[FOLDED_INTO] = fold_id
    out["source"] = UNSENT_SOURCE
    return out


def open_metadata(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A copy of `meta` as it was before any summary covered the row."""
    out = dict(meta or {})
    if out.pop(FOLDED_INTO, None) is None:
        return out
    source = out.pop(FOLDED_SOURCE, None)
    out.pop("source", None)
    if source is not None:
        out["source"] = source
    return out


def copied_metadata(rows: Sequence[Any]) -> List[Optional[Dict[str, Any]]]:
    """Metadata for a copy of `rows` in another chat. A row whose summary is
    not copied along goes back to being an ordinary message."""
    folded = folded_rows(rows)
    out: List[Optional[Dict[str, Any]]] = []
    for i, row in enumerate(rows):
        raw = row.get("metadata") if isinstance(row, dict) else getattr(row, "metadata", None)
        if not isinstance(raw, dict):
            out.append(None)
        else:
            out.append(dict(raw) if i in folded else open_metadata(raw))
    return out


def fold_in_place(history: List[Any], positions: Sequence[int], summary: Any, fold_id: str) -> int:
    """Mark the messages at `positions` and put `summary` right after the last
    one. Returns the summary's position."""
    for i in positions:
        history[i].metadata = folded_metadata(history[i].metadata, fold_id)
    at = max(positions) + 1
    history.insert(at, summary)
    return at
