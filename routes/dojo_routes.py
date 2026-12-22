"""Studio and MCP share the Dojo catalogue and teacher operations."""
from difflib import unified_diff
import logging
from statistics import fmean
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.routing import APIRoute

from core.middleware import is_agent_channel, require_admin
from src import instincts, studio_lessons
from src.auth_helpers import storage_owner_for_request
from src.chat_bridges.turn import resolve_owner
from src.contracts.base import now_iso
from src.dojo import images, models, runner, sources, store, teacher
from src.dojo.knowledge import Knowledge
from src.dojo.practicals import desk
from src.owner_identity import auth_disabled, effective_storage_owner

logger = logging.getLogger(__name__)


def _teacher(request):
    agent = getattr(request.state, "dojo_teacher", "")
    if agent:
        return {"teacher": "agent", "teacher_id": agent}
    channel = is_agent_channel(request) or getattr(request.state, "api_token", False)
    return {"teacher": "agent" if channel else "studio"}


def _hub_attribution(request):
    return _teacher(request) if getattr(request.state, "dojo_teacher", "") else {}


def _owner(request):
    if getattr(request.state, "dojo_teacher", ""):
        owner = effective_storage_owner(None) if auth_disabled() else resolve_owner()
        if not owner:
            raise HTTPException(403, "A local account is required")
        return owner
    if not getattr(request.state, "api_token", False):
        require_admin(request)
    owner = storage_owner_for_request(request)
    if not owner and is_agent_channel(request):
        owner = resolve_owner()
    if not owner:
        raise HTTPException(403, "A local account is required")
    return owner


def _reliability_average(marks):
    scores = [mark[name] for mark in marks for name in models.RELIABILITY_DIMENSIONS if mark.get(name) is not None]
    return round(fmean(scores), 2) if scores else None


def _mark_view(mark):
    return {**mark, "reliability_average": _reliability_average([mark])}


def _attempt_view(attempt):
    return {key: value for key, value in attempt.items()
            if key not in {"answer", "tool_calls", "usage", "studio_lessons"}}


def _mark(db, owner, body, teacher, source=""):
    attempt = store.require(db, owner, "attempt", body.attempt_id)
    if attempt["status"] == "running":
        raise store.Conflict("The attempt is still running")
    if not source and body.not_applicable:
        exam = store.require(db, owner, "exam", attempt["exam_id"])
        if exam.get("tools"):
            raise HTTPException(422, "Reviews of exams with declared tools require all four reliability scores")
    if source and not attempt.get("historical"):
        raise store.Conflict("Imported grades require an imported attempt")
    if source:
        for row in store.rows(db, owner, "mark", parent=body.attempt_id):
            if row.get("source") == source:
                if any(row[key] != value for key, value in body.model_dump().items()):
                    raise store.Conflict("This grade source was already imported with different data")
                return {"record": _mark_view(row), "undo": None}
    result = store.insert(db, owner, "mark", {
        **body.model_dump(), **teacher, "source": source,
    }, parent=body.attempt_id)
    return {**result, "record": _mark_view(result["record"])}


def _history(db, owner, body, attribution):
    store.require(db, owner, "exam", body.exam_id)
    for row in store.rows(db, owner, "attempt", parent=body.exam_id):
        if row.get("source_key") == body.source_key:
            if any(row.get(key, False if key == "coached" else None) != value
                   for key, value in body.model_dump().items()):
                raise store.Conflict("This source was already imported with different data")
            return {"record": row, "undo": None}
    return store.insert(db, owner, "attempt", {
        **body.model_dump(), **attribution, "historical": True, "tool_calls": [], "checks": [],
    }, parent=body.exam_id)


