"""Where a conversation was left, kept by the Hub (its ``/api/places``).

Studio tells here what was last asked in a conversation, what was left without sending and for how long it was open, and
asks where it was left when it is opened again days later: what was beside it and what others changed since. The Hub ties
the conversation to the things that were open at the same time, so opening one of them offers this conversation too.

Studio never calls the Hub: these are the relay behind ``/api/family/places`` (routes/hoard_hub_routes.py). Without a Hub
nothing is kept and nothing waits: every function here answers and never raises.
"""
from __future__ import annotations

import urllib.parse
from typing import Any, Dict

from src import family_memory

KEEP = ("title", "start", "end", "spent_s", "did", "left", "view")
ANSWER = ("uri", "title", "days", "last", "left", "since", "beside", "matter")


def chat_uri(session_id: str) -> str:
    return "hoard://faustus/chat/" + urllib.parse.quote(str(session_id), safe="")


def _call(method: str, path: str, body: Any = None, timeout: float = 3.0) -> Dict[str, Any]:
    try:
        status, data = family_memory.hub_call(method, path, body, timeout)
    except Exception:  # noqa: BLE001 - the conversation goes on without it
        return {"ok": False, "error": "hub unreachable"}
    if status is None:
        return {"ok": False, "error": "hub unreachable"}
    return data if status == 200 and isinstance(data, dict) else {"ok": False, "error": f"hub answered {status}"}


def where(session_id: str) -> Dict[str, Any]:
    """``{ok, uri, title, days, last, left, since, beside, matter}`` of a conversation; ``ok`` false when nothing is known."""
    found = _call("GET", "/api/places?uri=" + urllib.parse.quote(chat_uri(session_id), safe=""), None, 2.0)
    if not found.get("ok") or not found.get("last"):
        return {"ok": False, "error": found.get("error") or "unknown"}
    return {"ok": True, **{key: found.get(key) for key in ANSWER}}


def left(session_id: str, told: Dict[str, Any]) -> Dict[str, Any]:
    return _call("POST", "/api/places", {"uri": chat_uri(session_id), **{key: told[key] for key in KEEP if told.get(key) is not None}}, 4.0)


def reopen(session_id: str, only: list[str]) -> Dict[str, Any]:
    """Open what was beside the conversation (``only``: those addresses), each in its app, started if it is stopped."""
    return _call("POST", "/api/places/open", {"uri": chat_uri(session_id), "only": [str(uri)[:600] for uri in only[:12]]}, 60.0)
