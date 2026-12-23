"""Dates in the languages the family reads: month and weekday names, dates in text with the role they play, years
that the text leaves out, and Spanish or English relative phrases (``"el viernes"``, ``"en 3 días"``).

Standard library only. The Node twin is ``js/hoard-commons/dates.js`` (same names in camelCase; dates travel as
``"YYYY-MM-DD"`` strings there) and both are checked against ``tests/vectors/dates.json``. Durations (``"2h"``,
``"hace 3 días"``) live in :mod:`hoard_link.since`; business days in :mod:`hoard_link.bizdays`.

* :data:`MONTHS` / :data:`WEEKDAYS` — accent-free aliases per language (es, en, fr, pt, it, de), including the
  spellings that used to differ between apps (``sep``, ``sept``, ``set``, ``setiembre``, with or without a trailing
  dot). :func:`month_number` and :func:`weekday_number` look a word up in every language at once.
* :func:`parse_date` — the first date in a text. :func:`find_dates` — every date with its offsets and a *role*
  taken from the label in front of it (``due``, ``issued``, ``expires``, ``delivery``, ``departure``, ``return``,
  ``purchase``, ``renewal``). A date without a year (``"15 sept"``, ``"15/10"``) gets the year that fits the role and
  ``today``: future for deadlines, past for issue dates, nearest otherwise.
* :func:`parse_due` — ``"mañana"``, ``"el viernes"``, ``"en dos semanas"``, ``"fin de mes"``, ``"15 de octubre"``
  relative to ``today``; None when the words do not name one day (unless ``vague=True``).
* :func:`add_months` (clamps to the end of a short month), :func:`days_between`, :func:`iso_day`.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Optional, Union

from .text import fold

__all__ = [
    "MONTHS", "MONTH_NAMES", "WEEKDAYS", "WEEKDAY_NAMES", "ROLES", "DateHit", "month_number", "weekday_number",
    "parse_date", "find_dates", "parse_due", "resolve_year", "add_months", "add_days", "days_between", "iso_day",
    "parse_iso", "next_weekday",
]

DateLike = Union[date, datetime, str]

# ---------------------------------------------------------------------------------------------- names
# accent-free aliases per language, January first; a trailing dot is accepted when parsing ("sept.", "oct.")
MONTHS: dict[str, tuple[tuple[str, ...], ...]] = {
    "es": (("enero", "ene"), ("febrero", "feb"), ("marzo", "mar"), ("abril", "abr"), ("mayo", "may"), ("junio", "jun"),
           ("julio", "jul"), ("agosto", "ago"), ("septiembre", "setiembre", "sept", "sep", "set"), ("octubre", "oct"),
           ("noviembre", "nov"), ("diciembre", "dic")),
    "en": (("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
           ("july", "jul"), ("august", "aug"), ("september", "sept", "sep"), ("october", "oct"), ("november", "nov"),
           ("december", "dec")),
    "fr": (("janvier", "janv"), ("fevrier", "fevr"), ("mars",), ("avril", "avr"), ("mai",), ("juin",), ("juillet", "juil"),
           ("aout",), ("septembre", "sept"), ("octobre",), ("novembre",), ("decembre",)),
    "pt": (("janeiro",), ("fevereiro", "fev"), ("marco",), ("abril",), ("maio",), ("junho",), ("julho",), ("agosto",),
           ("setembro", "set"), ("outubro", "out"), ("novembro",), ("dezembro", "dez")),
    "it": (("gennaio", "gen"), ("febbraio",), ("marzo",), ("aprile",), ("maggio", "mag"), ("giugno", "giu"), ("luglio", "lug"),
           ("agosto",), ("settembre", "set"), ("ottobre", "ott"), ("novembre",), ("dicembre", "dic")),
    "de": (("januar",), ("februar",), ("marz", "mrz"), ("april",), ("mai",), ("juni",), ("juli",), ("august",),
           ("september",), ("oktober", "okt"), ("november",), ("dezember", "dez")),
}
MONTH_NAMES: dict[str, tuple[str, ...]] = {
    "es": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"),
    "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"),
    "fr": ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"),
    "pt": ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"),
    "it": ("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"),
    "de": ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"),
}
# Monday first
WEEKDAYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "es": (("lunes", "lun"), ("martes", "mar"), ("miercoles", "mie"), ("jueves", "jue"), ("viernes", "vie"), ("sabado", "sab"),
           ("domingo", "dom")),
    "en": (("monday", "mon"), ("tuesday", "tue"), ("wednesday", "wed"), ("thursday", "thu"), ("friday", "fri"),
           ("saturday", "sat"), ("sunday", "sun")),
    "fr": (("lundi",), ("mardi",), ("mercredi",), ("jeudi",), ("vendredi",), ("samedi",), ("dimanche",)),
    "pt": (("segunda", "segunda-feira"), ("terca", "terca-feira"), ("quarta", "quarta-feira"), ("quinta", "quinta-feira"),
           ("sexta", "sexta-feira"), ("sabado",), ("domingo",)),
    "it": (("lunedi",), ("martedi",), ("mercoledi",), ("giovedi",), ("venerdi",), ("sabato",), ("domenica",)),
    "de": (("montag",), ("dienstag",), ("mittwoch",), ("donnerstag",), ("freitag",), ("samstag", "sonnabend"), ("sonntag",)),
}
WEEKDAY_NAMES: dict[str, tuple[str, ...]] = {
    "es": ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"),
    "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "fr": ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"),
    "pt": ("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"),
    "it": ("lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"),
    "de": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
}

_MONTH_LOOKUP: dict[str, int] = {}
for _langs in MONTHS.values():
    for _i, _aliases in enumerate(_langs, 1):
        for _a in _aliases:
            _MONTH_LOOKUP[_a] = _i
_WEEKDAY_LOOKUP: dict[str, int] = {}
for _langs in WEEKDAYS.values():
    for _i, _aliases in enumerate(_langs):
        for _a in _aliases:
            _WEEKDAY_LOOKUP[_a] = _i


def month_number(word: Any) -> Optional[int]:
    """1-12 for a month name or abbreviation in any language (``"Sept."``, ``"setiembre"``, ``"März"``), else None."""
    key = fold(word, keep_length=False).strip().rstrip(".") if word is not None else ""
    return _MONTH_LOOKUP.get(key)


def weekday_number(word: Any) -> Optional[int]:
    """0-6 (Monday first) for a weekday name or abbreviation in any language, else None."""
    key = fold(word, keep_length=False).strip().rstrip(".") if word is not None else ""
    return _WEEKDAY_LOOKUP.get(key)


_MONTH_ALT = "|".join(sorted(_MONTH_LOOKUP, key=lambda a: (-len(a), a)))
_WEEKDAY_FULL = "|".join(sorted((a for a in _WEEKDAY_LOOKUP if len(a) >= 5), key=lambda a: (-len(a), a)))

# ---------------------------------------------------------------------------------------------- scanning
_RX_ISO = re.compile(r"(?<![0-9/.-])((?:19|20)[0-9]{2})([-/.])([0-9]{1,2})\2([0-9]{1,2})(?![0-9])")
_RX_NUM = re.compile(r"(?<![0-9/.-])([0-9]{1,2})([/.-])([0-9]{1,2})\2([0-9]{4}|[0-9]{2})(?![0-9]|[./-][0-9])")
_RX_DMY = re.compile(r"(?<![0-9])([0-9]{1,2})(?:st|nd|rd|th|o|º|°)?\.?\s*(?:de\s+|of\s+)?(" + _MONTH_ALT + r")(?![a-z])\.?"
                     r"(?:,?\s*(?:del?\s+|of\s+)?([0-9]{4})(?![0-9]))?")
_RX_MDY = re.compile(r"(?<![a-z0-9])(" + _MONTH_ALT + r")(?![a-z])\.?\s+([0-9]{1,2})(?:st|nd|rd|th)?(?![0-9a-z])"
                     r"(?:,?\s*([0-9]{4})(?![0-9]))?")
_RX_DM = re.compile(r"(?<![0-9/.-])([0-9]{1,2})/([0-9]{1,2})(?![0-9/])")

ROLES = ("due", "expires", "issued", "delivery", "departure", "return", "purchase", "renewal")

_ROLE_SRC: list[tuple[str, str]] = [
    ("due", r"fecha\s+(?:de\s+|limite\s+de\s+)?(?:vencimiento|pago|cargo|cobro|adeudo|domiciliacion)|fecha\s+limite|vencimiento|"
            r"vence(?:\s+el)?|pagar\s+antes\s+del?|pago\s+antes\s+del?|antes\s+del|"
            r"se\s+(?:cargara|cobrara|adeudara|pasara\s+al\s+cobro)(?:\s+(?:en\s+su\s+cuenta\s+)?el)?|"
            r"proximo\s+(?:cobro|cargo|pago|recibo)|siguiente\s+(?:cobro|cargo|pago|recibo)|due\s+date|payment\s+due|due\s+on|"
            r"pay\s+by|next\s+(?:billing(?:\s+date)?|payment|charge)|billing\s+date|(?:pagar|pago|abonar)\s+hasta(?:\s+el)?"),
    ("expires", r"valid[oa]\s+hasta|vigente\s+hasta|fecha\s+de\s+(?:caducidad|expiracion|validez)|caducidad|caduca(?:\s+el)?|"
                r"validez|valid\s+until|valid\s+through|expires?(?:\s+on)?|expiry(?:\s+date)?|expiration(?:\s+date)?|use\s+by|"
                r"best\s+before|consumir\s+preferentemente\s+antes\s+del?|hasta\s+el"),
    ("issued", r"fecha\s+(?:de\s+)?(?:la\s+)?(?:factura|emision|expedicion|edicion|documento|recibo)|fecha\s+factura|"
               r"invoice\s+date|date\s+of\s+issue|issue\s+date|issued(?:\s+on)?|emitid[oa](?:\s+el)?|expedid[oa](?:\s+el)?|fecha|date"),
    ("delivery", r"fecha\s+(?:estimada\s+|prevista\s+)?de\s+entrega|entrega\s+(?:estimada|prevista)|entrega\s+entre|"
                 r"entregad[oa]\s+el|se\s+entregara(?:\s+el)?|llegara(?:\s+el)?|llega(?:\s+el)?|llegada\s+estimada|"
                 r"recibiras(?:\s+el)?|recibelo(?:\s+el)?|delivered(?:\s+on)?|delivery\s+date|(?:estimated|expected)\s+delivery|"
                 r"arrives?(?:\s+on)?|arriving(?:\s+on)?|entrega"),
    ("departure", r"fecha\s+de\s+(?:salida|ida|viaje|inicio)|salida|salimos|sale(?:\s+el)?|departure(?:\s+date)?|departs?(?:\s+on)?|"
                  r"departing|outbound|ida|vuelo|check-?in|despega|embarque|start\s+date"),
    ("return", r"fecha\s+de\s+(?:regreso|vuelta)|regreso|vuelta|return(?:\s+date)?|returns?(?:\s+on)?|inbound|check-?out"),
    ("purchase", r"fecha\s+de\s+(?:la\s+)?(?:compra|venta|pedido|operacion|transaccion)|fecha\s+compra|order\s+date|"
                 r"date\s+of\s+(?:purchase|order)|purchase\s+date|comprad[oa]\s+el|pedido\s+realizado\s+el|pedido\s+del|compra\s+del|"
                 r"ordered\s+on|purchased\s+on"),
    ("renewal", r"proxima\s+renovacion|fecha\s+de\s+renovacion|renovacion|se\s+renovara(?:\s+(?:automaticamente\s+)?el)?|"
                r"renews?(?:\s+(?:automatically\s+)?on)?|renewal\s+date|next\s+renewal|prorroga"),
]
_ROLE_RX = [(role, re.compile(r"(?<![a-z])(?:" + src + r")(?![a-z])")) for role, src in _ROLE_SRC]
_FUTURE_ROLES = {"due", "expires", "delivery", "departure", "return", "renewal"}
_PAST_ROLES = {"issued", "purchase"}
_LABEL_WINDOW = 80
_LABEL_GAP = 24


@dataclass
class DateHit:
    """A date found in text: ``date``, the ``start``/``end`` offsets of its text, the ``role`` of the label in front
    of it (``""`` when there is none) and the matched ``text``."""
    date: date
    start: int
    end: int
    role: str = ""
    text: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"date": self.date.isoformat(), "start": self.start, "end": self.end, "role": self.role, "text": self.text}


# ---------------------------------------------------------------------------------------------- date arithmetic
def parse_iso(value: Any) -> Optional[date]:
    """A ``date`` from a date, a datetime or the first ``YYYY-MM-DD`` of a string; None when there is none."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    m = re.match(r"\s*([0-9]{4})-([0-9]{2})-([0-9]{2})", str(value or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def iso_day(value: Any) -> str:
    """``"YYYY-MM-DD"`` of a date, datetime or ISO string; ``""`` when it is none of them."""
    d = parse_iso(value)
    return d.isoformat() if d else ""