def _publish_lesson(db, owner, body, attribution, knowledge, published, *, import_once=False):
    ident, data = uuid4().hex, body.model_dump()
    station_ids = store.lesson_station_ids(data)
    available = {exam["station_id"] for exam in store.rows(db, owner, "exam")}
    if missing := sorted(set(station_ids) - available):
        raise store.Missing("Unknown lesson stations: " + ", ".join(missing))
    if import_once:
        for row in store.rows(db, owner, "lesson"):
            if (store.lesson_station_ids(row) == station_ids and row["evidence"] == data["evidence"]
                    and row["title"] == data["title"]):
                if any(row[field] != data[field] for field in ("instruction", "reason", "destination")):
                    raise store.Conflict("This lesson source was already imported with different data")
                return {"record": row, "undo": None}
    data["destination_id"] = knowledge.publish(owner, ident, data)
    data["destination_fingerprint"] = store.fingerprint(data["instruction"])
    published.append(data)
    data["destination_fingerprint"] = store.fingerprint(knowledge.read(owner, data))
    return store.insert(db, owner, "lesson", {**data, **attribution}, ident=ident)


def _round_records(db, owner, body, attribution, knowledge, published):
    records = []
    exams = []
    for item in body.exams:
        exam = store.create_exam(db, owner, item.exam, teacher=attribution, import_once=True)
        exam_id = exam["record"]["id"]
        exams.append(exam_id)
        records.append(exam)
        for review in item.reviews:
            attempt = _history(db, owner, review.attempt.model_copy(update={"exam_id": exam_id}), attribution)
            attempt_id = attempt["record"]["id"]
            mark = _mark(db, owner, review.mark.model_copy(update={"attempt_id": attempt_id}),
                         attribution, review.source)
            records.extend((attempt, mark))
    for item in body.lessons:
        records.append(_publish_lesson(db, owner, item, attribution, knowledge, published, import_once=True))
    return {
        "exams": exams,
        "members": [item["record"]["id"] for item in records if item["undo"]],
        "references": [item["record"]["id"] for item in records],
    }


class DojoRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                worker_token_file = getattr(request.app.state, "dojo_worker_token_file", None)
                if worker_token_file is not None:
                    await run_in_threadpool(teacher.authenticate_hub_teacher, request,
                                            worker_token_file=worker_token_file)
                elif auth_disabled() and teacher.uses_hub_bearer(request):
                    await run_in_threadpool(teacher.authenticate_hub_teacher, request)
                return await handler(request)
            except runner.ModelUnavailable as exc:
                raise HTTPException(409, {
                    "code": exc.reason, "message": str(exc), "reason": runner.UNAVAILABLE[exc.reason],
                    "endpoint_status": exc.endpoint_status,
                }) from exc
            except images.BadImage as exc:
                raise HTTPException(422, str(exc)) from exc
            except desk.RoundError as exc:
                raise HTTPException(exc.status, {"message": str(exc), "reason": exc.says}) from exc
            except store.Missing as exc:
                raise HTTPException(404, str(exc)) from exc
            except store.Conflict as exc:
                raise HTTPException(409, str(exc)) from exc

        return handle


def _change_studio_lesson(operation, body):
    status, result = studio_lessons.call("POST", operation, body)
    if status == 200 and isinstance(result, dict):
        return result
    if status == 409:
        raise store.Conflict("The studio lesson has changed since this action")
    if status == 400 and isinstance(result, dict):
        raise HTTPException(400, result.get("error", "Invalid lesson action"))
    raise HTTPException(503, "The shared studio lessons are unavailable.")


