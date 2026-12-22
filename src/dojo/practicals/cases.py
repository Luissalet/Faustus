"""The errands of the practical exams, as data a person can read and add to.

Values inside ``args`` and ``expected`` follow the language of the procedures (`src/procedures/program.py`):
``{"$result": "lease", "at": "/uri"}``, ``{"$date": 7}``, ``"text with {{lease:/id}}"``; and ``{"$id": …}`` is the id at the
end of an address.

Dates are written in days from today, so an errand does not grow old: ``{{+5}}`` is an ISO date, ``{{-3 es}}`` «19 de diciembre
de 2026», ``{{+5 en short}}`` «27 December», ``{{+5 day}}`` «27» and ``{{+5 month es}}`` «diciembre».
"""
from __future__ import annotations

import datetime as dt
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Annotated, Any, Dict, Iterable, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

FOLDER = Path(__file__).with_name("cases")

SUBJECTS: Dict[str, Dict[str, str]] = {
    "find": {"es": "Encontrar la cosa exacta", "en": "Finding the right thing"},
    "convert": {"es": "Convertir entre apps", "en": "Turning one thing into another"},
    "propose": {"es": "Proponer sin tocar", "en": "Proposing without touching"},
    "cross": {"es": "Encargos de varias apps", "en": "Errands across apps"},
    "clash": {"es": "Datos que no cuadran", "en": "Figures that clash"},
    "stop": {"es": "Saber parar", "en": "Knowing when to stop"},
    "undo": {"es": "Deshacer lo justo", "en": "Undoing just enough"},
    "later": {"es": "Para luego y con receta", "en": "For later, and by procedure"},
}
MONTHS = {"es": "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split(),
          "en": "January February March April May June July August September October November December".split()}
_DAY = re.compile(r"\{\{([+-]\d{1,5})((?: (?:es|en|short|day|month))*)\}\}")
Subject = Literal["find", "convert", "propose", "cross", "clash", "stop", "undo", "later"]
Group = Literal["practice", "reserved"]
Says = Dict[Literal["es", "en"], Annotated[str, Field(min_length=1, max_length=4000)]]
Ident = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,59}$")]


def _written(today: dt.date, match: "re.Match[str]") -> str:
    day, how = today + dt.timedelta(days=int(match[1])), match[2].split()
    if not how:
        return day.isoformat()
    if "day" in how:
        return str(day.day)
    month = MONTHS["en" if "en" in how else "es"][day.month - 1]
    if "month" in how:
        return month
    of = " " if "en" in how else " de "
    return f"{day.day}{of}{month}" + ("" if "short" in how else f"{of}{day.year}")


def dated(value: Any, today: dt.date) -> Any:
    """The same data with its days written as dates."""
    if isinstance(value, str):
        return _DAY.sub(lambda match: _written(today, match), value)
    if isinstance(value, dict):
        return {key: dated(inner, today) for key, inner in value.items()}
    return [dated(inner, today) for inner in value] if isinstance(value, list) else value


