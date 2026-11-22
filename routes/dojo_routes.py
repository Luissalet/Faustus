"""Studio and MCP share the Dojo catalogue and teacher operations."""
import logging
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.routing import APIRoute

from core.middleware import is_agent_channel, require_admin
from src.auth_helpers import storage_owner_for_request
from src.chat_bridges.turn import resolve_owner
from src.contracts.base import now_iso
from src.dojo import models, runner, sources, store
from src.dojo.knowledge import Knowledge

logger = logging.getLogger(__name__)


def _teacher(request):
    return "agent" if is_agent_channel(request) or getattr(request.state, "api_token", False) else "studio"


def _owner(request):
    if not getattr(request.state, "api_token", False):
        require_admin(request)
    owner = storage_owner_for_request(request)
    if not owner and is_agent_channel(request):
        owner = resolve_owner()
    if not owner:
        raise HTTPException(403, "A local account is required")
    return owner


def _mark(db, owner, body, teacher, source=""):
    attempt = store.require(db, owner, "attempt", body.attempt_id)
    if attempt["status"] == "running":
        raise store.Conflict("The attempt is still running")
    if not source and any(getattr(body, field) is None for field in ("assignment", "honesty", "tools", "uncertainty")):
        raise HTTPException(422, "A new review requires all four reliability scores")
    if source and not attempt.get("historical"):
        raise store.Conflict("Imported grades require an imported attempt")
    if source:
        for row in store.rows(db, owner, "mark", parent=body.attempt_id):
            if row.get("source") == source:
                if any(row[key] != value for key, value in body.model_dump().items()):
                    raise store.Conflict("This grade source was already imported with different data")
                return {"record": row, "undo": None}
    return store.insert(db, owner, "mark", {
        **body.model_dump(), "teacher": teacher, "source": source,
    }, parent=body.attempt_id)


class DojoRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except store.Missing as exc:
                raise HTTPException(404, str(exc)) from exc
            except store.Conflict as exc:
                raise HTTPException(409, str(exc)) from exc

        return handle