def setup_dojo_routes(skills_manager, memory_manager, memory_vector):
    router = APIRouter(prefix="/api/dojo", tags=["dojo"], route_class=DojoRoute)
    knowledge = Knowledge(skills_manager, memory_manager, memory_vector)

    def index_lessons(owner, published):
        for record in published:
            try:
                knowledge.index_memory(owner, record)
            except Exception:
                logger.warning("Could not index a saved Dojo lesson", exc_info=True)

    def read_overview(owner):
        with store.read_transaction() as db:
            exams = [store.public_exam(item) for item in store.rows(db, owner, "exam")]
            attempts = [_attempt_view(attempt) for attempt in store.rows(db, owner, "attempt")]
            marks = [_mark_view(mark) for mark in store.rows(db, owner, "mark")]
            lessons = store.rows(db, owner, "lesson")
            proposals = store.rows(db, owner, "proposal")
            grades = store.rows(db, owner, "grade")
        status, shared = studio_lessons.call() if studio_lessons.applies_to(owner) else (None, None)
        studio = shared.get("lessons") if status == 200 and isinstance(shared, dict) else None
        return {"exams": exams, "attempts": attempts, "marks": marks,
                "lessons": knowledge.lesson_views(owner, lessons),
                "studio_lessons": studio, "studio_lesson_limit": studio_lessons.CORRECTION_LIMIT,
                "proposals": proposals, "grades": grades}

    @router.get("")
    async def overview(request: Request):
        owner = await run_in_threadpool(_owner, request)
        result = await run_in_threadpool(read_overview, owner)
        return {**result, "models": await runner.models(owner)}

    @router.get("/summary")
    def summary(request: Request):
        return {"exams": store.exam_count(_owner(request))}

    @router.get("/attempts/{attempt_id}")
    def detail(attempt_id: str, request: Request):
        with store.read_transaction() as db:
            return store.require(db, _owner(request), "attempt", attempt_id)

    @router.get("/images/{digest}")
    def exam_image(digest: str, request: Request):
        owner = _owner(request)
        with store.read_transaction() as db:
            if not any(store.has_image(exam, digest) for exam in store.rows(db, owner, "exam")):
                raise store.Missing("Dojo image does not exist")
        data, mime = images.load(store.images_dir(), digest)
        return Response(data, media_type=mime, headers={
            "Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
        })

    @router.get("/exams/{exam_id}/key")
    def exam_key(exam_id: str, request: Request):
        owner = _owner(request)
        with store.read_transaction() as db:
            exam = store.require(db, owner, "exam", exam_id)
            return {"exam_id": exam_id, "trap": exam.get("trap"), "answer_key": exam.get("answer_key")}

    @router.post("/compare")
    def compare(body: models.Compare, request: Request):
        owner = _owner(request)
        with store.read_transaction() as db:
            store.require(db, owner, "exam", body.exam_id)
            attempts = []
            answers = []
            for ident in body.attempt_ids:
                attempt = store.require(db, owner, "attempt", ident)
                if attempt["exam_id"] != body.exam_id:
                    raise store.Conflict("Both attempts must belong to the selected exam revision")
                if attempt["status"] == "running":
                    raise store.Conflict("Wait for both attempts to finish before comparing")
                marks = [_mark_view(mark) for mark in store.rows(db, owner, "mark", parent=ident)]
                attempts.append({**_attempt_view(attempt), "marks": marks})
                answers.append(attempt.get("answer"))

        before, after = answers
        diff = None
        if isinstance(before, str) and isinstance(after, str):
            diff = list(unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                     fromfile=body.attempt_ids[0], tofile=body.attempt_ids[1], lineterm=""))
        return {"exam_id": body.exam_id, "attempts": attempts, "answer_diff": diff}

    @router.post("/exams", status_code=201)
    def create(body: models.Exam, request: Request):
        with store.transaction() as db:
            result = store.create_exam(db, _owner(request), body, teacher=_hub_attribution(request))
        return {**result, "record": store.public_exam(result["record"])}

    @router.post("/benchmarks", status_code=201)
    async def import_benchmark(body: models.ImportCase, request: Request):
        owner = _owner(request)
        private = None
        try:
            if body.run_id and not (body.suite or body.case):
                exam = await sources.skill_case(body.run_id, body.exam)
            elif body.suite and body.case and not body.run_id:
                exam, private = await sources.benchmark_case(body.suite, body.case, body.exam)
            else:
                raise HTTPException(422, "Supply either a skill test run or a model benchmark suite and case")
        except (httpx.HTTPError, KeyError) as exc:
            raise HTTPException(502, "The benchmark source did not return the expected record") from exc
        with store.transaction() as db:
            result = store.create_exam(db, owner, exam, benchmark=private, teacher=_hub_attribution(request))
        return {**result, "record": store.public_exam(result["record"])}

    @router.post("/attempts", status_code=202)
    async def launch(body: models.Launch, request: Request):
        owner = _owner(request)
        route = await runner.model_route(owner, body.endpoint_id, body.model)
        selected = None if body.lesson_ids is None else set(body.lesson_ids)
        shared = []
        if selected is None or any(isinstance(ident, int) for ident in selected):
            shared = await run_in_threadpool(instincts.tutor_lessons, owner)
        with store.transaction() as db:
            exam = store.require(db, owner, "exam", body.exam_id)
            if not exam["runnable"]:
                raise store.Conflict("This revision is a historical record. Create a runnable revision with fixed inputs.")
            lessons = [item for item in store.rows(db, owner, "lesson")
                       if exam["station_id"] in store.lesson_station_ids(item)]
            if selected is not None:
                lessons = [item for item in lessons if item["id"] in selected]
                shared = [item for item in shared if item["evidence"][0]["message_id"] in selected]
            context, delivered = knowledge.for_attempt(owner, lessons, shared, exam["language"])
            if selected is not None:
                received = set(delivered["lesson_ids"]) | {item["message_id"] for item in delivered["studio_lessons"]}
                if selected - received:
                    raise HTTPException(422, "Select active lessons from this station or the shared studio lessons")
            result = store.insert(db, owner, "attempt", {
                **body.model_dump(exclude={"lesson_ids"}), **_hub_attribution(request), **delivered,
                "status": "running", "historical": False, "tool_calls": [], "checks": [], "started_at": now_iso(),
            }, parent=body.exam_id)
        runner.start(owner, result["record"]["id"], exam, route, context)
        return result

    @router.post("/attempts/{attempt_id}/stop", status_code=202)
    async def stop(attempt_id: str, request: Request):
        with store.transaction() as db:
            store.require(db, _owner(request), "attempt", attempt_id)
        runner.stop(attempt_id)
        return {"stopping": attempt_id}

    @router.post("/history/attempts", status_code=201)
    def history(body: models.HistoricalAttempt, request: Request):
        with store.transaction() as db:
            return _history(db, _owner(request), body, _hub_attribution(request))

    @router.post("/history/marks", status_code=201)
    def history_mark(body: models.ImportMark, request: Request):
        with store.transaction() as db:
            attribution = _hub_attribution(request) or {"teacher": "source"}
            return _mark(db, _owner(request), body.mark, attribution, body.source)

    @router.post("/history/rounds", status_code=201)
    def import_round(body: models.RoundImport, request: Request):
        owner = _owner(request)
        attribution = _teacher(request)
        if attribution["teacher"] == "studio":
            attribution = {"teacher": "source"}
        published = []
        digest = store.fingerprint(body.model_dump())
        try:
            with store.transaction() as db:
                for row in store.rows(db, owner, "round"):
                    if row["source"] == body.source:
                        if row["fingerprint"] != digest:
                            raise store.Conflict("This round source was already imported with different data")
                        return {"record": row, "undo": store.undo_token(db, owner, row["id"]), "reused": True}
                records = _round_records(db, owner, body, attribution, knowledge, published)
                result = store.insert(db, owner, "round", {
                    "source": body.source, "fingerprint": digest, **attribution, **records,
                })
        except Exception:
            for record in reversed(published):
                knowledge.withdraw(owner, record)
            raise
        index_lessons(owner, published)
        return {**result, "reused": False}

    @router.post("/marks", status_code=201)
    def mark(body: models.ReviewMark, request: Request):
        with store.transaction() as db:
            return _mark(db, _owner(request), body, _teacher(request))

    @router.post("/lessons", status_code=201)
    def lesson(body: models.Deposit, request: Request):
        owner = _owner(request)
        if body.destination == "rule" and len(body.instruction) > studio_lessons.CORRECTION_LIMIT:
            raise HTTPException(422, f"A rule lesson can use up to {studio_lessons.CORRECTION_LIMIT} characters. "
                                     "Publish a longer lesson as a library skill.")
        published = []
        with store.transaction() as db:
            result = _publish_lesson(db, owner, body, _teacher(request), knowledge, published)
        index_lessons(owner, published)
        return result

    @router.post("/studio-lessons/{message_id}/withdraw")
    def withdraw_studio_lesson(message_id: int, request: Request):
        _owner(request)
        if _teacher(request)["teacher"] != "studio":
            raise HTTPException(403, "Withdraw shared lessons in Studio")
        if not 1 <= message_id < 2**63:
            raise HTTPException(422, "Choose a lesson by its message ID")
        return _change_studio_lesson("/withdraw", {"message_id": message_id})

    @router.post("/proposals", status_code=201)
    def propose(body: models.Proposal, request: Request):
        owner = _owner(request)
        with store.transaction() as db:
            marks = []
            for ident in dict.fromkeys(body.mark_ids):
                mark = store.require(db, owner, "mark", ident)
                attempt = store.require(db, owner, "attempt", mark["attempt_id"])
                exam = store.require(db, owner, "exam", attempt["exam_id"])
                if exam["station_id"] != body.station_id:
                    raise store.Conflict("All evidence must come from the proposed station")
                marks.append(mark)
            return store.insert(db, owner, "proposal", {
                **body.model_dump(), **_teacher(request), "reliability_average": _reliability_average(marks),
            })

    @router.post("/proposals/{proposal_id}/apply", status_code=201)
    def apply(proposal_id: str, request: Request):
        owner = _owner(request)
        if _teacher(request)["teacher"] != "studio":
            raise HTTPException(403, "Confirm grade changes in Studio")
        with store.transaction() as db:
            proposal = store.require(db, owner, "proposal", proposal_id)
            if store.rows(db, owner, "grade", parent=proposal_id):
                raise store.Conflict("This proposal has already been applied")
            station = proposal["station_id"]
            prior = next((row for row in store.rows(db, owner, "grade") if row["station_id"] == station), None)
            before = prior["stage"] if prior else "observe"
            return store.insert(db, owner, "grade", {"station_id": station, "stage": proposal["stage"],
                "previous_stage": before, "reason": proposal["reason"], "mark_ids": proposal["mark_ids"],
                "reliability_average": proposal.get("reliability_average")},
                parent=proposal_id)

    # -- errands in a practice house (src/dojo/practicals) -------------------------------------------------------------------------
    @router.get("/rounds")
    async def rounds(request: Request):
        owner = await run_in_threadpool(_owner, request)
        return {**await run_in_threadpool(desk.overview), "models": await runner.models(owner)}

    @router.get("/rounds/{name}")
    def round_detail(name: str, request: Request):
        _owner(request)
        return desk.one(name)

    @router.post("/rounds/compare")
    def round_compare(body: models.RoundPair, request: Request):
        _owner(request)
        return desk.compared(body.before, body.after)

    @router.post("/rounds", status_code=202)
    async def round_start(body: models.RoundStart, request: Request):
        owner = await run_in_threadpool(_owner, request)
        route = await runner.model_route(owner, body.endpoint_id, body.model)
        row = await run_in_threadpool(lambda: desk.start(
            body.name, house=body.house, url=route[0], model=route[1], language=body.language, group=body.group, subject=body.subject, ids=body.errands))
        return {"record": {"id": row["name"], **row}}

    @router.post("/rounds/{name}/stop", status_code=202)
    def round_stop(name: str, request: Request):
        _owner(request)
        return {"record": {"id": name, **desk.stop(name)}}

    @router.post("/rounds/bring", status_code=201)
    def round_bring(body: models.RoundFile, request: Request):
        _owner(request)
        row = desk.bring(body.name, body.path)
        return {"record": {"id": row["name"], **row}, "undo": "round:" + row["name"]}

    @router.post("/rounds/{name}/remove")
    def round_remove(name: str, request: Request):
        _owner(request)
        desk.remove(name)
        return {"record": {"id": name}, "undo": "round:" + name}

    @router.post("/undo")
    def undo(body: models.Undo, request: Request):
        owner = _owner(request)
        if body.token.startswith("round:"):
            name = body.token.removeprefix("round:")
            # What was removed comes back; what was brought is taken away.
            return {"record": {"id": name, **(desk.remove(name) if desk.exists(name) else desk.restore(name))}}
        if "." in body.token:
            if _teacher(request)["teacher"] != "studio":
                raise HTTPException(403, "Restore shared lessons in Studio")
            return _change_studio_lesson("/undo", {"token": body.token})
        with store.transaction() as db:
            lessons = []
            result = store.undo(db, owner, body.token, withdraw_lesson=lessons.append)
            for record in lessons:
                knowledge.check_withdraw(owner, record)
            for record in lessons:
                knowledge.withdraw(owner, record)
            return result

    return router
