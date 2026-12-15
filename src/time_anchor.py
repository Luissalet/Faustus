"""Elapsed time of tool-result timestamps against the task's declared "now".

Tasks that fix the current time in their instructions ("The current time is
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

_NOW_RE = re.compile(
    r"\b(?:current\s+(?:time|date(?:\s+and\s+time)?)|the\s+time\s+now|now)\s+is\s*:?\s*"
    r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{1,2}:\d{2}(?::\d{2})?))?",
    re.IGNORECASE,
)
_STAMP_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?\b")
# A bare date (a flight, a delivery, a due day): judged by calendar day only.
_DATE_RE = re.compile(r"(?<![\d-])(\d{4}-\d{2}-\d{2})(?![\dT:-]|\s\d{1,2}:\d{2})")
_MAX_STAMPS = 8
_MAX_DATES = 12
_SCAN_USER_MESSAGES = 3


def _parse(date: str, clock: Optional[str]) -> Optional[datetime]:
    text = f"{date} {clock or '00:00'}"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def declared_now(messages: Iterable[dict]) -> Optional[datetime]:
    """The current time the task states in its first messages, if any."""
    users = 0
    for message in messages or ():
        if not isinstance(message, dict) or message.get("role") not in ("system", "user"):
            continue
        if message.get("role") == "user":
            users += 1
            if users > _SCAN_USER_MESSAGES:
                break
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        if not isinstance(content, str):
            continue
        m = _NOW_RE.search(content)
        if m:
            parsed = _parse(m.group(1), m.group(2))
            if parsed:
                return parsed
    return None


def _span(seconds: float) -> str:
    seconds = int(abs(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts: List[str] = []
    if days:
        parts.append(f"{days} d")
    if hours or days:
        parts.append(f"{hours} h")
    parts.append(f"{minutes} min")
    return " ".join(parts)


def annotate(text: str, now: Optional[datetime]) -> str:
    """`text` plus one line giving each timestamp's distance from `now` and
    whether each bare date is before, on or after the task's current day."""
    if not now or not isinstance(text, str) or not text:
        return text
    seen: List[str] = []
    notes: List[str] = []
    for m in _STAMP_RE.finditer(text):
        key = f"{m.group(1)} {m.group(2)}"
        if key in seen:
            continue
        seen.append(key)
        stamp = _parse(m.group(1), m.group(2))
        if stamp is None:
            continue
        delta = (now - stamp).total_seconds()
        if delta >= 0:
            window = "within 24 h" if delta < 86400 else "more than 24 h"
            notes.append(f"{key} = {_span(delta)} before now ({window})")
        else:
            notes.append(f"{key} = in {_span(delta)}")
        if len(notes) >= _MAX_STAMPS:
            break
    days: List[str] = []
    today = now.date()
    for m in _DATE_RE.finditer(text):
        key = m.group(1)
        if key in days:
            continue
        day = _parse(key, None)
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
    return text + f"\n[Elapsed time against the task's current time {now:%Y-%m-%d %H:%M}: " + "; ".join(notes) + "]"