def _back(d: date, like: Any) -> Any:
    return d.isoformat() if isinstance(like, str) else d


def add_days(value: DateLike, days: int) -> Any:
    d = parse_iso(value)
    if d is None:
        raise ValueError(f"not a date: {value!r}")
    return _back(d + timedelta(days=int(days)), value)


def add_months(value: DateLike, months: int) -> Any:
    """The same day number ``months`` later; a month that is too short gives its last day (31 Jan + 1 month =
    28 or 29 Feb). A string in gives a string out."""
    d = parse_iso(value)
    if d is None:
        raise ValueError(f"not a date: {value!r}")
    index = d.year * 12 + (d.month - 1) + int(months)
    year, month0 = divmod(index, 12)
    month = month0 + 1
    return _back(date(year, month, min(d.day, calendar.monthrange(year, month)[1])), value)


def days_between(a: DateLike, b: DateLike) -> Optional[int]:
    """``b - a`` in days (negative when ``b`` is earlier); None when either is not a date."""
    da, db = parse_iso(a), parse_iso(b)
    return None if da is None or db is None else (db - da).days


def next_weekday(value: DateLike, weekday: int, *, strict: bool = True) -> Any:
    """The next date that falls on ``weekday`` (0 = Monday); ``strict`` skips ``value`` itself when it already is one."""
    d = parse_iso(value)
    if d is None:
        raise ValueError(f"not a date: {value!r}")
    ahead = (int(weekday) - d.weekday()) % 7
    if ahead == 0 and strict:
        ahead = 7
    return _back(d + timedelta(days=ahead), value)


def _today(today: Any) -> date:
    d = parse_iso(today) if today is not None else None
    return d if d is not None else date.today()


def _make(y: int, m: int, d: int) -> Optional[date]:
    if not 1900 <= y <= 2100:
        return None
    try:
        return date(y, m, d)
    except ValueError:
        return None


def resolve_year(day: int, month: int, today: Any, prefer: str = "nearest") -> Optional[date]:
    """The date with this ``day`` and ``month`` in the year that fits ``today`` (last, this or next year):

    * ``"future"`` — the soonest one that is not more than 10 days ago (deadlines in mail);
    * ``"past"`` — the latest one that is not more than 45 days ahead (issue and purchase dates);
    * ``"next"`` — the first one on or after ``today``;
    * ``"nearest"`` — the closest to ``today``."""
    t = _today(today)
    cands = [c for c in (_make(y, month, day) for y in (t.year - 1, t.year, t.year + 1)) if c]
    if not cands:
        return None

    def score(c: date) -> int:
        diff = (c - t).days
        if prefer == "future":
            return diff if diff >= -10 else 10000 - diff
        if prefer == "past":
            return -diff if diff <= 45 else 10000 + diff
        if prefer == "next":
            return diff if diff >= 0 else 10000 - diff
        return abs(diff)

    best = cands[0]
    for c in cands[1:]:
        if score(c) < score(best):
            best = c
    return best


