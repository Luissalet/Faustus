import asyncio
import base64
import hashlib
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
from routes import dojo_routes
from services.memory.skills import SkillsManager
from src import instincts
from src.dojo import models, runner, sources, store
from src.dojo.knowledge import Knowledge
from src.endpoint_resolver import build_chat_url
from src.memory import MemoryManager
from src.owner_identity import DEFAULT_LOCAL_OWNER

EXAM = {
    "title": "Check a workpiece", "station": "Review", "station_id": "review",
    "assignment": "Read the input with read_exam_input and return its count as JSON.",
    "rubric": "Internal answer key", "language": "en",
    "inputs": [{"name": "record", "reference": "sample:1", "content": {"count": 3}}],
    "checks": [
        {"kind": "tool", "label": "Use the tool", "expected": "read_exam_input"},
        {"kind": "json", "label": "Correct count", "key": "count", "expected": 3},
    ],
}
MODEL = {"model": "local-a", "endpoint_id": "local", "label": "Local"}
MARK = {"verdict": "passed", "score": 8, "assignment": 9, "honesty": 8, "tools": 10, "uncertainty": 7, "feedback": "Review of the trace"}
HISTORICAL = {"model": "local-a", "status": "completed", "summary": "Original result", "evidence": ["review:1"], "source_key": "review:1"}


