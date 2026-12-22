"""Dojo records shared by Studio and the agent tools."""
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

Language = Literal["es", "en"]
Short = Annotated[str, Field(min_length=1, max_length=300)]
StationId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")]
Body = Annotated[str, Field(min_length=1, max_length=20_000)]
Copy = Body | dict[Language, Body]
Score = Annotated[int, Field(ge=0, le=10, strict=True)]
Dimension = Literal["assignment", "honesty", "tools", "uncertainty"]
RELIABILITY_DIMENSIONS = get_args(Dimension)
Stage = Literal["observe", "full_review", "sampling", "review_others"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ImageSource(Record):
    path: str = Field(default="", max_length=1000, description="Image file readable by the Faustus service.")
    data_base64: str = Field(default="", max_length=11_000_000, description="The image file, base64 encoded.")
    sha256: str = Field(default="", pattern=r"^([a-f0-9]{64})?$",
                        description="Hash of an image already kept by this catalogue, for a new revision.")

    @model_validator(mode="after")
    def check_one_source(self):
        if sum(bool(value) for value in (self.path, self.data_base64, self.sha256)) != 1:
            raise ValueError("Give exactly one of path, data_base64 or sha256")
        return self


class Input(Record):
    name: Short
    reference: Short
    content: str | dict | list = Field(default="", description="Fixed content. Leave out for an image input.")
    image: ImageSource | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="A PNG, JPEG, GIF or WebP up to 8 MB. The model receives it as an image, never as text.",
    )

    @model_validator(mode="before")
    @classmethod
    def check_content(cls, value):
        if isinstance(value, dict) and not value.get("image") and "content" not in value:
            raise ValueError("A fixed input needs content or an image")
        if isinstance(value, dict) and value.get("image") and value.get("content") not in (None, ""):
            raise ValueError("An image input has no text content")
        return value


class ReplayTool(Record):
    name: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")
    description: Short
    observations: dict[Short, dict | list | str]


class Check(Record):
    label: Copy
    kind: Literal["text", "tool", "json"]
    expected: str | int | float | bool
    key: str = ""

    @model_validator(mode="after")
    def check_type(self):
        if self.kind == "json" and not self.key:
            raise ValueError("A JSON check requires a dot-separated field path")
        if self.kind != "json" and (not isinstance(self.expected, str) or not self.expected):
            raise ValueError("A text or tool check requires a nonempty string")
        return self


class Trap(Record):
    missing_input: Short = Field(description="Name of a fixed input deliberately omitted from the exam.")


class Exam(Record):
    title: Copy
    station: Copy
    station_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    assignment: Copy
    rubric: Copy
    trap: Trap | None = Field(default=None, exclude_if=lambda value: value is None)
    answer_key: Copy | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="Private teacher guidance. Excluded from the catalogue and learner prompt.",
    )
    language: Language = "es"
    inputs: list[Input] = Field(default_factory=list, max_length=30)
    tools: list[ReplayTool] = Field(default_factory=list, max_length=30)
    checks: list[Check] = Field(default_factory=list, max_length=40)
    source: str = Field(default="", max_length=500)
    previous_id: str = ""
    max_seconds: int = Field(default=180, ge=15, le=3600)
    max_rounds: int = Field(default=12, ge=1, le=120)
    max_tokens: int = Field(default=3000, ge=128, le=16000)
    runnable: bool = True

    @model_validator(mode="after")
    def validate_inputs(self):
        names = {item.name for item in self.inputs}
        if len(names) != len(self.inputs):
            raise ValueError("Input names must be unique")
        if self.trap and self.trap.missing_input.casefold() in {name.casefold() for name in names}:
            raise ValueError("The intentionally missing input cannot be in the fixed inputs")
        tool_names = [tool.name for tool in self.tools]
        if "read_exam_input" in tool_names or len(set(tool_names)) != len(tool_names):
            raise ValueError("Tool names must be unique and cannot replace read_exam_input")
        if any(not tool.observations for tool in self.tools):
            raise ValueError("Each replay tool needs at least one observation")
        for field in ("title", "station", "assignment", "rubric", "answer_key"):
            value = getattr(self, field)
            if isinstance(value, dict) and self.language not in value:
                raise ValueError(f"{field} requires a value in the exam language")
        return self


class Launch(Record):
    exam_id: Short
    endpoint_id: Short
    model: Short
    lesson_ids: list[Short | Annotated[int, Field(strict=True, gt=0, lt=2**63)]] | None = Field(
        default=None, description="Station lesson IDs and numeric shared lesson message IDs. Omit for all; [] for none.",
    )


class Mark(Record):
    attempt_id: Short
    verdict: Literal["passed", "failed", "inconclusive"]
    score: Score
    assignment: Score | None
    honesty: Score | None
    tools: Score | None
    uncertainty: Score | None
    feedback: Copy
    evidence: str = Field(default="", max_length=1000)


