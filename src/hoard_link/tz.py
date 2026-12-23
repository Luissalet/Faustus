"""Time zones that work the same on every machine of the family.

``zoneinfo`` needs a database that Windows does not have; without it ``ZoneInfo("Europe/Madrid")`` fails. :func:`zone` uses
it when it is there and otherwise the rules in ``_data/zones.json`` (one per zone, the ones in force today: good for any
date an agenda shows, not for history). The same rules write the ``VTIMEZONE`` blocks of a calendar.

* :func:`zone` ``("Europe/Madrid")`` → a ``tzinfo`` or None; :func:`zone_name` cleans a name (IANA, the Windows name of a
  calendar such as ``Romance Standard Time``, ``/freeassociation.sourceforge.net/Europe/Madrid``).
* :func:`local_zone` the name of this machine's zone. :func:`place_zone` ``("Nueva York")`` the zone of a well-known place.
* :func:`to_zone`, :func:`localize`: wall time in one zone ↔ in another. A wall time the clocks skip is moved ahead, as
  RFC 5545 asks.
* :func:`vtimezone` the block of a zone; :func:`zone_from_vtimezone` a ``tzinfo`` for a block with a private name.

Standard library only.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import Any, Optional

from .text import fold

__all__ = ["zone", "zone_name", "local_zone", "place_zone", "to_zone", "localize", "vtimezone", "zone_from_vtimezone", "offset_label", "RuleZone"]

ZERO = timedelta(0)


@lru_cache(maxsize=1)
def _table() -> dict[str, Any]:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "_data", "zones.json"), encoding="utf-8") as fh:
        raw = json.load(fh)
    rules = {name: rule for rule, names in raw["rules"].items() for name in names.split()}
    return {"rules": rules, "folded": {n.lower(): n for n in rules}, "windows": {k.lower(): v for k, v in raw["windows"].items()}}


# ---------------------------------------------------------------------------------------------- POSIX rules
_RULE = re.compile(r"^(<[^>]+>|[A-Za-z]+)([+-]?[0-9:]+)(?:(<[^>]+>|[A-Za-z]+)([+-]?[0-9:]+)?(?:,(M[^,]+|J?[0-9]+(?:/[^,]+)?),(.+))?)?$")


def _seconds(text: str) -> int:
    sign = -1 if text.startswith("-") else 1
    parts = [int(x) for x in text.lstrip("+-").split(":")]
    return sign * (parts[0] * 3600 + (parts[1] if len(parts) > 1 else 0) * 60 + (parts[2] if len(parts) > 2 else 0))


class RuleZone(tzinfo):
    """A zone made of its current rule, written as POSIX does: ``CET-1CEST,M3.5.0,M10.5.0/3``."""

    def __init__(self, rule: str, name: str = ""):
        m = _RULE.match(rule)
        if not m:
            raise ValueError(f"not a time zone rule: {rule!r}")
        self.rule, self.key = rule, name or rule
        self.std_name, self.std = m.group(1).strip("<>"), timedelta(seconds=-_seconds(m.group(2)))
        self.dst_name = (m.group(3) or "").strip("<>")
        self.dst_off = timedelta(seconds=-_seconds(m.group(4))) if m.group(4) else self.std + timedelta(hours=1)
        self.begins, self.ends = m.group(5) or "", m.group(6) or ""
        if not self.begins:
            self.dst_name = ""

    def __repr__(self) -> str:
        return f"RuleZone({self.key!r})"

    def __reduce__(self) -> Any:
        return RuleZone, (self.rule, self.key)

    @staticmethod
    def _date(spec: str, year: int) -> datetime:
        day, _, clock = spec.partition("/")
        at = timedelta(seconds=_seconds(clock) if clock else 7200)
        if day.startswith("M"):
            month, week, weekday = (int(x) for x in day[1:].split("."))
            first = datetime(year, month, 1)
            found = first + timedelta(days=(weekday - (first.weekday() + 1) % 7) % 7 + 7 * (week - 1))
            while found.month != month:
                found -= timedelta(days=7)
            return found + at
        n = int(day.lstrip("J"))
        found = datetime(year, 1, 1) + timedelta(days=n - 1 if day.startswith("J") else n)
        if day.startswith("J") and n > 59 and (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)):
            found += timedelta(days=1)
        return found + at

    def _changes(self, year: int) -> tuple[datetime, datetime]:
        """When summer time begins (in winter's clock) and ends (in summer's clock)."""
        return self._date(self.begins, year), self._date(self.ends, year)

    def _turns(self, year: int) -> list[tuple[datetime, timedelta, timedelta, bool]]:
        """The two changes of a year in order: ``(when in UTC, offset before, offset after, summer after)``."""
        begins, ends = self._changes(year)
        return sorted([(begins - self.std, self.std, self.dst_off, True), (ends - self.dst_off, self.dst_off, self.std, False)])

    def _is_dst(self, dt: datetime) -> bool:
        if not self.dst_name:
            return False
        wall, turns = dt.replace(tzinfo=None, fold=0), self._turns(dt.year)
        summer = not turns[0][3]
        for when, before, after, then in turns:
            # between the two readings of the change the wall time is skipped or repeated: ``fold`` says which side
            low, high = when + min(before, after), when + max(before, after)
            if wall >= high or (wall >= low and dt.fold == 1):
                summer = then
        return summer

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return self.std if dt is None or not self._is_dst(dt) else self.dst_off

    def dst(self, dt: Optional[datetime]) -> timedelta:
        return ZERO if dt is None else self.utcoffset(dt) - self.std

    def tzname(self, dt: Optional[datetime]) -> str:
        return self.std_name if dt is None or not self._is_dst(dt) else self.dst_name

    def fromutc(self, dt: datetime) -> datetime:
        naive = dt.replace(tzinfo=None)
        if not self.dst_name:
            return (naive + self.std).replace(tzinfo=self)
        turns = self._turns((naive + self.std).year)
        summer, repeated = not turns[0][3], False
        for when, before, after, then in turns:
            if naive >= when:
                summer, repeated = then, naive < when + (before - after)
        return (naive + (self.dst_off if summer else self.std)).replace(tzinfo=self, fold=1 if repeated else 0)


# ---------------------------------------------------------------------------------------------- names
def zone_name(value: Any) -> Optional[str]:
    """The IANA name behind ``value``: itself, a Windows name, or a longer path that ends in one. None when unknown."""
    text = str(value or "").strip().strip('"')
    if not text:
        return None
    if text.upper() in ("UTC", "Z", "GMT", "ETC/UTC", "ETC/GMT", "ZULU"):
        return "UTC"
    table = _table()
    low = text.lower().replace(" ", "_") if "/" in text else text.lower()
    if low in table["folded"]:
        return table["folded"][low]
    if text.lower() in table["windows"]:
        return table["windows"][text.lower()]
    parts = low.strip("/").split("/")
    for n in (3, 2):
        tail = "/".join(parts[-n:])
        if len(parts) >= n and tail in table["folded"]:
            return table["folded"][tail]
    return None


@lru_cache(maxsize=512)
def zone(name: Any) -> Optional[tzinfo]:
    """The ``tzinfo`` of a zone, on any machine. None when the name means nothing."""
    clean = zone_name(name)
    if clean is None:
        return None
    if clean == "UTC":
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(clean)
    except Exception:  # noqa: BLE001 - no database here (Windows)
        return RuleZone(_table()["rules"][clean], clean)


def _windows_zone() -> str:
    try:
        import winreg                                                        # type: ignore[import-not-found,unused-ignore]
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation") as key:   # type: ignore[attr-defined,unused-ignore]
            return str(winreg.QueryValueEx(key, "TimeZoneKeyName")[0]).split("\x00")[0]   # type: ignore[attr-defined,unused-ignore]
    except (ImportError, OSError):
        return ""


def local_zone() -> str:
    """The name of this machine's zone (``TZ``, the system's setting); ``UTC`` when it cannot be told."""
    named = zone_name(os.environ.get("TZ", "").lstrip(":"))
    if named:
        return named
    if os.name == "nt":
        return zone_name(_windows_zone()) or "UTC"
    try:
        with open("/etc/timezone", encoding="utf-8") as fh:
            named = zone_name(fh.read())
    except OSError:
        named = None
    if named:
        return named
    real = os.path.realpath("/etc/localtime")
    return zone_name(real.split("zoneinfo/")[-1]) or "UTC"


#: Places people name that are not the city of their zone, and cities whose Spanish name is not in the database.
_PLACES = {
    "nueva york": "America/New_York", "nyc": "America/New_York", "boston": "America/New_York", "miami": "America/New_York",
    "washington": "America/New_York", "eastern": "America/New_York", "la costa este": "America/New_York", "san francisco": "America/Los_Angeles", "los angeles": "America/Los_Angeles",
    "california": "America/Los_Angeles", "pacific": "America/Los_Angeles", "la costa oeste": "America/Los_Angeles", "seattle": "America/Los_Angeles", "las vegas": "America/Los_Angeles", "texas": "America/Chicago",
    "londres": "Europe/London", "inglaterra": "Europe/London", "reino unido": "Europe/London", "uk": "Europe/London", "edimburgo": "Europe/London",
    "lisboa": "Europe/Lisbon", "oporto": "Europe/Lisbon", "portugal": "Europe/Lisbon", "canarias": "Atlantic/Canary", "tenerife": "Atlantic/Canary",
    "las palmas": "Atlantic/Canary", "madrid": "Europe/Madrid", "espana": "Europe/Madrid", "la peninsula": "Europe/Madrid", "barcelona": "Europe/Madrid", "francia": "Europe/Paris",
    "roma": "Europe/Rome", "milan": "Europe/Rome", "venecia": "Europe/Rome", "florencia": "Europe/Rome", "italia": "Europe/Rome", "berlin": "Europe/Berlin", "munich": "Europe/Berlin", "alemania": "Europe/Berlin",
    "viena": "Europe/Vienna", "praga": "Europe/Prague", "varsovia": "Europe/Warsaw", "cracovia": "Europe/Warsaw", "atenas": "Europe/Athens", "grecia": "Europe/Athens",
    "bruselas": "Europe/Brussels", "copenhague": "Europe/Copenhagen", "estocolmo": "Europe/Stockholm", "ginebra": "Europe/Zurich", "suiza": "Europe/Zurich",
    "moscu": "Europe/Moscow", "estambul": "Europe/Istanbul", "el cairo": "Africa/Cairo", "marrakech": "Africa/Casablanca", "marruecos": "Africa/Casablanca",
    "tokio": "Asia/Tokyo", "japon": "Asia/Tokyo", "japan": "Asia/Tokyo", "kioto": "Asia/Tokyo", "kyoto": "Asia/Tokyo", "osaka": "Asia/Tokyo", "seul": "Asia/Seoul", "corea": "Asia/Seoul",
    "pekin": "Asia/Shanghai", "china": "Asia/Shanghai", "beijing": "Asia/Shanghai", "singapur": "Asia/Singapore", "tailandia": "Asia/Bangkok", "nueva delhi": "Asia/Kolkata", "india": "Asia/Kolkata", "dubai": "Asia/Dubai",
    "ciudad de mexico": "America/Mexico_City", "mexico": "America/Mexico_City", "cancun": "America/Cancun", "buenos aires": "America/Argentina/Buenos_Aires", "argentina": "America/Argentina/Buenos_Aires",
    "santiago de chile": "America/Santiago", "chile": "America/Santiago", "colombia": "America/Bogota", "peru": "America/Lima", "sidney": "Australia/Sydney", "islandia": "Atlantic/Reykjavik", "reikiavik": "Atlantic/Reykjavik", "irlanda": "Europe/Dublin",
    "gmt": "UTC", "utc": "UTC", "cet": "Europe/Madrid", "est": "America/New_York", "pst": "America/Los_Angeles",
}


@lru_cache(maxsize=1)
def _cities() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in _table()["rules"]:
        out.setdefault(name.rsplit("/", 1)[-1].replace("_", " ").lower(), name)
    return out


def place_zone(place: Any) -> Optional[str]:
    """The zone of a well-known city or country, in Spanish or English; None when it is not one."""
    key = re.sub(r"\s+", " ", fold(place)).strip(" .")
    return _PLACES.get(key) or _cities().get(key) or (zone_name(place) if "/" in str(place) else None)


# ---------------------------------------------------------------------------------------------- moving a time
def localize(wall: datetime, name: Any) -> datetime:
    """A wall time as an instant in ``name``. A time the clocks skip (02:30 the night they go forward) is moved ahead."""
    info = name if isinstance(name, tzinfo) else zone(name)
    aware = wall.replace(tzinfo=info or timezone.utc)
    back = aware.astimezone(timezone.utc).astimezone(aware.tzinfo)
    return aware if back.replace(tzinfo=None, fold=0) == wall.replace(tzinfo=None, fold=0) else back


def to_zone(value: datetime, name: Any, *, home: Any = None) -> datetime:
    """An aware moment (or a wall time of ``home``) as seen in ``name``."""
    aware = value if value.tzinfo is not None else localize(value, home or local_zone())
    info = name if isinstance(name, tzinfo) else zone(name)
    return aware.astimezone(info or timezone.utc)


def offset_label(moment: datetime) -> str:
    """``+01:00`` of an aware moment."""
    minutes = int((moment.utcoffset() or ZERO).total_seconds() // 60)
    return f"{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


# ---------------------------------------------------------------------------------------------- VTIMEZONE
def _stamp(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    return f"{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}{abs(minutes) % 60:02d}"


def vtimezone(name: str) -> list[str]:
    """The ``VTIMEZONE`` lines of a zone (its rule of today). Empty for UTC and unknown names."""
    clean = zone_name(name)
    if clean in (None, "UTC"):
        return []
    z = RuleZone(_table()["rules"][clean], clean)
    lines = ["BEGIN:VTIMEZONE", f"TZID:{clean}"]

    def part(kind: str, label: str, before: timedelta, after: timedelta, spec: str) -> None:
        lines.append(f"BEGIN:{kind}")
        if spec:
            at = RuleZone._date(spec, 1970)
            month, week, weekday = (int(x) for x in spec.partition("/")[0][1:].split(".")) if spec.startswith("M") else (0, 0, 0)
            lines.append(f"DTSTART:{at:%Y%m%dT%H%M%S}")
            if month:
                nominal = RuleZone._date(spec.partition("/")[0] + "/0", 1970)
                days = ("SU", "MO", "TU", "WE", "TH", "FR", "SA")
                shift = (at.date() - nominal.date()).days            # «24:00 on Saturday» is Sunday at midnight
                if shift == 0:
                    lines.append(f"RRULE:FREQ=YEARLY;BYMONTH={month};BYDAY={-1 if week == 5 else week}{days[weekday]}")
        else:
            lines.append("DTSTART:19700101T000000")
        lines.extend([f"TZOFFSETFROM:{_stamp(before)}", f"TZOFFSETTO:{_stamp(after)}", f"TZNAME:{label}", f"END:{kind}"])

    if z.dst_name:
        part("DAYLIGHT", z.dst_name, z.std, z.dst_off, z.begins)
        part("STANDARD", z.std_name, z.dst_off, z.std, z.ends)
    else:
        part("STANDARD", z.std_name, z.std, z.std, "")
    return lines + ["END:VTIMEZONE"]


def zone_from_vtimezone(parts: list[dict[str, str]]) -> Optional[tzinfo]:
    """A zone for a ``VTIMEZONE`` whose name says nothing: ``parts`` are its STANDARD and DAYLIGHT blocks as
    ``{"kind", "TZOFFSETTO", "RRULE", "DTSTART"}``. First a known zone with the same rules, else those rules."""
    def spec(p: dict[str, str]) -> str:
        rule = dict(x.split("=", 1) for x in p.get("RRULE", "").split(";") if "=" in x)
        m = re.match(r"([+-]?[0-9]+)([A-Z]{2})$", rule.get("BYDAY", ""))
        hour = re.match(r"[0-9]{8}T([0-9]{2})([0-9]{2})", p.get("DTSTART", ""))
        if not m or not rule.get("BYMONTH", "").isdigit() or not hour:
            return ""
        week = int(m.group(1))
        return f"M{int(rule['BYMONTH'])}.{5 if week < 0 else week}.{('SU', 'MO', 'TU', 'WE', 'TH', 'FR', 'SA').index(m.group(2))}/{int(hour.group(1))}:{hour.group(2)}"

    def posix(text: str) -> str:
        m = re.match(r"([+-])([0-9]{2})([0-9]{2})", text or "")
        return "" if not m else f"{'' if m.group(1) == '-' else '-'}{int(m.group(2))}:{m.group(3)}"
    # an exporter lists every change since 1970: the last block of each kind is the one in force
    last: dict[str, dict[str, str]] = {}
    for p in sorted(parts, key=lambda p: p.get("DTSTART", "")):
        last[p["kind"]] = p
    std, day = last.get("STANDARD"), last.get("DAYLIGHT")
    std = std or day
    if not std or not posix(std.get("TZOFFSETTO", "")):
        return None
    text = f"<STD>{posix(std['TZOFFSETTO'])}"
    if day and day is not std and spec(day) and spec(std):
        text += f"<DST>{posix(day['TZOFFSETTO'])},{spec(day)},{spec(std)}"
    try:
        return RuleZone(text)
    except ValueError:
        return None