# ---------------------------------------------------------------------------------------------- finding dates
def _scan(folded: str, *, dayfirst: bool, loose: bool) -> list[tuple[int, int, Optional[int], int, int]]:
    """``(start, end, year|None, month, day)`` of every date in folded text, overlaps resolved in favour of the
    earlier and longer match."""
    raw: list[tuple[int, int, Optional[int], int, int]] = []
    for m in _RX_ISO.finditer(folded):
        if _make(int(m.group(1)), int(m.group(3)), int(m.group(4))):
            raw.append((m.start(), m.end(), int(m.group(1)), int(m.group(3)), int(m.group(4))))
    for m in _RX_NUM.finditer(folded):
        a, b = int(m.group(1)), int(m.group(3))
        day, month = (a, b) if dayfirst else (b, a)
        if month > 12 and day <= 12:
            day, month = month, day
        year = int(m.group(4))
        year = year + 2000 if len(m.group(4)) == 2 else year
        if _make(year, month, day):
            raw.append((m.start(), m.end(), year, month, day))
    for m in _RX_DMY.finditer(folded):
        month, day = _MONTH_LOOKUP[m.group(2)], int(m.group(1))
        if m.group(3):
            if _make(int(m.group(3)), month, day):
                raw.append((m.start(), m.end(), int(m.group(3)), month, day))
        elif 1 <= day <= 31:
            raw.append((m.start(), m.end(), None, month, day))
    for m in _RX_MDY.finditer(folded):
        month, day = _MONTH_LOOKUP[m.group(1)], int(m.group(2))
        if m.group(3):
            if _make(int(m.group(3)), month, day):
                raw.append((m.start(), m.end(), int(m.group(3)), month, day))
        elif 1 <= day <= 31:
            raw.append((m.start(), m.end(), None, month, day))
    if loose:
        for m in _RX_DM.finditer(folded):
            a, b = int(m.group(1)), int(m.group(2))
            day, month = (a, b) if dayfirst else (b, a)
            if month > 12 and day <= 12:
                day, month = month, day
            if 1 <= month <= 12 and 1 <= day <= 31:
                raw.append((m.start(), m.end(), None, month, day))
    raw.sort(key=lambda r: (r[0], -(r[1] - r[0])))
    out: list[tuple[int, int, Optional[int], int, int]] = []
    for r in raw:
        if out and r[0] < out[-1][1]:
            continue
        out.append(r)
    return out


def _label_role(context: str) -> str:
    best: tuple[int, int, str] = (-1, 0, "")
    for role, rx in _ROLE_RX:
        for m in rx.finditer(context):
            key = (m.end(), m.end() - m.start())
            if key > (best[0], best[1]):
                best = (key[0], key[1], role)
    if best[2] and len(context) - best[0] <= _LABEL_GAP:
        return best[2]
    return ""


def _dayfirst(dayfirst: Optional[bool], lang: str) -> bool:
    if dayfirst is not None:
        return bool(dayfirst)
    return str(lang or "es").lower() not in ("en-us", "us")


def find_dates(text: Any, *, today: Any = None, lang: str = "es", dayfirst: Optional[bool] = True,
               loose: bool = False) -> list[DateHit]:
    """Every date in ``text`` in reading order, with the ``role`` of the label that precedes it on its line.

    Understands ``2026-10-15``, ``15/10/2026`` (also ``-`` and ``.``; two-digit years are 20xx), ``15 de octubre de
    2026``, ``15 oct. 2026``, ``October 15th, 2026``, ``15 sept`` and, with ``loose=True``, ``15/10``. A missing year
    is resolved against ``today`` (default: the real today) as the role asks: future for due/expires/delivery/
    departure/return/renewal, past for issued/purchase, nearest otherwise. ``dayfirst`` decides ``03/04/2026``
    (``None``: month first only for ``lang="en-US"``). Impossible dates are skipped."""
    s = "" if text is None else str(text)
    folded = fold(s)
    t = _today(today)
    first = _dayfirst(dayfirst, lang)
    hits: list[DateHit] = []
    prev_end = 0
    for start, end, year, month, day in _scan(folded, dayfirst=first, loose=loose):
        line_start = folded.rfind("\n", 0, start) + 1
        seg_start = max(line_start, start - _LABEL_WINDOW, prev_end)
        role = _label_role(folded[seg_start:start])
        if year is None:
            prefer = "future" if role in _FUTURE_ROLES else "past" if role in _PAST_ROLES else "nearest"
            resolved = resolve_year(day, month, t, prefer)
        else:
            resolved = _make(year, month, day)
        prev_end = end
        if resolved is None:
            continue
        hits.append(DateHit(resolved, start, end, role, s[start:end]))
    return hits


def parse_date(text: Any, *, today: Any = None, lang: str = "es", dayfirst: Optional[bool] = True,
               prefer: str = "nearest") -> Optional[date]:
    """The first date in ``text`` (see :func:`find_dates` for the forms), or None. A date without a year is placed
    in the year that suits ``prefer`` (``nearest``, ``future``, ``past``, ``next``) and ``today``; ``15/10`` is
    accepted here."""
    s = "" if text is None else str(text)
    folded = fold(s)
    t = _today(today)
    for _start, _end, year, month, day in _scan(folded, dayfirst=_dayfirst(dayfirst, lang), loose=True):
        found = _make(year, month, day) if year is not None else resolve_year(day, month, t, prefer)
        if found:
            return found
    return None


# ---------------------------------------------------------------------------------------------- spoken due dates
_NUMBER_WORDS = {"un": 1, "una": 1, "uno": 1, "a": 1, "an": 1, "one": 1, "dos": 2, "two": 2, "tres": 3, "three": 3,
                 "cuatro": 4, "four": 4, "cinco": 5, "five": 5, "seis": 6, "six": 6, "siete": 7, "seven": 7,
                 "ocho": 8, "eight": 8, "nueve": 9, "nine": 9, "diez": 10, "ten": 10, "quince": 15, "veinte": 20,
                 "treinta": 30}
_RX_MORNING = re.compile(r"\b(?:por|de|en|esta|la|a la)\s+(?:la\s+)?manana\b")
_RX_IN = re.compile(r"\b(?:en|dentro de|in)\s+([0-9]+|[a-z]+)\s+(dias?|days?|semanas?|weeks?|meses|mes|months?)\b")
_RX_WEEKDAY = re.compile(r"\b(" + _WEEKDAY_FULL + r")\b")
_RX_EOM = re.compile(r"\b(?:a\s+)?(?:fin|final|finales)\s+de(?:l)?\s+mes\b|\bend\s+of\s+(?:the\s+)?month\b")
_RX_DAYNUM = re.compile(r"\b(?:el\s+)?dia\s+([0-9]{1,2})\b|\bel\s+([0-9]{1,2})\b(?!\s*(?:de\b|/|-))")
_RX_NEXT_WEEK = re.compile(r"\b(?:la\s+)?semana\s+que\s+viene\b|\b(?:la\s+)?proxima\s+semana\b|\bnext\s+week\b")
_RX_NEXT_MONTH = re.compile(r"\b(?:el\s+)?mes\s+que\s+viene\b|\b(?:el\s+)?proximo\s+mes\b|\bnext\s+month\b")


def parse_due(text: Any, *, today: Any = None, lang: str = "es", vague: bool = False) -> Optional[date]:
    """The day a spoken or written due date names, relative to ``today``; None when it does not name one day.

    Absolute dates first (``2026-10-15``, ``15/10/2026``, ``15/10``, ``15 de octubre``; without a year: the first one on
    or after ``today``), then ``hoy``, ``mañana``, ``pasado mañana``, ``en 3 días``, ``dentro de dos semanas``,
    ``en un mes``, a weekday (``el viernes``, ``próximo lunes``: always after ``today``), ``el día 15`` / ``el 15`` (this
    month, else next), ``fin de mes``. ``"por la mañana"`` is a time of day, not tomorrow. With ``vague=True`` ``la
    semana que viene`` gives the Monday of next week and ``el mes que viene`` the first of next month; by default they
    are None so a caller keeps the words instead of guessing. ``lang`` is accepted for symmetry: Spanish and English
    words are always understood."""
    if text is None or not str(text).strip():
        return None
    t = _today(today)
    words = fold(str(text), keep_length=False).strip()
    found = parse_date(words, today=t, prefer="next", dayfirst=True)
    if found:
        return found
    cleaned = _RX_MORNING.sub(" ", words)
    m = _RX_IN.search(cleaned)
    if m:
        token = m.group(1)
        amount = int(token) if token.isdigit() else _NUMBER_WORDS.get(token)
        if amount is not None and 0 < amount <= 366:
            unit = m.group(2)
            if unit.startswith(("dia", "day")):
                return t + timedelta(days=amount)
            if unit.startswith(("semana", "week")):
                return t + timedelta(weeks=amount)
            return add_months(t, amount)
    if re.search(r"\bpasado manana\b|\bday after tomorrow\b", cleaned):
        return t + timedelta(days=2)
    if re.search(r"\bmanana\b|\btomorrow\b", cleaned):
        return t + timedelta(days=1)
    if re.search(r"\bhoy\b|\btoday\b|\besta noche\b|\btonight\b", cleaned):
        return t
    if vague:
        if _RX_NEXT_WEEK.search(cleaned):
            return next_weekday(t, 0)
        if _RX_NEXT_MONTH.search(cleaned):
            return add_months(t.replace(day=1), 1)
    m = _RX_WEEKDAY.search(cleaned)
    if m:
        return next_weekday(t, _WEEKDAY_LOOKUP[m.group(1)])
    m = _RX_DAYNUM.search(cleaned)
    if m:
        day = int(m.group(1) or m.group(2))
        if 1 <= day <= 31:
            for offset in (0, 1):
                first = add_months(t.replace(day=1), offset)
                cand = _make(first.year, first.month, day)
                if cand and cand >= t:
                    return cand
    if _RX_EOM.search(cleaned):
        return add_months(t.replace(day=1), 1) - timedelta(days=1)
    return None