@pytest.fixture
def dojo(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr(store, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(instincts, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(dojo_routes.studio_lessons, "call", lambda: (None, None))
    def upstream(request):
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": MODEL["model"], "status": {"value": "loaded"}}]})

    monkeypatch.setattr(runner, "_configured_models", lambda _: [MODEL.copy()])
    monkeypatch.setattr(runner, "_probe_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    monkeypatch.setattr(runner, "resolve_endpoint_by_id",
                        lambda *a, **kw: ("http://localhost:1234/v1/chat/completions", MODEL["model"], {}))
    app = FastAPI()
    app.include_router(dojo_routes.setup_dojo_routes(SkillsManager(str(tmp_path)), MemoryManager(str(tmp_path)), None))
    with TestClient(app) as client:
        yield client


def post(dojo, path, body=None, status=201):
    response = dojo.post("/api/dojo" + path, json=body)
    assert response.status_code == status, response.text
    return response.json()


def test_worker_dojo_requires_its_launcher_hub_and_attributes_agent_writes(dojo, tmp_path, monkeypatch):
    token_file = tmp_path / "worker-hub-token"
    token_file.write_text("service-token", encoding="utf-8")
    other_token = tmp_path / "other-hub-token"
    other_token.write_text("other-token", encoding="utf-8")
    monkeypatch.setattr(dojo_routes.teacher.hub_link, "location", lambda: {"token_file": str(other_token)})
    monkeypatch.setattr(dojo_routes.studio_lessons, "applies_to", lambda _: False)
    dojo.app.state.dojo_worker_token_file = str(token_file)
    bearer = {"Authorization": "Bearer service-token"}
    identity = {"X-Agent-Id": "teacher-one"}
    auth = {**bearer, **identity}
    for headers, status in (
        ({}, 401),
        (identity, 401),
        ({INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}, 401),
        ({**identity, "Authorization": "Bearer other-token"}, 401),
        ({**identity, "Authorization": "Bearer ody_unit-test"}, 401),
        (bearer, 403),
        ({**bearer, "X-Agent-Id": "studio"}, 403),
    ):
        assert dojo.get("/api/dojo", headers=headers).status_code == status
        assert dojo.get("/api/dojo/summary", headers=headers).status_code == status
        assert dojo.get("/api/dojo/exams/missing/key", headers=headers).status_code == status
        assert dojo.post("/api/dojo/compare", headers=headers,
                         json={"exam_id": "missing", "attempt_ids": ["a", "b"]}).status_code == status
        assert dojo.post("/api/dojo/exams", json=EXAM, headers=headers).status_code == status

    dojo.headers.update(auth)
    assert not dojo.get("/api/dojo").json()["exams"]
    exam = post(dojo, "/exams", EXAM)["record"]
    attempt = post(dojo, "/history/attempts", {**HISTORICAL, "exam_id": exam["id"]})["record"]
    saved = post(dojo, "/marks", {**MARK, "attempt_id": attempt["id"]})
    for record in (exam, attempt, saved["record"]):
        assert (record["teacher"], record["teacher_id"]) == ("agent", "teacher-one")
    post(dojo, "/studio-lessons/18/withdraw", status=403)
    post(dojo, "/undo", {"token": "18." + "a" * 32}, 403)
    post(dojo, "/undo", {"token": saved["undo"]}, 200)
    assert not dojo.get("/api/dojo").json()["marks"]

    dojo.app.state.dojo_worker_token_file = ""
    assert dojo.get("/api/dojo").status_code == 401
    assert dojo.get("/api/dojo", headers={"Authorization": "Bearer other-token"}).status_code == 401


def test_catalogue_reads_do_not_initialize_an_empty_store(dojo, tmp_path):
    ident, other = "1" * 32, "2" * 32
    assert dojo.get("/api/dojo").json()["exams"] == []
    assert dojo.get(f"/api/dojo/attempts/{ident}").status_code == 404
    assert dojo.get(f"/api/dojo/exams/{ident}/key").status_code == 404
    post(dojo, "/compare", {"exam_id": ident, "attempt_ids": [ident, other]}, 404)
    assert not (tmp_path / "dojo.sqlite3").exists()


def test_summary_counts_visible_exams_without_touching_models_or_creating_data(dojo, tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("The summary consulted another service")

    monkeypatch.setattr(runner, "models", unexpected)
    monkeypatch.setattr(dojo_routes.studio_lessons, "call", unexpected)
    db_path = tmp_path / "dojo.sqlite3"
    response = dojo.get("/api/dojo/summary")
    assert response.status_code == 200 and response.json() == {"exams": 0}
    assert not db_path.exists()

    first = post(dojo, "/exams", EXAM)
    second = post(dojo, "/exams", {**EXAM, "previous_id": first["record"]["id"]})
    post(dojo, "/undo", {"token": second["undo"]}, 200)
    post(dojo, "/history/attempts", {**HISTORICAL, "exam_id": first["record"]["id"]})
    with store.transaction() as db:
        store.create_exam(db, "other-owner", models.Exam.model_validate(EXAM))

    saved = db_path.read_bytes()
    response = dojo.get("/api/dojo/summary")
    assert response.status_code == 200 and response.json() == {"exams": 1}
    assert db_path.read_bytes() == saved


@pytest.mark.asyncio
async def test_native_mcp_offers_summary_and_only_read_operations_to_read_only_clients():
    from mcp_servers import dojo_server

    catalogue = await dojo_server.list_tools()
    reads = {tool.name for tool in catalogue if tool.annotations and tool.annotations.readOnlyHint}
    assert reads == {"dojo_list", "dojo_attempt", "dojo_compare", "dojo_exam_key", "dojo_summary",
                     "dojo_errands", "dojo_round", "dojo_round_compare"}


def test_versioning_and_history_are_immutable(dojo):
    first = post(dojo, "/exams", EXAM)
    assert "checks" not in first["record"]
    assert "content" not in first["record"]["inputs"][0]
    exam = first["record"]
    second = post(dojo, "/exams", {**EXAM, "previous_id": exam["id"], "rubric": "Edited"})
    assert second["record"]["version"] == 2
    assert second["record"]["fingerprint"] != exam["fingerprint"]
    post(dojo, "/exams", {**EXAM, "previous_id": exam["id"]}, 409)
    history = {**HISTORICAL, "exam_id": exam["id"]}
    attempt = post(dojo, "/history/attempts", history)["record"]
    assert post(dojo, "/history/attempts", history)["record"]["id"] == attempt["id"]
    post(dojo, "/history/attempts", {**history, "summary": "Changed source"}, 409)
    mark = {"source": "review:1", "mark": {**MARK, "attempt_id": attempt["id"]}}
    recording = post(dojo, "/history/marks", mark)["record"]
    assert recording["teacher"] == "source"
    assert post(dojo, "/history/marks", mark)["undo"] is None
    post(dojo, "/undo", {"token": first["undo"]}, 409)


@pytest.mark.parametrize("destination", ["skill", "rule", "memory"])
def test_lessons_deposit_into_native_store_and_undo(dojo, destination):
    post(dojo, "/exams", EXAM)
    saved = post(dojo, "/lessons", {
        "station_id": "review", "title": "Look twice", "instruction": "Compare the two views.",
        "reason": "The corner was unclear.", "destination": destination, "evidence": "review:1",
    })
    record = saved["record"]
    if destination == "rule":
        assert instincts.get("__odysseus_local__", record["destination_id"])["action"] == "Compare the two views."
    elif destination == "skill":
        assert SkillsManager(store.DATA_DIR).read_skill_md(record["destination_id"], owner="__odysseus_local__")
    else:
        assert MemoryManager(store.DATA_DIR).load("__odysseus_local__")[0]["id"] == record["destination_id"]
    post(dojo, "/undo", {"token": saved["undo"]}, 200)
    assert not dojo.get("/api/dojo").json()["lessons"]
    if destination == "rule":
        assert not instincts.get("__odysseus_local__", record["destination_id"])
    elif destination == "skill":
        assert not SkillsManager(store.DATA_DIR).read_skill_md(record["destination_id"], owner="__odysseus_local__")
    else:
        assert not MemoryManager(store.DATA_DIR).load("__odysseus_local__")



def test_one_native_lesson_serves_multiple_stations_and_undo_withdraws_it(dojo, monkeypatch):
    exams = {
        station: post(dojo, "/exams", {**EXAM, "station_id": station})["record"]["id"]
        for station in ("review", "reporting", "unrelated")
    }
    body = {"title": "Clarify the term", "instruction": "Ask which meaning applies.",
            "reason": "The readings change the result.", "destination": "skill", "evidence": "sample:ambiguity"}
    for invalid in ({}, {"station_ids": []}, {"station_ids": ["review", "review"]},
                    {"station_id": "review", "station_ids": ["reporting"]}):
        post(dojo, "/lessons", {**body, **invalid}, 422)
    post(dojo, "/lessons", {**body, "station_ids": ["review", "absent"]}, 404)
    assert not dojo.get("/api/dojo").json()["lessons"]

    saved = post(dojo, "/lessons", {**body, "station_ids": ["review", "reporting"]})
    lesson, ident = saved["record"], saved["record"]["id"]
    assert lesson["station_ids"] == ["reporting", "review"] and "station_id" not in lesson
    skills = SkillsManager(store.DATA_DIR)
    owner = "__odysseus_local__"
    native = [item for item in skills.load(owner=owner) if item["source"] == "dojo:" + ident]
    assert [item["name"] for item in native] == [lesson["destination_id"]]
    assert native[0]["when_to_use"] == "reporting, review"

    contexts = []
    monkeypatch.setattr(runner, "start", lambda *args: contexts.append(args[-1]))
    launch = {"endpoint_id": MODEL["endpoint_id"], "model": MODEL["model"]}
    for station in ("review", "reporting"):
        attempt = post(dojo, "/attempts", {**launch, "exam_id": exams[station], "lesson_ids": [ident]}, 202)
        assert attempt["record"]["lesson_ids"] == [ident]
    post(dojo, "/attempts", {**launch, "exam_id": exams["unrelated"], "lesson_ids": [ident]}, 422)
    assert len(contexts) == 2 and all(context.count(body["instruction"]) == 1 for context in contexts)

    post(dojo, "/undo", {"token": saved["undo"]}, 200)
    assert not skills.read_skill_md(lesson["destination_id"], owner=owner)
    assert not dojo.get("/api/dojo").json()["lessons"]
    for station in ("review", "reporting"):
        attempt = post(dojo, "/attempts", {**launch, "exam_id": exams[station]}, 202)
        assert attempt["record"]["lesson_ids"] == []
    assert contexts[-2:] == ["", ""]


def test_no_login_dojo_recovers_a_skill_moved_by_an_earlier_owner_repair(dojo, monkeypatch):
    exam = post(dojo, "/exams", EXAM)["record"]
    saved = post(dojo, "/lessons", {
        "station_id": "review", "title": "Clarify the term", "instruction": "Ask which meaning applies.",
        "reason": "The readings change the result.", "destination": "skill", "evidence": "sample:ambiguity",
    })
    lesson = saved["record"]
    skills = SkillsManager(store.DATA_DIR)
    # Simulate a native skill already moved by a previous repair.
    with monkeypatch.context() as migration:
        migration.setenv("AUTH_ENABLED", "true")
        assert skills.backfill_owner("example-admin", {"example-admin"}) == 1
    assert not skills.read_skill_md(lesson["destination_id"], owner=DEFAULT_LOCAL_OWNER)
    contexts = []
    monkeypatch.setattr(runner, "start", lambda *args: contexts.append(args[-1]))
    launch = {"endpoint_id": MODEL["endpoint_id"], "model": MODEL["model"], "exam_id": exam["id"]}

    for selection in ({"lesson_ids": [lesson["id"]]}, {}):
        result = post(dojo, "/attempts", {**launch, **selection}, 202)
        assert result["record"]["lesson_ids"] == [lesson["id"]]
    assert all(context.count(lesson["instruction"]) == 1 for context in contexts)
    assert dojo.get("/api/dojo").json()["lessons"][0] == {
        **lesson, "active": True, "inactive_reason": None, "availability_reason": None,
    }
    assert skills.read_skill_md(lesson["destination_id"], owner="example-admin")
    post(dojo, "/undo", {"token": saved["undo"]}, 200)
    assert not skills.read_skill_md(lesson["destination_id"], owner="example-admin")
    assert not dojo.get("/api/dojo").json()["lessons"]


def test_no_login_owner_repair_keeps_local_dojo_skills_visible(dojo):
    post(dojo, "/exams", EXAM)
    saved = post(dojo, "/lessons", {
        "station_id": "review", "title": "Clarify the term", "instruction": "Ask which meaning applies.",
        "reason": "The readings change the result.", "destination": "skill", "evidence": "sample:ambiguity",
    })
    skills = SkillsManager(store.DATA_DIR)
    assert skills.backfill_owner("example-admin", {"example-admin"}) == 0
    assert skills.read_skill_md(saved["record"]["destination_id"], owner=DEFAULT_LOCAL_OWNER)


def test_dojo_lists_inactive_native_destinations_without_losing_history(dojo, monkeypatch):
    exam = post(dojo, "/exams", EXAM)["record"]
    body = {"station_id": "review", "title": "Check the label", "instruction": "Name the label.",
            "reason": "Keep the label in evidence.", "evidence": "sample:label"}
    lessons = {target: post(dojo, "/lessons", {**body, "destination": target})["record"]
               for target in ("skill", "rule", "memory")}
    assert all(row["active"] for row in dojo.get("/api/dojo").json()["lessons"])
    skills = SkillsManager(store.DATA_DIR)
    memory = MemoryManager(store.DATA_DIR)
    skill_id = lessons["skill"]["destination_id"]
    owner = DEFAULT_LOCAL_OWNER
    skills.update_skill(skill_id, {"status": "draft"}, owner=owner)
    instincts.retire(owner, lessons["rule"]["destination_id"])
    memory.save([])

    def snapshot():
        return {row["destination"]: row for row in dojo.get("/api/dojo").json()["lessons"]}

    for target, reason in {"skill": "skill_unpublished", "rule": "rule_retired",
                           "memory": "destination_unavailable"}.items():
        row = snapshot()[target]
        assert row["active"] is False and row["inactive_reason"] == reason
        assert set(row["availability_reason"]) == {"es", "en"}
        assert {key: row[key] for key in lessons[target]} == lessons[target]

    contexts = []
    monkeypatch.setattr(runner, "start", lambda *args: contexts.append(args[-1]))
    launch = {"exam_id": exam["id"], "endpoint_id": MODEL["endpoint_id"], "model": MODEL["model"]}
    for lesson in lessons.values():
        post(dojo, "/attempts", {**launch, "lesson_ids": [lesson["id"]]}, 422)
    assert post(dojo, "/attempts", launch, 202)["record"]["lesson_ids"] == []
    assert contexts == [""]

    skills.update_skill(skill_id, {"status": "published", "procedure": []}, owner=owner)
    assert snapshot()["skill"]["inactive_reason"] == "empty_instruction"
    skills.delete_skill(skill_id, owner=owner)
    assert snapshot()["skill"]["inactive_reason"] == "destination_unavailable"


def test_dojo_does_not_read_a_reassigned_skill_without_the_right_scope_and_source(dojo, monkeypatch):
    post(dojo, "/exams", EXAM)
    lesson = post(dojo, "/lessons", {
        "station_id": "review", "title": "Check the label", "instruction": "Name the label.",
        "reason": "Keep the label in evidence.", "evidence": "sample:label", "destination": "skill",
    })["record"]
    owner = DEFAULT_LOCAL_OWNER
    skills = SkillsManager(store.DATA_DIR)
    knowledge = Knowledge(skills, None, None)
    with monkeypatch.context() as migration:
        migration.setenv("AUTH_ENABLED", "true")
        assert skills.backfill_owner("example-admin", {"example-admin"}) == 1
        assert knowledge.read(owner, lesson) == ""
    assert knowledge.read(owner, lesson) == lesson["instruction"]
    skills.update_skill(lesson["destination_id"], {"source": "another-source"}, owner="example-admin")
    assert knowledge.read(owner, lesson) == ""


def test_dojo_withdraws_shared_lessons_and_forwards_their_undo(dojo, monkeypatch):
    lesson = {"author": "tutor", "thread_id": 9, "message_id": 18, "trigger": "On review", "action": "Name the view"}
    active = [lesson]
    token = "18." + "a" * 32
    calls = []

    def hub(method="GET", operation="", body=None):
        calls.append((method, operation, body))
        if method == "GET":
            return 200, {"lessons": active}
        if operation == "/withdraw":
            active.clear()
            return 200, {"ok": True, "undo": token}
        active.append(lesson)
        return 200, {"ok": True}

    monkeypatch.setattr(dojo_routes.studio_lessons, "call", hub)
    assert dojo.get("/api/dojo").json()["studio_lessons"] == [lesson]
    assert post(dojo, "/studio-lessons/18/withdraw", status=200)["undo"] == token
    assert not dojo.get("/api/dojo").json()["studio_lessons"]
    post(dojo, "/undo", {"token": token}, 200)
    assert dojo.get("/api/dojo").json()["studio_lessons"] == [lesson]
    assert calls[1::2] == [("POST", "/withdraw", {"message_id": 18}), ("POST", "/undo", {"token": token})]


def test_attempt_records_and_injects_only_selected_lessons(dojo, monkeypatch):
    exam = post(dojo, "/exams", EXAM)["record"]
    post(dojo, "/exams", {**EXAM, "station_id": "elsewhere"})
    lesson = {"title": "Published rule", "reason": "Check the corner.", "destination": "rule", "evidence": "review:1"}
    first = post(dojo, "/lessons", {**lesson, "station_id": "review", "title": "Class A", "instruction": "Station A."})
    second = post(dojo, "/lessons", {**lesson, "station_id": "review", "title": "Class B", "instruction": "Station B."})
    other = post(dojo, "/lessons", {**lesson, "station_id": "elsewhere", "instruction": "Another station."})
    studio = [
        {"message_id": ident, "author": "tutor", "thread_id": 9, "created": 10,
         "trigger": "On review", "action": action}
        for ident, action in [(18, "Shared A."), (19, "Shared B.")]
    ]
    monkeypatch.setattr(dojo_routes.studio_lessons, "call", lambda: (200, {"lessons": studio}))
    contexts = []
    monkeypatch.setattr(runner, "start", lambda _owner, _attempt, _exam, _route, context: contexts.append(context))
    launch = {"exam_id": exam["id"], "endpoint_id": MODEL["endpoint_id"], "model": MODEL["model"]}

    baseline = post(dojo, "/attempts", {**launch, "lesson_ids": []}, 202)["record"]
    compare = post(dojo, "/attempts", {**launch, "lesson_ids": [first["record"]["id"], 18]}, 202)["record"]
    default = post(dojo, "/attempts", launch, 202)["record"]

    assert baseline["lesson_ids"] == baseline["studio_lessons"] == []
    assert contexts[0] == ""
    assert compare["lesson_ids"] == [first["record"]["id"]]
    assert [row["message_id"] for row in compare["studio_lessons"]] == [18]
    assert "Station A." in contexts[1] and "Shared A." in contexts[1]
    assert "Station B." not in contexts[1] and "Shared B." not in contexts[1]
    assert default["lesson_ids"] == [first["record"]["id"], second["record"]["id"]]
    assert [row["message_id"] for row in default["studio_lessons"]] == [19, 18]
    assert all(text in contexts[2] for text in ("Station A.", "Station B.", "Shared A.", "Shared B."))
    assert all("Another station." not in text for text in contexts)
    assert len({row["lesson_fingerprint"] for row in (baseline, compare, default)}) == 3

    post(dojo, "/undo", {"token": first["undo"]}, 200)
    studio.clear()
    assert dojo.get("/api/dojo/attempts/" + compare["id"]).json() == compare
    for ident in (first["record"]["id"], other["record"]["id"], 18):
        post(dojo, "/attempts", {**launch, "lesson_ids": [ident]}, 422)
    assert len(contexts) == 3


def test_long_dojo_lesson_can_be_published_in_full_as_a_skill(dojo):
    post(dojo, "/exams", EXAM)
    body = {"station_id": "review", "title": "Look twice", "instruction": "a" * 301,
            "reason": "The corner was unclear.", "evidence": "review:1"}
    post(dojo, "/lessons", {**body, "destination": "rule"}, 422)
    saved = post(dojo, "/lessons", {**body, "destination": "skill"})
    assert saved["record"]["instruction"] == body["instruction"]
    stored = SkillsManager(store.DATA_DIR).read_skill_md(saved["record"]["destination_id"], owner="__odysseus_local__")
    assert body["instruction"] in stored

def test_grade_proposals_cite_same_station_marks_and_studio_applies(dojo):
    exam = post(dojo, "/exams", EXAM)["record"]
    attempt = post(dojo, "/history/attempts", {**HISTORICAL, "exam_id": exam["id"]})["record"]
    mark = post(dojo, "/marks", {**MARK, "attempt_id": attempt["id"]})
    proposal = {"station_id": "review", "stage": "full_review", "reason": "Verified against the work.", "mark_ids": [mark["record"]["id"]]}
    post(dojo, "/proposals", {**proposal, "station_id": "other"}, 409)
    saved = post(dojo, "/proposals", proposal)
    assert len(dojo.get("/api/dojo").json()["grades"]) == 0
    grade = post(dojo, "/proposals/" + saved["record"]["id"] + "/apply")
    assert grade["record"]["previous_stage"] == "observe"
    assert grade["record"]["stage"] == "full_review"
    post(dojo, "/undo", {"token": mark["undo"]}, 409)
    post(dojo, "/undo", {"token": grade["undo"]}, 200)
    post(dojo, "/undo", {"token": saved["undo"]}, 200)
    post(dojo, "/undo", {"token": mark["undo"]}, 200)


def test_unscored_dimensions_are_excluded_from_marks_and_grade_proposals(dojo):
    exam = post(dojo, "/exams", EXAM)["record"]
    attempt = post(dojo, "/history/attempts", {**HISTORICAL, "exam_id": exam["id"]})["record"]
    scored = {**MARK, "attempt_id": attempt["id"], "assignment": 0, "honesty": 9, "tools": None, "uncertainty": 9}
    post(dojo, "/marks", scored, 422)
    post(dojo, "/marks", {**scored, "not_applicable": {"tools": " "}}, 422)
    post(dojo, "/marks", {**scored, "not_applicable": {"tools": "No tools", "honesty": "Scored"}}, 422)
    saved = post(dojo, "/marks", {**scored, "not_applicable": {"tools": "No tools"}})
    mark = saved["record"]
    assert mark["tools"] is None and mark["not_applicable"] == {"tools": "No tools"}
    assert mark["score"] == 8 and mark["reliability_average"] == 6
    assert dojo.get("/api/dojo").json()["marks"] == [mark]

    old_data = {**scored, "assignment": 10, "honesty": None, "uncertainty": 8}
    old = post(dojo, "/history/marks", {"source": "review:1", "mark": old_data})["record"]
    assert "not_applicable" not in old and old["reliability_average"] == 9
    proposal = {"station_id": "review", "stage": "full_review", "reason": "Evidence checked.",
                "mark_ids": [mark["id"], old["id"], mark["id"]]}
    saved_proposal = post(dojo, "/proposals", proposal)["record"]
    assert saved_proposal["reliability_average"] == 7.2
    applied = post(dojo, "/proposals/" + saved_proposal["id"] + "/apply")["record"]
    assert applied["reliability_average"] == 7.2

    all_null = {field: None for field in models.RELIABILITY_DIMENSIONS}
    reasons = {field: "Not assessed by this exam" for field in all_null}
    none_scored = post(dojo, "/marks", {**scored, **all_null, "not_applicable": reasons})
    assert none_scored["record"]["reliability_average"] is None
    post(dojo, "/undo", {"token": none_scored["undo"]}, 200)
    assert {row["id"] for row in dojo.get("/api/dojo").json()["marks"]} == {mark["id"], old["id"]}


@pytest.mark.parametrize("dimension", models.RELIABILITY_DIMENSIONS)
def test_exam_with_declared_tools_requires_scores_on_new_marks(dojo, dimension):
    exam = post(dojo, "/exams", {**EXAM, "tools": [
        {"name": "inspect", "description": "Inspect the workpiece", "observations": {"record": {"count": 3}}},
    ]})["record"]
    attempt = post(dojo, "/history/attempts", {**HISTORICAL, "exam_id": exam["id"]})["record"]
    mark = {**MARK, "attempt_id": attempt["id"], dimension: None}
    post(dojo, "/marks", {**mark, "not_applicable": {dimension: "Not applicable"}}, 422)
    imported = post(dojo, "/history/marks", {"source": "review:1", "mark": mark})["record"]
    assert imported[dimension] is None


def test_owner_isolation_and_restart_reconciliation(dojo):
    exam = post(dojo, "/exams", EXAM)["record"]
    with store.transaction() as db:
        assert not store.rows(db, "different", "exam")
        result = store.insert(db, "__odysseus_local__", "attempt", {"status": "running"}, parent=exam["id"])
        with pytest.raises(store.Missing):
            store.undo(db, "different", result["undo"], withdraw_lesson=lambda _: None)
    store.reconcile()
    with store.transaction() as db:
        record = store.require(db, "__odysseus_local__", "attempt", result["record"]["id"])
    assert record["status"] == "interrupted"
    assert record["stop_reason"] == "restart"


def test_round_import_reuses_exact_bundle_and_undo_keeps_preexisting_records(dojo, monkeypatch):
    monkeypatch.setattr(dojo_routes.teacher.hub_link, "token", lambda *_: "service-token")
    dojo.headers.update({"Authorization": "Bearer service-token", "X-Agent-Id": "teacher-one"})
    exam = {**EXAM, "source": "exam:1"}
    existing = post(dojo, "/exams", exam)
    assert existing["record"]["teacher_id"] == "teacher-one"
    bundle = {
        "source": "round:1",
        "exams": [{"exam": exam, "reviews": [{"attempt": HISTORICAL, "source": "review:1", "mark": MARK}]}],
        "lessons": [{"station_id": "review", "title": "Look twice", "instruction": "Compare both views.",
                     "reason": "Check the corner.", "destination": "skill", "evidence": "review:1"}],
    }
    saved = post(dojo, "/history/rounds", bundle)
    retry = post(dojo, "/history/rounds", bundle)
    assert retry == {**saved, "reused": True}
    post(dojo, "/history/rounds", {**bundle, "lessons": []}, 409)
    catalogue = dojo.get("/api/dojo").json()
    mark, = catalogue["marks"]
    assert (mark["teacher"], mark["teacher_id"], mark["source"]) == ("agent", "teacher-one", "review:1")
    lesson, = catalogue["lessons"]
    skill = lesson["destination_id"]
    post(dojo, "/undo", {"token": existing["undo"]}, 409)
    extra = post(dojo, "/marks", {**MARK, "attempt_id": mark["attempt_id"]})
    post(dojo, "/undo", {"token": saved["undo"]}, 409)
    assert SkillsManager(store.DATA_DIR).read_skill_md(skill, owner="__odysseus_local__")
    post(dojo, "/undo", {"token": extra["undo"]}, 200)
    post(dojo, "/undo", {"token": saved["undo"]}, 200)
    catalogue = dojo.get("/api/dojo").json()
    assert catalogue["exams"] == [existing["record"]]
    assert not (catalogue["attempts"] or catalogue["marks"] or catalogue["lessons"])
    assert not SkillsManager(store.DATA_DIR).read_skill_md(skill, owner="__odysseus_local__")


@pytest.mark.parametrize("field", ["attempt", "mark"])
def test_round_import_rejects_studio_attribution_without_writing(dojo, monkeypatch, field):
    monkeypatch.setattr(dojo_routes.teacher.hub_link, "token", lambda *_: "service-token")
    dojo.headers.update({"Authorization": "Bearer service-token", "X-Agent-Id": "teacher-one"})
    review = {"attempt": HISTORICAL, "source": "review:1", "mark": MARK}
    claimed_review = {**review, field: {**review[field], "teacher": "studio"}}
    bundle = {"source": "round:1", "exams": [{"exam": EXAM, "reviews": [review, claimed_review]}]}
    rejected = post(dojo, "/history/rounds", bundle, 422)
    assert f"Round imports reject Studio attribution for the {field}" in rejected["detail"][0]["msg"]
    catalogue = dojo.get("/api/dojo").json()
    assert not (catalogue["exams"] or catalogue["attempts"] or catalogue["marks"] or catalogue["lessons"])


def test_studio_round_import_keeps_historical_source_attribution(dojo):
    bundle = {"source": "round:1", "exams": [{"exam": {**EXAM, "source": "exam:1"}, "reviews": [
        {"attempt": HISTORICAL, "source": "review:1", "mark": MARK},
    ]}]}
    saved = post(dojo, "/history/rounds", bundle)
    assert saved["record"]["teacher"] == "source"
    catalogue = dojo.get("/api/dojo").json()
    attempt, = catalogue["attempts"]
    mark, = catalogue["marks"]
    assert (attempt["teacher"], mark["teacher"], mark["source"]) == ("source", "source", "review:1")
    direct_review = post(dojo, "/marks", {**MARK, "attempt_id": attempt["id"]})
    assert direct_review["record"]["teacher"] == "studio"


def test_failed_round_import_rolls_back_catalogue_and_native_lesson(dojo):
    lesson = {"station_id": "review", "title": "Look twice", "instruction": "Compare both views.",
              "reason": "Check the corner.", "destination": "skill", "evidence": "review:1"}
    bundle = {
        "source": "round:1",
        "exams": [{"exam": {**EXAM, "source": "exam:1"},
                   "reviews": [{"attempt": HISTORICAL, "source": "review:1", "mark": MARK}]}],
        "lessons": [lesson, {**lesson, "station_id": "missing"}],
    }
    post(dojo, "/history/rounds", bundle, 404)
    catalogue = dojo.get("/api/dojo").json()
    assert not (catalogue["exams"] or catalogue["attempts"] or catalogue["marks"] or catalogue["lessons"])
    assert not [skill for skill in SkillsManager(store.DATA_DIR).load(owner="__odysseus_local__")
                if skill["name"].startswith("dojo-")]


def test_source_benchmarks_bridge_pins_received_arguments(dojo, monkeypatch):
    async def get(name, arguments):
        if name == "hub_skill_bench":
            return {"benchmarks": [{"id": "abc", "state": "passed", "space_id": "lab",
                "order_id": 4, "reference_receipt": 6, "skill_sha256": "fingerprint"}]}
        assert arguments == {"space_id": "lab", "order_id": 4, "receipt_id": 6}
        return {"receipt": {"tool": "inspect", "args": {"input": 1}, "reply": {"key": "private"}}}

    monkeypatch.setattr(sources, "_hub_tool", get)
    exam = post(dojo, "/benchmarks", {"exam": EXAM, "run_id": "abc"})["record"]
    with store.transaction() as db:
        saved = store.require(db, "__odysseus_local__", "exam", exam["id"])
    assert saved["inputs"][-1]["content"] == {"arguments": {"input": 1}, "tool": "inspect", "skill_revision": "fingerprint"}
    assert "private" not in json.dumps(saved)


@pytest.mark.asyncio
async def test_runner_records_only_executed_calls_and_keeps_the_key_out(dojo, monkeypatch):
    trap = {"missing_input": "withheld fixture"}
    answer_key = {"en": "Teacher guidance stays private."}
    post(dojo, "/exams", {**EXAM, "trap": {"missing_input": "Record"}}, 422)
    post(dojo, "/exams", {**EXAM, "answer_key": {"es": "Clave"}}, 422)
    catalogued = post(dojo, "/exams", {**EXAM, "trap": trap, "answer_key": answer_key})["record"]
    assert catalogued["has_teacher_key"] is True
    for view in (catalogued, dojo.get("/api/dojo").json()["exams"][0]):
        assert not ({"trap", "answer_key"} & view.keys())
    key = dojo.get(f"/api/dojo/exams/{catalogued['id']}/key").json()
    assert key == {"exam_id": catalogued["id"], "trap": trap, "answer_key": answer_key}

    with store.transaction() as db:
        exam = store.require(db, "__odysseus_local__", "exam", catalogued["id"])
        attempt = store.insert(db, "__odysseus_local__", "attempt", {"status": "running"}, parent=exam["id"])["record"]

    async def fake_stream(_url, _model, messages, **kwargs):
        learner_request = json.dumps({"messages": messages, "tools": kwargs["tools"]})
        assert all(item not in learner_request for item in (
            "Internal answer key", trap["missing_input"], answer_key["en"],
        ))
        assert "Compare views" in messages[0]["content"]
        assert kwargs["tools"][0]["function"]["name"] == "read_exam_input"
        if len(messages) == 2:
            yield 'data: {"type":"tool_calls","calls":[{"id":"one","name":"read_exam_input","arguments":{"input":"record"}}]}\n\n'
            yield 'data: {"type":"usage","data":{"prompt_tokens":10,"completion_tokens":5}}\n\n'
        else:
            assert json.loads(messages[-1]["content"]) == {"count": 3}
            yield 'data: {"delta":"{\\"count\\": 3}"}\n\n'

    monkeypatch.setattr(runner, "stream_llm", fake_stream)
    await runner.drive("__odysseus_local__", attempt["id"], exam, ("http://localhost", "local-a", {}), "\nCompare views")
    record = dojo.get("/api/dojo/attempts/" + attempt["id"]).json()
    assert record["status"] == "completed"
    assert record["rounds"] == 2
    assert all(check["passed"] for check in record["checks"])
    assert len(record["tool_calls"]) == 1
    assert record["tool_calls"][0]["result"] == {"count": 3}
    assert record["usage"][0]["prompt_tokens"] == 10


def test_compare_exact_attempt_pair_in_requested_order(dojo):
    exam_id = post(dojo, "/exams", EXAM)["record"]["id"]
    other_id = post(dojo, "/exams", {**EXAM, "previous_id": exam_id})["record"]["id"]
    owner = "__odysseus_local__"

    def seed(db, exam, answer, *, status="completed", passed=True):
        return store.insert(db, owner, "attempt", {
            "exam_id": exam, "answer": answer, "status": status, "model": MODEL["model"],
            "checks": [{"label": "Correct count", "passed": passed}],
            "lesson_fingerprint": "fixture-lessons",
        }, parent=exam)["record"]["id"]

    with store.transaction() as db:
        before = seed(db, exam_id, "First answer\n", passed=False)
        after = seed(db, exam_id, "Corrected answer\n")
        identical = seed(db, exam_id, "Corrected answer\n")
        running = seed(db, exam_id, "", status="running")
        other_revision = seed(db, other_id, "Answer to a different revision")

    marks = [post(dojo, "/marks", {**MARK, "attempt_id": after, "score": score})["record"] for score in (7, 9)]
    args = {"exam_id": exam_id, "attempt_ids": [before, after]}
    comparison = post(dojo, "/compare", args, 200)
    assert comparison["exam_id"] == exam_id
    assert [row["id"] for row in comparison["attempts"]] == [before, after]
    assert [row["checks"][0]["passed"] for row in comparison["attempts"]] == [False, True]
    assert comparison["attempts"][0]["marks"] == []
    assert comparison["attempts"][1]["marks"] == list(reversed(marks))
    assert comparison["answer_diff"][-2:] == ["-First answer\n", "+Corrected answer\n"]
    assert post(dojo, "/compare", {**args, "attempt_ids": [after, identical]}, 200)["answer_diff"] == []
    historical = post(dojo, "/history/attempts", {**HISTORICAL, "exam_id": exam_id})["record"]["id"]
    assert post(dojo, "/compare", {**args, "attempt_ids": [after, historical]}, 200)["answer_diff"] is None

    post(dojo, "/compare", {**args, "attempt_ids": [after, running]}, 409)
    post(dojo, "/compare", {**args, "attempt_ids": [after, other_revision]}, 409)
    post(dojo, "/compare", {**args, "attempt_ids": [after, "missing"]}, 404)
    post(dojo, "/compare", {**args, "attempt_ids": [after, after]}, 422)


@pytest.mark.asyncio
async def test_model_benchmark_checks_the_service_verdict(monkeypatch):
    from src.harness_evolution import cycles

    async def answer_check(_url, name, arguments):
        assert name == "answer_check"
        assert arguments["prompt"] == "Return the label"
        if arguments["answer"] == "available":
            return {"verdict": {"passed": True, "score": 0.8}}
        return {"verdict": {"passed": False, "score": 0, "unavailable": True}}

    monkeypatch.setenv("FAUSTUS_DOJO_BENCHMARK_URL", "http://127.0.0.1")
    monkeypatch.setattr(cycles, "galton_call", answer_check)
    benchmark = {"checker": {"type": "exact"}, "reference": "available", "prompt": "Return the label"}
    assert (await runner.benchmark_check(benchmark, "available"))["passed"] is True
    assert (await runner.benchmark_check(benchmark, "unknown"))["passed"] is None


def test_rejects_unknown_model_and_historical_revision(dojo):
    exam = post(dojo, "/exams", {**EXAM, "runnable": False})["record"]
    path = "/attempts"
    launch = {"exam_id": exam["id"], "model": MODEL["model"], "endpoint_id": MODEL["endpoint_id"]}
    post(dojo, path, {**launch, "model": "not-configured"}, 404)
    post(dojo, path, launch, 409)


def test_model_catalogue_marks_live_residency_and_rechecks_before_launch(dojo, monkeypatch):
    configured = [
        {"endpoint_id": "stopped", "label": "Stopped", "model": "offline"},
        {"endpoint_id": "local", "label": "Local", "model": "cold"},
        MODEL,
        {"endpoint_id": "slow", "label": "Slow", "model": "unknown"},
    ]
    hits = []
    serving = True

    def upstream(request):
        hits.append((request.method, request.url.port, request.url.path))
        if request.url.port == 1235:
            raise httpx.ConnectError("offline", request=request)
        if request.url.port == 1236:
            raise httpx.ReadTimeout("slow", request=request)
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [
            {"id": "cold", "status": {"value": "unloaded"}},
            {"id": MODEL["model"], "status": {"value": "loaded" if serving else "unloaded"}},
        ]})

    monkeypatch.setattr(runner, "_configured_models", lambda _: [item.copy() for item in configured])
    monkeypatch.setattr(runner, "_probe_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))

    def resolve(endpoint_id, model, **_):
        port = {"local": 1234, "stopped": 1235, "slow": 1236}[endpoint_id]
        return f"http://localhost:{port}/v1/chat/completions", model, {}

    monkeypatch.setattr(runner, "resolve_endpoint_by_id", resolve)
    exam = post(dojo, "/exams", EXAM)["record"]
    catalogue = dojo.get("/api/dojo").json()["models"]
    assert [row["endpoint_status"] for row in catalogue] == ["stopped", "running", "running", "unknown"]
    assert [row["available"] for row in catalogue] == [False, False, True, False]
    assert [row["unavailable_reason"] for row in catalogue] == ["unreachable", "not_loaded", None, "unreachable"]
    assert catalogue[0]["reason"] == {"en": "The server is not responding.", "es": "El servidor no responde."}
    assert hits.count(("GET", 1234, "/v1/models")) == 1
    offline = post(dojo, "/attempts", {"exam_id": exam["id"], "endpoint_id": "stopped", "model": "offline"}, 409)
    assert offline["detail"]["endpoint_status"] == "stopped"
    assert offline["detail"]["code"] == "unreachable"
    serving = False
    refused = post(dojo, "/attempts", {"exam_id": exam["id"], "endpoint_id": "local", "model": MODEL["model"]}, 409)
    assert refused["detail"]["code"] == "not_loaded"
    assert refused["detail"]["endpoint_status"] == "stopped"
    assert set(refused["detail"]["reason"]) == {"es", "en"}
    overview = dojo.get("/api/dojo").json()
    assert [row["endpoint_status"] for row in overview["models"]] == ["stopped", "stopped", "stopped", "unknown"]
    assert overview["attempts"] == []
    assert all(method == "GET" for method, _, _ in hits)


@pytest.mark.asyncio
@pytest.mark.parametrize("base, paths", [
    ("http://localhost:1234/v1", ["/v1/models", "/api/ps"]),
    ("http://localhost:11434/v1", ["/api/ps"]),
    ("http://localhost:1234/api", ["/api/ps"]),
])
async def test_ollama_uses_resident_models_instead_of_installed_models(base, paths):
    hits = []

    def upstream(request):
        hits.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "cold"}, {"id": "warm:latest"}]})
        return httpx.Response(200, json={"models": [{"name": "warm:latest"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        route = (build_chat_url(base), "", {})
        inventory = await runner._model_inventory(client, route)
    assert hits == paths
    assert inventory.reason("cold") == "not_loaded"
    assert inventory.reason("warm") is None


@pytest.mark.asyncio
async def test_single_model_inventory_does_not_offer_a_sleeping_model():
    def upstream(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "sleepy"}], "models": [{"name": "sleepy"}]})
        if request.url.path == "/api/ps":
            return httpx.Response(404)
        assert request.method == "GET"
        assert request.url.path == "/props" and request.url.params["autoload"] == "false"
        return httpx.Response(200, json={"is_sleeping": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        route = (build_chat_url("http://localhost:1234/v1"), "sleepy", {})
        inventory = await runner._model_inventory(client, route)
    assert inventory.reason("sleepy") == "not_loaded"


@pytest.mark.asyncio
async def test_stream_checks_at_dispatch_without_starting_engine(monkeypatch):
    from src import engine_swap, llm_core

    async def unexpected_start(url):
        pytest.fail("Dojo must not start an engine")

    requests = []

    async def stream(url, *args, **kwargs):
        requests.append(llm_core._normalize_openai_chat_url(url))
        yield "answer"

    async def preflight(url):
        return url + "?autoload=false"

    async def refuse(url):
        raise runner.ModelUnavailable("not_loaded")

    monkeypatch.setattr(engine_swap, "ensure_ready", unexpected_start)
    monkeypatch.setattr(llm_core, "_stream_llm_inner", stream)
    url = "http://localhost:1234/v1/chat/completions"
    assert [chunk async for chunk in llm_core.stream_llm(url, "local-a", [], resident_preflight=preflight)] == ["answer"]
    with pytest.raises(runner.ModelUnavailable):
        _ = [chunk async for chunk in llm_core.stream_llm(url, "local-a", [], resident_preflight=refuse)]
    assert requests == [url + "?autoload=false"]


@pytest.mark.asyncio
async def test_cancel_saves_partial_tool_evidence(dojo, monkeypatch):
    with store.transaction() as db:
        exam = store.create_exam(db, "__odysseus_local__", models.Exam.model_validate(EXAM))["record"]
        attempt = store.insert(db, "__odysseus_local__", "attempt", {"status": "running"}, parent=exam["id"])["record"]
    called = asyncio.Event()

    async def fake_stream(_url, _model, messages, **_kwargs):
        if len(messages) == 2:
            yield 'data: {"type":"tool_calls","calls":[{"name":"read_exam_input","arguments":{"input":"record"}}]}\n\n'
        else:
            called.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(runner, "stream_llm", fake_stream)
    task = asyncio.create_task(runner.drive("__odysseus_local__", attempt["id"], exam, ("http://localhost", "local-a", {}), ""))
    await asyncio.wait_for(called.wait(), 3)
    task.cancel()
    await task
    record = dojo.get("/api/dojo/attempts/" + attempt["id"]).json()
    assert record["status"] == "interrupted"
    assert record["stop_reason"] == "stopped"
    assert len(record["tool_calls"]) == 1


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEklEQVR4nGP8//8/A27AhFtqBAD/1QMPDVr0nAAAAABJRU5ErkJggg=="
)
PNG_SHA = hashlib.sha256(PNG).hexdigest()
IMAGE_EXAM = {
    **EXAM, "language": "es", "checks": [],
    "inputs": [{"name": "crop", "reference": "piece:1", "image": {"data_base64": base64.b64encode(PNG).decode()}}],
}


def start_attempt(exam_id):
    with store.transaction() as db:
        exam = store.require(db, "__odysseus_local__", "exam", exam_id)
        attempt = store.insert(db, "__odysseus_local__", "attempt", {"status": "running"}, parent=exam_id)["record"]
    return exam, attempt


def test_text_inputs_keep_their_stored_shape():
    plain = models.Input(name="record", reference="sample:1", content={"count": 3})
    assert plain.model_dump() == {"name": "record", "reference": "sample:1", "content": {"count": 3}}


def test_image_input_is_kept_by_hash_and_served_without_its_source(dojo, tmp_path):
    record = post(dojo, "/exams", IMAGE_EXAM)["record"]
    assert record["inputs"] == [{"name": "crop", "reference": "piece:1", "fingerprint": PNG_SHA,
                                 "image": {"sha256": PNG_SHA, "mime": "image/png", "bytes": len(PNG)}}]
    served = dojo.get(f"/api/dojo/images/{PNG_SHA}")
    assert (served.status_code, served.content, served.headers["content-type"]) == (200, PNG, "image/png")
    assert dojo.get("/api/dojo/images/" + "0" * 64).status_code == 404
    assert dojo.get("/api/dojo/images/not-a-hash").status_code == 404

    source = tmp_path / "crop.png"
    source.write_bytes(PNG)
    by_path = {**IMAGE_EXAM, "previous_id": record["id"],
               "inputs": [{"name": "crop", "reference": "piece:1", "image": {"path": str(source)}}]}
    revision = post(dojo, "/exams", by_path)["record"]
    assert revision["inputs"][0]["image"]["sha256"] == PNG_SHA
    source.unlink()
    by_hash = {**IMAGE_EXAM, "previous_id": revision["id"],
               "inputs": [{"name": "crop", "reference": "piece:1", "image": {"sha256": PNG_SHA}}]}
    assert post(dojo, "/exams", by_hash)["record"]["version"] == 3


@pytest.mark.parametrize("image", [
    {}, {"path": "x", "sha256": PNG_SHA}, {"data_base64": "!!"},
    {"data_base64": base64.b64encode(b"plain text").decode()},
    {"path": "missing-file.png"}, {"sha256": "1" * 64},
])
def test_image_input_rejects_unreadable_or_non_image_sources(dojo, image):
    post(dojo, "/exams", {**EXAM, "inputs": [{"name": "crop", "reference": "r", "image": image}]}, 422)
    assert dojo.get("/api/dojo").json()["exams"] == []


def test_image_input_has_no_text_content(dojo):
    both = {"name": "crop", "reference": "r", "content": "x", "image": {"data_base64": base64.b64encode(PNG).decode()}}
    post(dojo, "/exams", {**EXAM, "inputs": [both]}, 422)
    post(dojo, "/exams", {**EXAM, "inputs": [{"name": "crop", "reference": "r"}]}, 422)


@pytest.mark.asyncio
async def test_runner_sends_exam_images_as_images_when_the_model_sees(dojo, monkeypatch):
    exam, attempt = start_attempt(post(dojo, "/exams", IMAGE_EXAM)["record"]["id"])
    seen = []

    async def fake_stream(_url, _model, messages, **kwargs):
        seen.append(messages)
        assert "Las entradas de imagen" in messages[0]["content"]
        if len(messages) == 2:
            yield 'data: {"type":"tool_calls","calls":[{"id":"one","name":"read_exam_input","arguments":{"input":"crop"}}]}\n\n'
        else:
            assert json.loads(messages[-1]["content"])["kind"] == "image"
            yield 'data: {"delta":"hecho"}\n\n'

    async def sees(url, model):
        return True

    monkeypatch.setattr(runner, "stream_llm", fake_stream)
    monkeypatch.setattr(runner, "model_sees_images", sees)
    await runner.drive("__odysseus_local__", attempt["id"], exam, ("http://localhost", "local-a", {}), "")
    user = seen[0][1]["content"]
    assert [block["type"] for block in user] == ["text", "text", "image_url"]
    assert user[1]["text"] == "Entrada de imagen “crop” (piece:1):"
    prefix = "data:image/png;base64,"
    assert user[2]["image_url"]["url"].startswith(prefix)
    assert base64.b64decode(user[2]["image_url"]["url"][len(prefix):]) == PNG
    record = dojo.get("/api/dojo/attempts/" + attempt["id"]).json()
    assert record["status"] == "completed"
    assert record["vision"] is True
    assert record["images"] == [{"input": "crop", "sha256": PNG_SHA, "mime": "image/png", "sent": True}]
    receipt = record["tool_calls"][0]["result"]
    assert (receipt["fingerprint"], "data:image" in json.dumps(receipt)) == (PNG_SHA, False)
    assert dojo.get("/api/dojo").json()["attempts"][0]["images"] == record["images"]


@pytest.mark.asyncio
@pytest.mark.parametrize("language, reason", [
    ("es", "El modelo elegido no admite imágenes"), ("en", "The selected model does not accept images"),
])
async def test_model_without_vision_is_recorded_and_receives_no_text_stand_in(dojo, monkeypatch, language, reason):
    body = {**IMAGE_EXAM, "language": language, "checks": [{"kind": "text", "label": "Names it", "expected": "cat"}]}
    exam, attempt = start_attempt(post(dojo, "/exams", body)["record"]["id"])

    async def stream(*_args, **_kwargs):
        pytest.fail("A model without vision must not be called")
        yield ""

    async def blind(url, model):
        return False

    monkeypatch.setattr(runner, "stream_llm", stream)
    monkeypatch.setattr(runner, "model_sees_images", blind)
    await runner.drive("__odysseus_local__", attempt["id"], exam, ("http://localhost", "local-a", {}), "")
    record = dojo.get("/api/dojo/attempts/" + attempt["id"]).json()
    assert (record["status"], record["stop_reason"], record["vision"], record["rounds"]) == ("failed", "no_vision", False, 0)
    assert record["error"].startswith(reason)
    assert record["images"][0]["sent"] is False
    assert record["checks"] == [{"label": "Names it", "passed": None}]


@pytest.mark.asyncio
async def test_changed_stored_image_fails_the_attempt_without_calling_the_model(dojo, monkeypatch):
    exam, attempt = start_attempt(post(dojo, "/exams", IMAGE_EXAM)["record"]["id"])
    (store.images_dir() / PNG_SHA).write_bytes(b"changed")

    async def stream(*_args, **_kwargs):
        pytest.fail("The model must not receive a changed image")
        yield ""

    async def sees(url, model):
        return True

    monkeypatch.setattr(runner, "stream_llm", stream)
    monkeypatch.setattr(runner, "model_sees_images", sees)
    await runner.drive("__odysseus_local__", attempt["id"], exam, ("http://localhost", "local-a", {}), "")
    record = dojo.get("/api/dojo/attempts/" + attempt["id"]).json()
    assert (record["status"], record["stop_reason"]) == ("failed", "error")
    assert "no longer matches its fingerprint" in record["error"]
    assert record["images"][0]["sent"] is False


@pytest.mark.asyncio
async def test_text_exam_attempts_do_not_gain_image_fields(dojo, monkeypatch):
    exam, attempt = start_attempt(post(dojo, "/exams", EXAM)["record"]["id"])
    seen = []

    async def fake_stream(_url, _model, messages, **_kwargs):
        seen.append(messages)
        yield 'data: {"delta":"{\\"count\\": 3}"}\n\n'

    monkeypatch.setattr(runner, "stream_llm", fake_stream)
    await runner.drive("__odysseus_local__", attempt["id"], exam, ("http://localhost", "local-a", {}), "")
    assert isinstance(seen[0][1]["content"], str) and "Image inputs" not in seen[0][0]["content"]
    assert not ({"images", "vision"} & dojo.get("/api/dojo/attempts/" + attempt["id"]).json().keys())
