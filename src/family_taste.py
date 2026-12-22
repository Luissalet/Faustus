"""What the person keeps and discards, as the family's Hub has learned it from their decisions (`docs/commons/taste.md` of the Hub).

An app that keeps proposals already hears it from the Hub when Faustus opens one. This module covers what does not go through
an app: the thing a chat has in front (`context_message`), what the night writes in documents and replies (`brief`), and the
decisions taken here, which teach as much as those taken in an app (`tell`).

The lines are few and only about that place; the request wins when it says otherwise. Without a Hub there is nothing to say:
nothing raises, and after a call that nobody answers it is not asked again for a minute.
"""
from __future__ import annotations

import logging
import threading
import time
import urllib.parse
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

ROUTE = "/api/taste"
TIMEOUT_S = 1.5
QUIET_S = 60.0
_quiet_until = 0.0


def _post(what: str, body: Dict[str, Any], timeout: float) -> Optional[Dict[str, Any]]:
    global _quiet_until
    if time.monotonic() < _quiet_until:
        return None
    from src import family_memory
    try:
        status, answer = family_memory.hub_call("POST", f"{ROUTE}/{what}", body, timeout)
    except Exception as exc:  # noqa: BLE001 - never into a turn
        status, answer = None, {"error": str(exc)}
    if status != 200 or not isinstance(answer, dict) or not answer.get("ok"):
        if status in (None, 0, 401, 404, 502, 503):
            _quiet_until = time.monotonic() + QUIET_S
        logger.debug("preferences not read (%s)", status)
        return None
    return answer


def brief(uri: str, *, proposal: str = "", timeout: float = TIMEOUT_S) -> str:
    """The lines to read before changing `uri`, or an empty text."""
    answer = _post("brief", {"uri": uri, "proposal": proposal}, timeout) if uri else None
    return str((answer or {}).get("text") or "")


def in_front(context: Optional[Mapping[str, Any]]) -> str:
    """The address of the thing an app's panel has open."""
    from src import family_memory
    app = str(((context or {}).get("origin") or {}).get("app_id") or "")
    for thing in (context or {}).get("active_objects") or []:
        if not isinstance(thing, Mapping):
            continue
        uri = str(thing.get("uri") or "")
        if not uri and app and thing.get("type") and thing.get("id"):
            uri = f"hoard://{app}/{urllib.parse.quote(str(thing['type']), safe='')}/{urllib.parse.quote(str(thing['id']), safe='')}"
        if family_memory.valid_uri(uri):
            return uri
    return ""


def context_message(context: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """For a turn with an app's thing in front: a short system message, or None."""
    text = brief(in_front(context))
    return {"role": "system", "content": text, "metadata": {"family_taste": True}} if text else None


def tell(group: str, cases: Iterable[Mapping[str, Any]], *, title: str = "") -> None:
    """Send decisions taken in Faustus, in the background. The same `group` again replaces them; with none they are forgotten."""
    body = {"app": "faustus", "proposal": group, "title": title, "agent": "faustus", "cases": [dict(c) for c in cases]}
    threading.Thread(target=_post, args=("cases", body, 8.0), name="family-taste", daemon=True).start()


def piece_uri(piece: Mapping[str, Any]) -> str:
    """The address of what the night wrote outside the apps: its document, or the piece itself."""
    ref, form = piece.get("ref") or {}, str((piece.get("brief") or {}).get("form") or piece.get("kind") or "document")
    kind = "document" if ref.get("document_id") else form
    return f"hoard://faustus/{kind}/{urllib.parse.quote(str(ref.get('document_id') or piece.get('id') or ''), safe='')}"


def piece_cases(piece: Mapping[str, Any], *, kept: bool, only: Optional[List[int]] = None, why: str = "", parts: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    """The decision on a piece of the night: one case for each of its changes, or for each section (`parts`: heading and text) of
    a piece written whole."""
    uri, now = piece_uri(piece), time.time()
    edits = piece.get("edits") or []
    if not edits:
        return [{"id": n, "uri": uri, "path": "text", "before": None, "after": str(body)[:6000], "label": str(head), "why": why, "at": now,
                 "verdict": "kept" if kept and (only is None or n in only) else "discarded"} for n, (head, body) in enumerate(parts, 1) if str(body).strip()]
    return [{"id": c.get("n"), "uri": uri, "path": "text", "before": c.get("before") or "", "after": c.get("after") or "", "anchor": {"quote": c.get("before") or ""},
             "label": str(c.get("where") or ""), "reason": str(c.get("why") or ""), "why": why, "at": now,
             "verdict": "kept" if kept and (only is None or c.get("n") in only) else "discarded"} for c in edits]