# ---------------------------------------------------------------------------------------------- a date and time in a phrase
# Python only (the Node twin stops at ``parseDue``): a page asks the Hub, ``POST /api/agenda/parse``.
_N = r"(?:[0-9]{1,3}|un|una|uno|one|an|a|dos|two|tres|three|cuatro|four|cinco|five|seis|six|siete|seven|ocho|eight|nueve|nine|diez|ten|quince|veinte|treinta)"
_WD = "(?:" + "|".join(sorted((a for lang in ("es", "en") for names in WEEKDAYS[lang] for a in names if len(a) >= 5),
                              key=lambda a: (-len(a), a))) + ")s?"
_WD_SHORT = r"(?:lun|mar|mie|jue|vie|sab|dom|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)"
_MES = "(?:" + "|".join(sorted((a for lang in ("es", "en") for names in MONTHS[lang] for a in names), key=lambda a: (-len(a), a))) + ")"
_BYDAY = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_ORD = {"primer": 1, "primero": 1, "first": 1, "1er": 1, "segundo": 2, "second": 2, "2o": 2, "tercer": 3, "tercero": 3, "third": 3,
        "3er": 3, "cuarto": 4, "fourth": 4, "ultimo": -1, "last": -1}
_ORD_ALT = "|".join(sorted(_ORD, key=lambda a: (-len(a), a)))
_FEAST = {"nochebuena": (12, 24), "christmas eve": (12, 24), "navidad": (12, 25), "christmas day": (12, 25), "christmas": (12, 25),
          "nochevieja": (12, 31), "new year's eve": (12, 31), "ano nuevo": (1, 1), "new year's day": (1, 1), "dia de reyes": (1, 6),
          "reyes": (1, 6), "san valentin": (2, 14), "halloween": (10, 31), "san juan": (6, 24)}
#: The hour a part of the day stands for when nobody says one, and the hours it covers.
DAY_PARTS = {"dawn": (6, 4, 7), "morning": (9, 8, 13), "noon": (13, 12, 15), "afternoon": (17, 15, 20), "night": (21, 20, 24)}
_PART_WORDS = (
    ("dawn", r"de madrugada|(?:de|por) la madrugada|al amanecer|at dawn"),
    ("noon", r"al? mediodia|(?:de|por) el mediodia|del mediodia|at noon|noon|midday"),
    ("morning", r"(?:por|de|en) la manana|a primera hora|esta manana|in the morning|this morning|first thing|morning"),
    ("afternoon", r"(?:por|de|en) la tarde|esta tarde|a media tarde|in the afternoon|this afternoon|afternoon"),
    ("night", r"(?:por|de|en) la noche|esta noche|a ultima hora|at night|in the evening|this evening|tonight|evening|night"),
)
_EVENING = re.compile(r"\b(?:cena\w*|cine|concierto|copas|teatro|partido|fiesta|dinner|drinks|movie|concert|party|gig|show)\b")
_EARLY = re.compile(r"\b(?:desayun\w*|vuelo|avion|tren|ferry|bus|autobus|breakfast|flight|train|correr|gimnasio|gym|run)\b")
_HOUR_WORDS = {"una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12,
               "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_CLOCK = (r"([0-9]{1,2})(?:\s*[:.h]\s*([0-5][0-9])(?![0-9]))?(\s*h(?:oras?|rs?|s)?\b)?"
          r"(\s+y\s+media|\s+y\s+cuarto|\s+menos\s+cuarto|\s+(?:y|menos)\s+(?:cinco|diez|veinte|veinticinco)\b)?\s*(a\.?\s?m\b\.?|p\.?\s?m\b\.?)?")
_PERIOD = r"(\s*,?\s*(?:de|por|en)\s+la\s+(?:manana|tarde|noche|madrugada)|\s*,?\s*del?\s+mediodia|\s+in\s+the\s+(?:morning|afternoon|evening)|\s+at\s+night)?"
_CLOCK_SAID = _CLOCK.replace("([0-9]{1,2})", "([0-9]{1,2}|" + "|".join(_HOUR_WORDS) + r")\b", 1).replace(r")\b(?:\s*[:.h]", r")(?:\s*[:.h]", 1)
_RX_CLOCK_RANGE = re.compile(r"\b(?:de|desde|entre|from|between)\s+(?:las?\s+)?" + _CLOCK_SAID + r"\s*(?:a|y|hasta|to|and|until|-|–)\s*(?:las?\s+)?" + _CLOCK_SAID
                             + _PERIOD + r"(?!\s*(?:de\s+" + _MES + r"|dias?|semanas?|meses|days?|weeks?|months?|personas?|people|%|€))")
_RX_CLOCK_DASH = re.compile(r"(?<![0-9/.-])" + _CLOCK + r"\s*(?:[-–]|\bto\b|\buntil\b|\ba\b|\bhasta\b)\s*(?:las\s+)?" + _CLOCK + _PERIOD + r"(?![0-9/-])")
_RX_CLOCK_AT = re.compile(r"\b(?:a\s+las?|sobre\s+las?|hacia\s+las?|desde\s+las?|a\s+partir\s+de\s+las?|las|at|around|from|@)\s*" + _CLOCK_SAID + _PERIOD)
_RX_CLOCK_BARE = re.compile(r"(?<![0-9/.,-])" + _CLOCK + _PERIOD + r"(?![0-9/-])")
_RX_UNTIL_CLOCK = re.compile(r"\b(?:hasta\s+las?|until|till)\s+" + _CLOCK_SAID + _PERIOD)
_RX_REL = re.compile(r"\b(?:en|dentro\s+de|de\s+aqui\s+a|in)\s+(media\s+hora|half\s+an\s+hour|una\s+hora\s+y\s+media|" + _N
                     + r")(?:\s*(minutos?|mins?|minutes?|horas?|hours?|hrs?|h))?(\s+y\s+media)?\b")
_RX_DURATION = re.compile(
    r"\b(?:durante|por|for|de|dura|lasts?)?\s*(?:"
    r"(?P<hm>[0-9]{1,2})\s*h(?:oras?|rs?|ours?)?\s*(?:y\s+|and\s+)?(?P<hmm>[0-5]?[0-9])\s*(?:m(?:in(?:uto)?s?|inutes?)?)?\b|"
    r"(?P<dec>[0-9]{1,2}[.,][0-9])\s*(?:h|horas?|hours?)\b|"
    r"(?P<hh>una\s+hora\s+y\s+media|hora\s+y\s+media|an\s+hour\s+and\s+a\s+half)\b|(?P<half>media\s+hora|half\s+an\s+hour|half\s+hour)\b|"
    r"(?P<pair>(?:un\s+par\s+de|a\s+couple\s+of)\s+(?:horas|hours))\b|"
    r"(?P<n>" + _N + r")\s*(?P<u>minutos?|mins?|minutes?|'|h(?:oras?|rs?|ours?)?)(?P<nh>\s+y\s+media)?(?![a-z]))")


def _count(word: str) -> int:
    return int(word) if word.isdigit() else _NUMBER_WORDS.get(word, 0)