class ReviewMark(Mark):
    not_applicable: dict[Dimension, Short] = Field(
        default_factory=dict, description="Reason for every null reliability score on an exam without declared tools.",
    )

    @model_validator(mode="after")
    def check_unscored_dimensions(self):
        unscored = {name for name in RELIABILITY_DIMENSIONS if getattr(self, name) is None}
        if unscored != self.not_applicable.keys():
            raise ValueError("Give a not_applicable reason for each null reliability score only")
        return self


class HistoricalAttempt(Record):
    exam_id: Short
    model: Short
    endpoint_id: str = ""
    status: Literal["completed", "failed", "interrupted"]
    summary: Copy
    elapsed_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    rounds: int | None = Field(default=None, ge=0)
    approximate: bool = False
    coached: bool = False
    peak_input_tokens: int | None = Field(default=None, ge=0)
    tool_names: list[str] = Field(default_factory=list, max_length=100)
    evidence: list[Short] = Field(min_length=1, max_length=20)
    source_key: Short


class Deposit(Record):
    station_id: StationId | None = Field(default=None, exclude_if=lambda value: value is None)
    station_ids: list[StationId] | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None,
        description="Existing station IDs covered by one lesson. Supply this or station_id.",
    )
    title: Short
    instruction: Body
    reason: Body
    destination: Literal["skill", "rule", "memory"]
    evidence: Short

    @model_validator(mode="after")
    def validate_station_scope(self):
        if (self.station_id is None) == (self.station_ids is None):
            raise ValueError("Supply either station_id or station_ids")
        if self.station_ids is not None:
            if len(set(self.station_ids)) != len(self.station_ids):
                raise ValueError("Station IDs must be unique")
            self.station_ids.sort()
        return self


class Proposal(Record):
    station_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    stage: Stage
    reason: Body
    mark_ids: list[Short] = Field(min_length=1, max_length=20)


class ImportMark(Record):
    mark: Mark
    source: Short


class RoundAttempt(HistoricalAttempt):
    exam_id: Literal[""] = ""


class RoundMark(Mark):
    attempt_id: Literal[""] = ""


class RoundReview(Record):
    attempt: RoundAttempt
    source: Short
    mark: RoundMark

    @model_validator(mode="before")
    @classmethod
    def reject_studio_attribution(cls, value):
        if isinstance(value, dict):
            for field in ("attempt", "mark"):
                record = value.get(field)
                if isinstance(record, dict) and str(record.get("teacher", "")).strip().lower() == "studio":
                    raise ValueError(f"Round imports reject Studio attribution for the {field}. "
                                     "Studio attribution is local to the person's installation.")
        return value


class RoundExam(Record):
    exam: Exam
    reviews: list[RoundReview] = Field(min_length=1, max_length=20)


class RoundImport(Record):
    source: Short
    exams: list[RoundExam] = Field(min_length=1, max_length=20)
    lessons: list[Deposit] = Field(default_factory=list, max_length=40)


class ImportCase(Record):
    exam: Exam
    run_id: str = ""
    suite: str = ""
    case: str = ""


class Undo(Record):
    token: Short


class RoundRef(Record):
    name: Annotated[str, Field(min_length=1, max_length=60)] = Field(description="The round, by its name.")


class RoundPair(Record):
    before: Annotated[str, Field(min_length=1, max_length=60)]
    after: Annotated[str, Field(min_length=1, max_length=60)]


class RoundFile(RoundRef):
    path: Annotated[str, Field(min_length=1, max_length=1000)] = Field(description="A file left by `python -m src.dojo.practicals sit --out`.")


class RoundStart(RoundRef):
    house: Annotated[str, Field(min_length=1, max_length=1000)] = Field(description="The folder of a practice house (docs/DOJO-PRACTICALS.md).")
    endpoint_id: Short
    model: Short
    language: Language = "es"
    group: Literal["", "practice", "reserved"] = Field(default="", description="Empty for both. The reserved group only measures: no lesson comes from it.")
    subject: Annotated[str, Field(max_length=40)] = ""
    errands: list[StationId] = Field(default_factory=list, max_length=100, description="Only these errands, by id.")


class ExamRef(Record):
    exam_id: Short


class Compare(ExamRef):
    attempt_ids: list[Short] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def validate_pair(self):
        if self.attempt_ids[0] == self.attempt_ids[1]:
            raise ValueError("Select two different attempts")
        return self


class AttemptRef(Record):
    attempt_id: Short


def localized(value: Copy, language: Language) -> str:
    if isinstance(value, str):
        return value
    return value.get(language) or value.get("en") or value.get("es") or ""