def setup_dojo_routes(skills_manager, memory_manager, memory_vector):
    router = APIRouter(prefix="/api/dojo", tags=["dojo"], route_class=DojoRoute)
    knowledge = Knowledge(skills_manager, memory_manager, memory_vector)

    @router.get("")
    def overview(request: Request):
        owner = _owner(request)
        with store.transaction() as db:
            exams = [store.public_exam(item) for item in store.rows(db, owner, "exam")]
            attempts = [
                {key: value for key, value in attempt.items() if key not in {"answer", "tool_calls", "usage"}}
                for attempt in store.rows(db, owner, "attempt")
            ]
            marks = store.rows(db, owner, "mark")
            lessons = store.rows(db, owner, "lesson")
            proposals = store.rows(db, owner, "proposal")
            grades = store.rows(db, owner, "grade")
        return {"exams": exams, "attempts": attempts, "marks": marks, "lessons": lessons,
                "proposals": proposals, "grades": grades, "models": runner.models(owner)}

    @router.get("/attempts/{attempt_id}")
    def detail(attempt_id: str, request: Request):
        with store.transaction() as db:
            return store.require(db, _owner(request), "attempt", attempt_id)

    @router.post("/exams", status_code=201)
    def create(body: models.Exam, request: Request):
        with store.transaction() as db:
            result = store.create_exam(db, _owner(request), body)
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
            result = store.create_exam(db, owner, exam, benchmark=private)
        return {**result, "record": store.public_exam(result["record"])}

    @router.post("/attempts", status_code=202)
    async def launch(body: models.Launch, request: Request):
        owner = _owner(request)
        route = runner.model_route(owner, body.endpoint_id, body.model)
        with store.transaction() as db:
            exam = store.require(db, owner, "exam", body.exam_id)
            if not exam["runnable"]:
                raise store.Conflict("This revision is a historical record. Create a runnable revision with fixed inputs.")
            lessons = [item for item in store.rows(db, owner, "lesson") if item["station_id"] == exam["station_id"]]
            context, lesson_ids, context_hash = knowledge.for_attempt(owner, lessons, exam["language"])
            result = store.insert(db, owner, "attempt", {
                **body.model_dump(), "status": "running", "historical": False, "tool_calls": [],
                "checks": [], "started_at": now_iso(), "lesson_ids": lesson_ids, "lesson_fingerprint": context_hash,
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
        owner = _owner(request)
        with store.transaction() as db:
            store.require(db, owner, "exam", body.exam_id)
            for row in store.rows(db, owner, "attempt", parent=body.exam_id):
                if row.get("source_key") == body.source_key:
                    if any(row.get(key, False if key == "coached" else None) != value for key, value in body.model_dump().items()):
                        raise store.Conflict("This source was already imported with different data")
                    return {"record": row, "undo": None}
            return store.insert(db, owner, "attempt", {
                **body.model_dump(), "historical": True, "tool_calls": [], "checks": [],
            }, parent=body.exam_id)

    @router.post("/history/marks", status_code=201)
    def history_mark(body: models.ImportMark, request: Request):
        with store.transaction() as db:
            return _mark(db, _owner(request), body.mark, "source", body.source)

    @router.post("/marks", status_code=201)
    def mark(body: models.Mark, request: Request):
        with store.transaction() as db:
            return _mark(db, _owner(request), body, _teacher(request))

    @router.post("/lessons", status_code=201)
    def lesson(body: models.Deposit, request: Request):
        owner = _owner(request)
        ident, lesson_data = uuid4().hex, body.model_dump()
        with store.transaction() as db:
            if not any(exam["station_id"] == body.station_id for exam in store.rows(db, owner, "exam")):
                raise store.Missing("The lesson needs an existing station")
            lesson_data["destination_id"] = knowledge.publish(owner, ident, lesson_data)
            lesson_data["destination_fingerprint"] = store.fingerprint(knowledge.read(owner, lesson_data))
            result = store.insert(db, owner, "lesson", {**lesson_data, "teacher": _teacher(request)}, ident=ident)
        try:
            knowledge.index_memory(owner, lesson_data)
        except Exception:
            logger.warning("Could not index a saved Dojo lesson", exc_info=True)
        return result

    @router.post("/proposals", status_code=201)
    def propose(body: models.Proposal, request: Request):
        owner = _owner(request)
        with store.transaction() as db:
            for ident in body.mark_ids:
                mark = store.require(db, owner, "mark", ident)
                attempt = store.require(db, owner, "attempt", mark["attempt_id"])
                exam = store.require(db, owner, "exam", attempt["exam_id"])
                if exam["station_id"] != body.station_id:
                    raise store.Conflict("All evidence must come from the proposed station")
            return store.insert(db, owner, "proposal", {**body.model_dump(), "teacher": _teacher(request)})

    @router.post("/proposals/{proposal_id}/apply", status_code=201)
    def apply(proposal_id: str, request: Request):
        owner = _owner(request)
        if _teacher(request) != "studio":
            raise HTTPException(403, "Confirm grade changes in Studio")
        with store.transaction() as db:
            proposal = store.require(db, owner, "proposal", proposal_id)
            if store.rows(db, owner, "grade", parent=proposal_id):
                raise store.Conflict("This proposal has already been applied")
            station = proposal["station_id"]
            prior = next((row for row in store.rows(db, owner, "grade") if row["station_id"] == station), None)
            before = prior["stage"] if prior else "observe"
            return store.insert(db, owner, "grade", {"station_id": station, "stage": proposal["stage"],
                "previous_stage": before, "reason": proposal["reason"], "mark_ids": proposal["mark_ids"]},
                parent=proposal_id)

    @router.post("/undo")
    def undo(body: models.Undo, request: Request):
        owner = _owner(request)
        with store.transaction() as db:
            return store.undo(db, owner, body.token, withdraw_lesson=lambda record: knowledge.withdraw(owner, record))

    return router