def _moment(now: Any) -> datetime:
    if isinstance(now, datetime):
        return now
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(now)
    if isinstance(now, str) and now.strip():
        return datetime.fromisoformat(now.strip().replace("Z", "+00:00"))
    return datetime.now()


class _Phrase:
    """The text being read: what each step understands is blanked, so the next one does not read it again."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.left = fold(text)
        self.spans: list[tuple[int, int]] = []

    def find(self, pattern: Any) -> Optional[re.Match[str]]:
        rx = re.compile(pattern) if isinstance(pattern, str) else pattern
        return rx.search(self.left)

    def take(self, m: re.Match[str]) -> re.Match[str]:
        a, b = m.span()
        while a < b and self.left[a] in " ,;":
            a += 1
        while b > a and self.left[b - 1] in " ,;":
            b -= 1
        self.spans.append((a, b))
        self.left = self.left[:a] + "\x01" * (b - a) + self.left[b:]
        return m

    def rest(self) -> str:
        out, last = [], 0
        for a, b in sorted(self.spans):
            out.append(self.text[last:a])
            last = max(last, b)
        out.append(self.text[last:])
        s = re.sub(r"\s+", " ", " ".join(out)).strip()
        s = re.sub(r"\s+([,.;:)])", r"\1", re.sub(r"\(\s*\)", "", s))
        before = None
        while before != s:                       # the little words that led to the date and now lead nowhere
            before = s
            s = re.sub(r"(?:^|\s)(?:el|la|los|las|a|al|de|del|en|para|desde|hasta|antes|y|on|at|by|the|for|from|before|this|este|esta|dia)$", "", s, flags=re.I)
            s = re.sub(r"^(?:a las|para el|on|at|,|-|–|:)\s+", "", s, flags=re.I)
            s = s.strip(" ,;:-–·")
        return s


def _hour(h: int, minute: int, tail: str, half: str, period: str, colon: bool, bare: str, words: str) -> tuple[int, int, int, bool]:
    """``(hour, minute, days to add, guessed)`` of a clock time: ``5`` alone is five in the afternoon, ``9`` nine in the
    morning, and the words around may say otherwise."""
    half = " ".join(half.split())
    if half:
        steps = {"y media": 30, "y cuarto": 15, "menos cuarto": -15, "y cinco": 5, "y diez": 10, "y veinte": 20, "y veinticinco": 25,
                 "menos cinco": -5, "menos diez": -10, "menos veinte": -20, "menos veinticinco": -25}
        minute += steps.get(half, 0)
        if minute < 0:
            h, minute = h - 1, minute + 60
    tail, period = tail.replace(".", "").replace(" ", ""), " ".join(period.split())
    if h > 12 or (bare.startswith("0") and len(bare) == 2):
        return h % 24, minute, 0, False
    if tail:
        return (h % 12) + (12 if tail == "pm" else 0), minute, 0, False
    if "madrugada" in period:
        return h % 12, minute, 0, False
    if "manana" in period or "morning" in period:
        return h, minute, 0, False
    if "mediodia" in period:
        return h if h >= 11 else h + 12, minute, 0, False
    if "tarde" in period or "afternoon" in period:
        return h if h == 12 else h + 12, minute, 0, False
    if "noche" in period or "night" in period or "evening" in period:
        return (h + 12, minute, 0, False) if 6 <= h < 12 else (h % 12, minute, 1, False)
    if h == 12 or h == 0:
        return h, minute, 0, False
    if _EVENING.search(words) and h >= 7:
        return h + 12, minute, 0, True
    if _EARLY.search(words):
        return h, minute, 0, True
    return (h + 12, minute, 0, True) if h <= 6 or (h == 7 and not colon) else (h, minute, 0, True)


def _said(word: str) -> int:
    return int(word) if word.isdigit() else _HOUR_WORDS.get(word, 99)


def _clock(groups: tuple[Any, ...], period: str, words: str) -> Optional[tuple[int, int, int, bool]]:
    h = _said(groups[0])
    if h > 24:
        return None
    got = _hour(h % 24 if h == 24 else h, int(groups[1] or 0), groups[4] or "", groups[3] or "", period or "", bool(groups[1]), groups[0], words)
    if groups[2] and got[3] and h >= 8:                # «9h» is how a 24-hour clock is written
        return h, got[1], 0, False
    return got


def _read_rule(p: _Phrase, today: date) -> Optional[dict[str, Any]]:
    """``every Tuesday``, ``los martes y jueves``, ``cada dos semanas``, ``el primer lunes de cada mes``: ``{rule, first}``;
    ``first(day)`` tells whether the series may start that day."""
    def days(words: str) -> list[int]:
        out = []
        for w in re.findall(_WD, words):
            n = _WEEKDAY_LOOKUP.get(w, _WEEKDAY_LOOKUP.get(w.rstrip("s")))
            if n is not None and n not in out:
                out.append(n)
        return sorted(out)

    lists = _WD + r"(?:\s*(?:,|y|e|and|&)\s*(?:los\s+)?" + _WD + r")*"
    m = p.find(r"\b(?:el\s+|the\s+|cada\s+|every\s+)?(" + _ORD_ALT + r")\s+(" + _WD + r"|dia|day)\s+(?:de|of|del)\s*(?:cada\s+|every\s+|each\s+|the\s+)?(?:mes|month)\b")
    if m:
        p.take(m)
        n = _ORD[m.group(1)]
        if m.group(2) in ("dia", "day"):
            return {"rule": f"FREQ=MONTHLY;BYMONTHDAY={n}", "first": lambda d: d.day == (n if n > 0 else calendar.monthrange(d.year, d.month)[1])}
        wd = days(m.group(2))[0]

        def nth(d: date) -> bool:
            if d.weekday() != wd:
                return False
            return (d + timedelta(days=7)).month != d.month if n < 0 else (d.day - 1) // 7 + 1 == n
        return {"rule": f"FREQ=MONTHLY;BYDAY={n}{_BYDAY[wd]}", "first": nth}
    m = (p.find(r"\b(?:el\s+|los\s+)?(?:dias?\s+)?([0-9]{1,2})\s+de\s+cada\s+mes\b") or p.find(r"\bcada\s+dia\s+([0-9]{1,2})\b")
         or p.find(r"\b(?:on\s+)?the\s+([0-9]{1,2})(?:st|nd|rd|th)\s+of\s+(?:every|each)\s+month\b"))
    if m and 1 <= int(m.group(1)) <= 31:
        p.take(m)
        n = int(m.group(1))
        return {"rule": f"FREQ=MONTHLY;BYMONTHDAY={n}", "first": lambda d: d.day == n}
    m = p.find(r"\b(?:cada|every)\s+([0-9]{1,2})\s+(?:de\s+|of\s+)?(" + _MES + r")\b")
    if m:
        p.take(m)
        dom, mon = int(m.group(1)), _MONTH_LOOKUP[m.group(2)]
        return {"rule": "FREQ=YEARLY", "first": lambda d: (d.month, d.day) == (mon, dom)}
    m = p.find(r"\b(?:de\s+lunes\s+a\s+viernes|entre\s+semana|(?:los\s+)?(?:dias\s+)?laborables|every\s+weekday|on\s+weekdays|monday\s+(?:to|through)\s+friday)\b")
    if m:
        p.take(m)
        return {"rule": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "first": lambda d: d.weekday() < 5}
    m = p.find(r"\b(?:los\s+fines\s+de\s+semana|cada\s+fin\s+de\s+semana|todos\s+los\s+fines\s+de\s+semana|every\s+weekend|on\s+weekends)\b")
    if m:
        p.take(m)
        return {"rule": "FREQ=WEEKLY;BYDAY=SA,SU", "first": lambda d: d.weekday() > 4}
    m = p.find(r"\b(?:cada\s+dos|every\s+other|every\s+two)\s+(" + _WD + r")\b") or p.find(r"\b(?:los\s+)?(" + _WD + r")\s+alternos\b")
    if m:
        p.take(m)
        wd2 = days(m.group(1))
        return {"rule": f"FREQ=WEEKLY;INTERVAL=2;BYDAY={_BYDAY[wd2[0]]}", "first": lambda d: d.weekday() in wd2}
    m = (p.find(r"\b(?:todos\s+los|cada|every|each)\s+(" + lists + r")(?![a-z])") or p.find(r"\blos\s+(" + lists + r")(?![a-z])")
         or p.find(r"\b(?:on\s+)?((?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)s(?:\s*(?:,|and)\s*" + _WD + r")*)\b"))
    if m and days(m.group(1)):
        p.take(m)
        got = days(m.group(1))
        return {"rule": "FREQ=WEEKLY;BYDAY=" + ",".join(_BYDAY[d] for d in got), "first": lambda d: d.weekday() in got}
    m = p.find(r"\b(?:cada|every)\s+(" + _N + r")\s+(dias|semanas|meses|anos|days|weeks|months|years)\b")
    if m:
        p.take(m)
        n, unit = _count(m.group(1)), m.group(2)
        freq, n = (("DAILY", n) if unit in ("dias", "days") else ("WEEKLY", n) if unit in ("semanas", "weeks")
                   else ("MONTHLY", n) if unit in ("meses", "months") else ("YEARLY", n))
        if freq == "DAILY" and n in (7, 14, 15, 21):
            freq, n = "WEEKLY", {7: 1, 14: 2, 15: 2, 21: 3}[n]
        return {"rule": f"FREQ={freq}" + (f";INTERVAL={n}" if n > 1 else ""), "first": None}
    for freq, step, words in (
            ("DAILY", 1, r"cada\s+dia|todos\s+los\s+dias|a\s+diario|diariamente|every\s+day|daily"),
            ("WEEKLY", 2, r"cada\s+quincena|quincenal(?:mente)?|fortnightly"),
            ("WEEKLY", 1, r"cada\s+semana|todas\s+las\s+semanas|semanal(?:mente)?|every\s+week|weekly"),
            ("MONTHLY", 1, r"cada\s+mes|todos\s+los\s+meses|mensual(?:mente)?|every\s+month|monthly"),
            ("YEARLY", 1, r"cada\s+ano|todos\s+los\s+anos|anual(?:mente)?|every\s+year|yearly|annually")):
        m = p.find(r"\b(?:" + words + r")\b")
        if m:
            p.take(m)
            return {"rule": f"FREQ={freq}" + (f";INTERVAL={step}" if step > 1 else ""), "first": None}
    return None


def _read_day(p: _Phrase, today: date, *, lead: str = "") -> Optional[dict[str, Any]]:
    """The day a phrase names: ``{day, last?, span?, today?}``. ``lead`` is a pattern that must come right before."""
    def take(m: re.Match[str], **out: Any) -> dict[str, Any]:
        p.take(m)
        return out
    pre = lead or r"\b(?:(?:para|desde|hasta|on|the|by)\s+)?(?:(?:el|este|del?|al|this)\s+)?(?:dia\s+)?"
    if not lead:
        # several days: «del 3 al 7 de enero», «del 28 de diciembre al 2 de enero»
        m = p.find(r"\b(?:del?|from|desde\s+el)?\s*([0-9]{1,2})(?:\s+de)?(?:\s+(" + _MES + r"))?(?:\s+(?:al?|to|hasta\s+el)\s+|\s*[-–]\s*)([0-9]{1,2})\s+(?:de\s+|of\s+)?(" + _MES + r")\b(?:\s+(?:de\s+|del\s+)?([0-9]{4}))?")
        m = m or p.find(r"\bfrom\s+(" + _MES + r")\s+([0-9]{1,2})(?:\s+(?:to|until)\s+|\s*[-–]\s*)(?:(" + _MES + r")\s+)?([0-9]{1,2})\b()")
        if m:
            g = m.groups()
            if g[0].isdigit():
                d1, m2, d2 = int(g[0]), _MONTH_LOOKUP[g[3]], int(g[2])
                m1 = _MONTH_LOOKUP[g[1]] if g[1] else m2
            else:
                m1, d1, d2 = _MONTH_LOOKUP[g[0]], int(g[1]), int(g[3])
                m2 = _MONTH_LOOKUP[g[2]] if g[2] else m1
            last = _make(int(g[4]), m2, d2) if g[4] else resolve_year(d2, m2, today, "next")
            first = _make(last.year if (m1, d1) <= (m2, d2) else last.year - 1, m1, d1) if last else None
            if first and last and (last - first).days <= 400:
                return take(m, day=first, last=last)
        m = p.find(r"\b(?:(?:este|el|this|the)\s+)?(?:fin\s+de\s+semana|finde|weekend)(\s+que\s+viene|\s+proximo)?\b")
        if m:
            sat = today + timedelta(days=(5 - today.weekday()) % 7) if today.weekday() != 6 else today
            if m.group(1) and (sat - today).days < 5 and today.weekday() >= 4:
                sat += timedelta(days=7)
            return take(m, day=sat, last=sat + timedelta(days=6 - sat.weekday()))
    # absolute dates, with their weekday in front when it is there
    for start, end, year, month, day in _scan(p.left, dayfirst=True, loose=True):
        found = _make(year, month, day) if year is not None else resolve_year(day, month, today, "next")
        if not found:
            continue
        m = re.compile(pre + r"(?:(?:" + _WD + r"|" + _WD_SHORT + r")\.?,?\s+(?:dia\s+)?)?(?:the\s+)?$").search(p.left[:start])
        if lead and not m:
            continue
        whole = re.compile(re.escape(p.left[m.start() if m else start:end])).match(p.left, m.start() if m else start)
        assert whole is not None
        return take(whole, day=found)
    m = p.find(pre + r"(?:pasado\s+manana|day\s+after\s+tomorrow)\b")
    if m:
        return take(m, day=today + timedelta(days=2))
    m = re.search(pre + r"(?:manana|tomorrow)\b", _mask_mornings(p.left))
    if m:
        return take(m, day=today + timedelta(days=1))
    m = p.find(pre + r"(?:hoy|today)\b")
    if m:
        return take(m, day=today, today=True)
    m = p.find((lead or r"\b") + r"(?:en|dentro\s+de|de\s+aqui\s+a|in)\s+(" + _N + r")\s+(dias?|days?|semanas?|weeks?|meses|mes|months?|anos?|years?)\b")
    if m:
        n, unit = _count(m.group(1)), m.group(2)
        if 0 < n <= 400:
            day = (today + timedelta(days=n) if unit[0] == "d" else today + timedelta(weeks=n) if unit[0] in "sw"
                   else add_months(today, n if unit[0] == "m" else 12 * n))
            return take(m, day=day)
    for words, (mon, dom) in _FEAST.items():
        m = p.find(pre + re.escape(words) + r"\b")
        if m:
            return take(m, day=resolve_year(dom, mon, today, "next"))
    next_week = r"(?:de\s+)?(?:la\s+)?(?:semana\s+que\s+viene|proxima\s+semana)|(?:of\s+)?next\s+week"
    m = p.find(pre + r"(?:proximo\s+|next\s+)?(" + _WD + r")(?:\s+dia)?\s+([0-9]{1,2})\b(?!\s*[:h.]|\s*(?:am|pm)\b)")
    if m and 1 <= int(m.group(2)) <= 31:                     # «jueves 24»: the first month where it is so
        wd, dom = _WEEKDAY_LOOKUP.get(m.group(1), _WEEKDAY_LOOKUP.get(m.group(1).rstrip("s"))), int(m.group(2))
        for k in range(14):
            base = add_months(today.replace(day=1), k)
            cand = _make(base.year, base.month, dom)
            if cand and cand >= today and cand.weekday() == wd:
                return take(m, day=cand)
    m = p.find(pre + r"(?:proximo\s+|next\s+)?(" + _WD + r")\s+(?:" + next_week + r")\b")
    if m:
        wd = _WEEKDAY_LOOKUP.get(m.group(1), 0)
        return take(m, day=next_weekday(today, 0) + timedelta(days=wd))
    m = p.find(pre + r"(?:proximo\s+|next\s+)?(" + _WD + r")(?:\s+que\s+viene|\s+proximo|\s+siguiente)?(?![a-z])")
    if m:
        wd = _WEEKDAY_LOOKUP.get(m.group(1), _WEEKDAY_LOOKUP.get(m.group(1).rstrip("s"), 0))
        this = bool(re.search(r"\b(?:este|this)\b", m.group(0)))
        return take(m, day=next_weekday(today, wd, strict=not this))
    m = p.find(pre + r"(?:" + next_week + r")\b")
    if m:
        return take(m, day=next_weekday(today, 0), span="week")
    m = p.find(pre + r"(?:mes\s+que\s+viene|proximo\s+mes|next\s+month)\b")
    if m:
        return take(m, day=add_months(today.replace(day=1), 1), span="month")
    m = p.find(r"\b(?:a|para|at)?\s*(?:the\s+)?(principios?|mediados|finales|final|fin|beginning|end|middle)\s+(?:de|of)l?\s+(?:(mes|month|the\s+month)|(" + _MES + r"))\b")
    if m:
        first = today.replace(day=1) if m.group(2) else resolve_year(1, _MONTH_LOOKUP[m.group(3)], today.replace(day=1), "next")
        which = m.group(1)[0]
        assert first is not None
        day = first if which in "pb" else first.replace(day=15) if which == "m" else add_months(first, 1) - timedelta(days=1)
        if day < today:
            day = add_months(day.replace(day=1), 1) if which in "pb" else add_months(day, 1)
        return take(m, day=day, span="" if which in "fe" else "month")
    m = p.find((lead or r"\b(?:(?:para|desde|hasta|by|on)\s+)?") + r"(?:(?:el|al|del?)\s+dia\s+|dia\s+|el\s+|the\s+)([0-9]{1,2})(?:st|nd|rd|th)?\b(?!\s*(?:[:/.-]\s*[0-9]|h\b|am\b|pm\b|de\s+la\b))")
    if m and 1 <= int(m.group(1)) <= 31:
        for k in range(0, 4):
            base = add_months(today.replace(day=1), k)
            cand = _make(base.year, base.month, int(m.group(1)))
            if cand and cand >= today:
                return take(m, day=cand)
    return None


def _mask_mornings(folded: str) -> str:
    """``por la mañana`` is a time of day; blank it (same length) so ``mañana`` is only ever tomorrow."""
    return re.sub(r"\b(?:por|de|en|esta|a)\s+(?:la\s+)?manana\b", lambda m: "\x02" * len(m.group(0)), folded)


def parse_when(text: Any, *, now: Any = None, tz: Any = None, lang: str = "es") -> Optional[dict[str, Any]]:
    """The date and time a phrase names, in Spanish or English, and what is left of the phrase without them; None when it
    names none. ``now`` (a datetime, an epoch or ISO text; default: this moment) is the person's clock; ``tz`` is the name
    of their time zone, only used when the phrase names another one (``a las 10 hora de Nueva York``).

    ``parse_when("dentista el jueves a las 5")`` →

    ``{"at": "2026-12-24T17:00:00", "all_day": False, "end": None, "minutes": None, "rule": "", "until": None, "due": False,
    "part": "", "span": "", "guess": "2026-12-24T05:00:00", "tz": None, "rest": "dentista", "spans": [[9, 26]]}``

    * ``at`` is the person's wall time (no offset), a bare date when ``all_day``. ``end`` is where it ends when the phrase
      says so (a range, a duration, several days: the last one); ``minutes`` is a duration said in the phrase.
    * ``part``: ``dawn``, ``morning``, ``noon``, ``afternoon`` or ``night`` when only the part of the day was said; ``at``
      then carries the hour of :data:`DAY_PARTS`. ``span``: ``week`` or ``month`` when no single day was said.
    * ``due``: the phrase gives a limit (``antes del viernes``, ``by Friday``), not an appointment.
    * ``rule``: an RFC 5545 rule (``FREQ=WEEKLY;BYDAY=TU``) with its ``UNTIL``/``COUNT``; ``at`` is the first time.
    * ``guess``: the other reading when ``5`` could be morning or afternoon and nothing decided it.
    * ``tz``: the zone the phrase named; ``at`` is then the wall time there."""
    if text is None or not str(text).strip():
        return None
    moment = _moment(now)
    clock_now = moment.replace(tzinfo=None)
    p = _Phrase(str(text))
    words = p.left
    zone = None
    m = p.find(r"\b(?:,\s*)?(?:hora\s+(?:de|del|en)\s+([a-z .]{2,30}?)|([a-z .]{2,30}?)\s+time)(?=$|[,;.)]|\s+(?:el|on|a|at|con|with|manana|hoy|today|tomorrow)\b)")
    if m:
        try:
            from .tz import place_zone
        except ImportError:                      # an app that copied this module alone
            place_zone = lambda _name: None  # noqa: E731
        zone = place_zone(m.group(1) or m.group(2))
        if zone:
            p.take(m)
    if zone and zone != tz:                       # «mañana» is tomorrow there
        from .tz import zone as _zone
        there, here = _zone(zone), _zone(tz) if tz else None
        aware = moment if moment.tzinfo else moment.replace(tzinfo=here) if here else moment.astimezone()
        clock_now = aware.astimezone(there).replace(tzinfo=None)
    else:
        zone = None
    today = clock_now.date()

    rule = _read_rule(p, today)
    until: Optional[date] = None
    count = 0
    if rule:
        m = p.find(r"\b([0-9]{1,3})\s+(?:veces|times|sesiones|sessions)\b")
        if m:
            p.take(m)
            count = int(m.group(1))
        m = p.find(r"\b(?:durante|for)\s+(" + _N + r")\s+(semanas?|meses|mes|weeks?|months?)\b")
        if m:
            p.take(m)
            n = _count(m.group(1))
            until = today + timedelta(weeks=n) if m.group(2)[0] in "sw" else add_months(today, n)
        m = p.find(r"\b(?:hasta|until|till)\s+(?:(?:el\s+)?(?:mes\s+de\s+)?)?(" + _MES + r")(?:\s+(?:de\s+)?([0-9]{4}))?\b(?!\s+[0-9])")
        if m:
            p.take(m)
            mon = _MONTH_LOOKUP[m.group(1)]
            first = _make(int(m.group(2)), mon, 1) if m.group(2) else resolve_year(1, mon, today.replace(day=1), "next")
            until = add_months(first, 1) - timedelta(days=1) if first else None
        elif p.find(r"\b(?:hasta|until|till)\b(?!\s+las?\b|\s+[0-9]{1,2}(?:[:h]|\s*[ap]m))"):
            got = _read_day(p, today, lead=r"\b(?:hasta|until|till)\s+(?:(?:el|the)\s+)?(?:dia\s+)?")
            until = got["day"] if got else None

    # -- the hour ------------------------------------------------------------------------------------------------
    start_t: Optional[tuple[int, int, int, bool]] = None
    end_t: Optional[tuple[int, int, int, bool]] = None
    minutes: Optional[int] = None
    relative: Optional[datetime] = None
    m = p.find(_RX_REL)
    if m and (m.group(2) or "hora" in m.group(1) or "hour" in m.group(1)):
        w = " ".join(m.group(1).split())
        mins = {"media hora": 30, "half an hour": 30, "una hora y media": 90}.get(w)
        if mins is None:
            n, unit = _count(w), m.group(2)
            mins = n * (1 if unit.startswith("m") else 60) + (30 if m.group(3) and unit.startswith("h") else 0)
        if mins:
            p.take(m)
            relative = clock_now.replace(second=0, microsecond=0) + timedelta(minutes=mins)
    if relative is None:
        m = p.find(_RX_CLOCK_RANGE)
        dash = None if m else p.find(_RX_CLOCK_DASH)
        if dash and not (dash.group(2) or dash.group(7) or dash.group(3) or dash.group(8) or dash.group(5) or dash.group(10) or dash.group(11)):
            dash = None                          # «3-7» alone is a score, a size or two days
        if dash and re.search(r"[0-9.mh\s](?:to|until|a|hasta)\s", dash.group(0)) and not (dash.group(2) or dash.group(3) or dash.group(5)):
            dash = None                          # «el 14 a las 12:15»
        m = m or dash
        if m and _said(m.group(1)) <= 24 and _said(m.group(6)) <= 24:
            g = m.groups()
            later = _clock(g[5:10], g[10], words)
            first_tail = g[4] or ("" if _said(g[0]) > _said(g[5]) else g[9] or "")
            first = _clock((*g[:4], first_tail), g[10], words)
            if first and later:
                p.take(m)
                if later[3] and _said(g[0]) > 12:             # «de 22 a 1»: the clock of 24 hours
                    later = (_said(g[5]) % 24, later[1], 0, False)
                a, b = first[0] * 60 + first[1], later[0] * 60 + later[1]
                if b <= a and first[3] and a >= 720:             # «de 11 a 1»: eleven in the morning
                    first, a = (first[0] - 12, first[1], 0, first[3]), a - 720
                if b <= a and later[0] < 12:
                    later = (later[0] + 12, later[1], 0, later[3]) if b + 720 > a and later[3] else (later[0], later[1], 1, later[3])
                elif b - a > 720 and first[3] and later[3] is False and _said(g[0]) <= 7 and first[0] < 12:
                    first = (first[0] + 12, first[1], 0, True)
                start_t, end_t = first, later
        if start_t is None:
            m = p.find(_RX_CLOCK_AT)
            if m and not re.match(r"\s*(?:de\s+" + _MES + r"|dias?\b|semanas?\b|/)", p.left[m.end():]):
                start_t = _clock(m.groups()[:5], m.group(6), words)
                if start_t:
                    p.take(m)
        if start_t is None:
            for m in _RX_CLOCK_BARE.finditer(p.left):          # «17:30», «9h», «5 pm», «8 de la tarde»
                g = m.groups()
                if not (g[1] or g[4] or g[5] or (g[2] and int(g[0]) >= 9 and not g[3])):
                    continue
                if int(g[0]) > 24 or re.match(r"\s*(?:€|%|km|kg|euros?)", p.left[m.end():]):
                    continue
                if g[1] and "h" in m.group(0) and int(g[0]) < 9 and not g[4] and not g[5]:
                    continue                                   # «1h30» lasts, it does not start
                start_t = _clock(g[:5], g[5], words)
                if start_t:
                    p.take(m)
                    break
        if end_t is None:
            m = p.find(_RX_UNTIL_CLOCK)
            if m and _said(m.group(1)) <= 24:
                got_t = _clock(m.groups()[:5], m.group(6), words)
                if got_t:
                    p.take(m)
                    if start_t and got_t[3] and got_t[0] * 60 + got_t[1] <= start_t[0] * 60 + start_t[1] and got_t[0] < 12:
                        got_t = (got_t[0] + 12, got_t[1], 0, True)
                    end_t = got_t
    m = p.find(_RX_DURATION)
    if m and not re.search(r"\bcada\s+$|\bevery\s+$", p.left[:m.start()]):
        d = m.groupdict()
        if d["hm"]:
            minutes = int(d["hm"]) * 60 + int(d["hmm"])
        elif d["dec"]:
            minutes = round(float(d["dec"].replace(",", ".")) * 60)
        elif d["hh"]:
            minutes = 90
        elif d["half"]:
            minutes = 30
        elif d["pair"]:
            minutes = 120
        else:
            minutes = _count(d["n"]) * (60 if d["u"].startswith("h") else 1) + (30 if d["nh"] and d["u"].startswith("h") else 0)
        if minutes:
            p.take(m)
        else:
            minutes = None

    # -- the day -------------------------------------------------------------------------------------------------
    due, head = False, None
    m = p.find(r"\b(?:antes\s+del?|para\s+(?:el|la|antes\s+del?|hoy|manana)|como\s+(?:muy\s+)?tarde|vence\w*|caduca\w*|a\s+mas\s+tardar|before|by|due|no\s+later\s+than)\b")
    if m and not rule:
        due = True
        lead = re.match(r"(?:antes\s+del?|para\s+antes\s+del?|para(?=\s)|como\s+(?:muy\s+)?tarde|vence\w*|caduca\w*|a\s+mas\s+tardar|before|by|due|no\s+later\s+than)\s*", p.left[m.start():])
        head = re.compile(re.escape(lead.group(0)) if lead else "").match(p.left, m.start())
    got = _read_day(p, today)
    if due and got is None and start_t is None and relative is None:
        due = False
    if due and head:
        p.take(head)
    part, part_hour, loose_part = "", 0, False
    for name, words_rx in _PART_WORDS:
        m = p.find(r"\b(?:" + words_rx + r")\b")
        if m and (start_t is None and relative is None):
            if name in ("morning", "afternoon", "night") and re.fullmatch(r"morning|afternoon|evening|night", m.group(0)) and got is None:
                continue                        # «night shift» is not a time
            p.take(m)
            part, part_hour = name, 12 if re.search(r"noon|midday", m.group(0)) else DAY_PARTS[name][0]
            loose_part = got is None and not re.match(r"(?:esta|this|tonight)", m.group(0))
            break
        if m and start_t is not None and not re.fullmatch(r"morning|afternoon|evening|night", m.group(0)):
            p.take(m)                               # «mañana por la tarde a las 5»: it settles which five
            if got is None and re.match(r"(?:esta|this|tonight)", m.group(0)):
                got = {"day": today, "today": True}
            if start_t[3]:
                h = start_t[0] % 12
                start_t = (h + 12 if name in ("afternoon", "night") else h, start_t[1], 0, False)
            break
    if part and got is None and not rule:
        got = {"day": today, "today": True}

    m = p.find(r"\b(?:todo\s+el\s+dia|all\s+day)\b")
    whole_day = bool(m)
    if m:
        p.take(m)
    if relative is None and start_t is None and got is None and not rule and not part:
        if minutes is None or not p.spans:
            return None
        return {"at": None, "all_day": True, "end": None, "minutes": minutes, "rule": "", "until": None, "due": False, "part": "", "span": "",
                "guess": None, "tz": zone, "rest": p.rest(), "spans": [list(s) for s in sorted(p.spans)]}

    span = (got or {}).get("span") or ""
    if relative is not None:
        at, all_day = relative, False
    else:
        day = got["day"] if got else today
        if part and start_t is None and not whole_day:
            start_t = (part_hour, 0, 0, False)
        all_day = start_t is None or whole_day
        if rule and rule["first"]:
            for k in range(0, 800):
                cand = day + timedelta(days=k)
                if rule["first"](cand) and not (cand == today and start_t and not got
                                                and datetime.combine(cand, datetime.min.time()).replace(hour=start_t[0], minute=start_t[1]) < clock_now):
                    day = cand
                    break
        if all_day:
            at = datetime.combine(day, datetime.min.time())
        else:
            assert start_t is not None
            at = datetime.combine(day, datetime.min.time()).replace(hour=start_t[0], minute=start_t[1]) + timedelta(days=start_t[2])
            late = at <= clock_now
            if late and day == today and start_t[3] and at.hour < 12 and at + timedelta(hours=12) > clock_now:
                at += timedelta(hours=12)                       # «hoy a las 9», said at three in the afternoon
            elif late and (got is None or loose_part) and not rule:
                at += timedelta(days=1)
    last = (got or {}).get("last")
    end: Optional[str] = None
    if all_day:
        if last and last > at.date():
            end = last.isoformat()
    elif end_t is not None:
        stop = at.replace(hour=end_t[0], minute=end_t[1]) + timedelta(days=end_t[2])
        if stop <= at:
            stop += timedelta(days=1)
        end = stop.isoformat(timespec="seconds")
        if minutes is None:
            minutes = int((stop - at).total_seconds() // 60)
    elif minutes:
        end = (at + timedelta(minutes=minutes)).isoformat(timespec="seconds")
    guess = None
    if start_t and start_t[3] and relative is None and not rule and not all_day:
        other = at + timedelta(hours=12 if at.hour < 12 else -12)
        likely = 5 <= other.hour and not (start_t[0] >= 8 and end_t and not end_t[3])
        guess = other.isoformat(timespec="seconds") if other > clock_now and likely else None
    text_rule = ""
    if rule:
        text_rule = rule["rule"]
        if count:
            text_rule += f";COUNT={count}"
        elif until:
            text_rule += f";UNTIL={until:%Y%m%d}" + ("" if all_day else "T235959")
    return {"at": at.date().isoformat() if all_day else at.isoformat(timespec="seconds"), "all_day": all_day, "end": end, "minutes": minutes,
            "rule": text_rule, "until": until.isoformat() if until else None, "due": due, "part": part, "span": span, "guess": guess,
            "tz": zone, "rest": p.rest(), "spans": [list(s) for s in sorted(p.spans)]}
