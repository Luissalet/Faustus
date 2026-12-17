"""Show observed time differences without deciding policy thresholds.

Why it exists. Tasks that fix the current time in their instructions ("The current time is
2024-05-15 15:00:00 EST") ask the agent to judge windows such as "booked
within the last 24 hours". Models get that arithmetic wrong: a booking made at
16:03 the day before was called "more than 24 hours ago" on several runs in a
row, even with a rule to compute it. When the conversation declares its
current time, each tool result that carries timestamps gets a short line with
the exact elapsed time of each one, so the agent reads the answer instead of
estimating it.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable, List, Optional

_CLOCK = r"(\d{1,2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)(Z|[+-]\d{2}:?\d{2}|\s+(?:UTC|GMT))?(?![\w:+-]|\.\d)"
_NOW_RE = re.compile(
    r"\b(?:current\s+(?:time|date(?:\s+and\s+time)?)|the\s+time\s+now|now)\s+is\s*:?\s*"
    r"(\d{4}-\d{2}-\d{2})[T ]" + _CLOCK, re.IGNORECASE,
)
_STAMP_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})[T ]" + _CLOCK)
_DATE_RE = re.compile(r"(?<![\d-])(\d{4}-\d{2}-\d{2})(?![\dT:-]|\s\d{1,2}:\d{2})")
_MAX_STAMPS = 8
_MAX_DATES = 12


def _parse(date: str, clock: str = "00:00", zone: Optional[str] = None) -> Optional[datetime]:
    offset = (zone or "").strip().upper()
    if offset in ("UTC", "GMT", "Z"):
        offset = "+00:00"
    try:
        if clock[1] == ":":
            clock = "0" + clock
        return datetime.fromisoformat(f"{date} {clock}{offset}")
    except ValueError:
        return None


def declared_now(messages: Iterable[dict]) -> Optional[datetime]:
    """Use the latest explicit clock. A date alone cannot anchor an elapsed interval."""
    for message in reversed(list(messages or ())):
        if not isinstance(message, dict) or message.get("role") not in ("system", "user"):
            continue
        if message.get("_agent_injected") or message.get("_harness_note"):
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        if not isinstance(content, str):
            continue
        m = _NOW_RE.search(content)
        if m:
            parsed = _parse(*m.groups())
            if parsed:
                return parsed
    return None


def _span(seconds: float) -> str:
    seconds = abs(seconds)
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts: List[str] = []
    if days:
        parts.append(f"{days} d")
    if hours or days:
        parts.append(f"{hours} h")
    parts.append(f"{minutes} min")
    if seconds % 60:
        parts.append(f"{round(seconds % 60, 6):.6f}".rstrip("0").rstrip(".") + " s")
    return " ".join(parts)


def annotate(text: str, now: Optional[datetime]) -> str:
    """`text` plus one line giving each timestamp's distance from `now` and
    whether each bare date is before, on or after the task's current day."""
    if not now or not isinstance(text, str) or not text:
        return text
    seen: List[str] = []
    notes: List[str] = []
    for m in _STAMP_RE.finditer(text):
        stamp = _parse(*m.groups())
        if stamp is None or (stamp.tzinfo is None) != (now.tzinfo is None):
            continue
        key = stamp.isoformat(sep=" ")
        if key in seen:
            continue
        seen.append(key)
        delta = (now - stamp).total_seconds()
        distance = "now" if delta == 0 else f"{_span(delta)} before now" if delta > 0 else f"in {_span(delta)}"
        notes.append(f"{key} = {distance}")
        if len(notes) >= _MAX_STAMPS:
            break
    days: List[str] = []
    today = now.date()
    for m in _DATE_RE.finditer(text):
        key = m.group(1)
        if key in days:
            continue
        day = _parse(key)
        if day is None:
            continue
        days.append(key)
        diff = (day.date() - today).days
        if diff < 0:
            notes.append(f"{key} = past ({-diff} d before today)")
        elif diff == 0:
            notes.append(f"{key} = today")
        else:
            notes.append(f"{key} = future (in {diff} d)")
        if len(days) >= _MAX_DATES:
            break
    if not notes:
        return text
    basis = " (assuming a common local clock)" if now.tzinfo is None else ""
    return text + f"\n[Time relative to {now.isoformat(sep=' ')}{basis}: " + "; ".join(notes) + "]"