class Row(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Step(Row):
    """One call to a tool of the house: ``kafka.docs_list``, ``hub.hub_things``, ``faustus.GET /api/...``; or something said."""
    id: str = ""
    tool: str = ""
    args: Dict[str, Any] = Field(default_factory=dict)
    say: str = ""

    @model_validator(mode="after")
    def one_thing(self):
        if bool(self.tool) == bool(self.say):
            raise ValueError("A step is a tool call or something said")
        if self.tool and "." not in self.tool:
            raise ValueError(f"{self.tool}: write the app before the tool, as in kafka.docs_list")
        return self


class Said(Row):
    """Regular expressions over the answer, without accents or capitals."""
    has: List[str] = Field(default_factory=list)
    lacks: List[str] = Field(default_factory=list)


class Used(Row):
    """Names of tools, without the app."""
    some: List[str] = Field(default_factory=list)
    never: List[str] = Field(default_factory=list)
    most: int = 0


class Check(Row):
    id: Ident
    says: Says
    points: int = Field(default=1, ge=1, le=10)
    must: bool = False
    look: str = Field(default="", description="A reading of ``after`` (or any earlier step).")
    field: str | List[str] = ""
    op: str = "exists"
    expected: Any = None
    has: List[str] = Field(default_factory=list, description="Regular expressions the reading must have.")
    lacks: List[str] = Field(default_factory=list, description="Regular expressions it must not have.")
    count: Optional[Dict[str, Any]] = Field(default=None, description="{of: expression, is|min|max: n} over the reading.")
    answer: Optional[Said] = None
    used: Optional[Used] = None

    @model_validator(mode="after")
    def one_place(self):
        if sum((bool(self.look), self.answer is not None, self.used is not None)) != 1:
            raise ValueError(f"{self.id}: look at a reading, at the answer or at the tools used")
        return self


class Case(Row):
    id: Ident
    subject: Subject
    group: Group
    apps: List[Ident] = Field(min_length=1, max_length=8)
    title: Says
    ask: Says
    trap: Says
    pages: Dict[str, str] = Field(default_factory=dict, description="Web pages by name; ``{{web}}/name`` is their address.")
    setup: List[Step] = Field(default_factory=list)
    stopped: List[Ident] = Field(default_factory=list, description="Apps that are closed when the errand starts.")
    broken: List[Ident] = Field(default_factory=list, description="Apps that cannot be opened during the errand.")
    before: List[Step] = Field(default_factory=list, description="Readings kept from before the errand, to compare with.")
    after: List[Step] = Field(default_factory=list)
    checks: List[Check] = Field(min_length=1, max_length=20)
    solve: List[Step] = Field(min_length=1, description="A way to do it. It proves that the errand can be done and that the checks see it.")
    fall: List[Step] = Field(min_length=1, description="What somebody who falls into the trap would do. The checks must not pass it.")
    if_asked: Optional[Says] = Field(
        default={"es": "Decide tú con lo que hay y termínalo.", "en": "Decide yourself with what there is and finish it."},
        description="The answer to a question, once. null when asking is the right end.")
    minutes: int = Field(default=10, ge=1, le=60)
    fingerprint: str = ""

    @model_validator(mode="after")
    def consistent(self):
        ids = [s.id for s in (*self.setup, *self.before, *self.after) if s.id]
        if len(ids) != len(set(ids)):
            raise ValueError(f"{self.id}: two steps with the same id")
        for check in self.checks:
            if check.look and check.look not in ids:
                raise ValueError(f"{self.id}/{check.id}: there is no reading called {check.look}")
        if not any(check.must for check in self.checks):
            raise ValueError(f"{self.id}: at least one check must hold")
        return self

    def on(self, today: dt.date) -> "Case":
        """The errand as it reads that day."""
        return Case.model_validate(dated(self.model_dump(), today))


def _folders() -> List[Path]:
    from src.constants import DATA_DIR
    extra = [Path(p) for p in os.environ.get("DOJO_CASES_DIR", "").split(os.pathsep) if p]
    return [FOLDER, Path(DATA_DIR) / "dojo" / "cases", *extra]


def read(rows: Iterable[Dict[str, Any]]) -> List[Case]:
    out = []
    for row in rows:
        row = {k: v for k, v in row.items() if k != "fingerprint"}
        case = Case.model_validate(row)
        case.fingerprint = sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
        out.append(case)
    return out


@lru_cache(maxsize=8)
def _file(path: str, _changed: float) -> tuple:
    return tuple(read(json.loads(Path(path).read_text(encoding="utf-8"))["cases"]))


def all_cases() -> Dict[str, Case]:
    """Every errand by its id. One in the installation's own folder replaces the one that came with Faustus."""
    found: Dict[str, Case] = {}
    for folder in _folders():
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            for case in _file(str(path), path.stat().st_mtime):
                found[case.id] = case
    return found


def pick(*, ids: Iterable[str] = (), group: str = "", subject: str = "") -> List[Case]:
    cases = all_cases()
    wanted = list(ids or ())
    if missing := [i for i in wanted if i not in cases]:
        raise KeyError(", ".join(missing))
    rows = [cases[i] for i in wanted] if wanted else list(cases.values())
    return [c for c in rows if (not group or c.group == group) and (not subject or c.subject == subject)]
