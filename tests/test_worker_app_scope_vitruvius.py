"""Production worker tool validation against Vitruvius result doubles."""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from types import SimpleNamespace

import pytest

from src import worker_app_scope, worker_file_scope
from src.tool_capabilities import ToolRunSecurityContext
from src.worker_vitruvius_scope import PROJECT_STATE_DIR, WorkerAppScopeError

TOOL = "mcp__agora__hub_call_app"
OWN = "a" * 16
OTHER = "b" * 16
TITLE = "Encargo del aprendiz · Prueba sintética"
REJECTED_CREATE = {
    "ok": False, "app": "vitruvius", "tool": "app_project_create", "status": 400, "contract": "shared",
    "code": "invalid", "error": "Project needs project.json, server.py, layout.html and pages/index.html",
}


def call(tool, **arguments):
    return {"app": "vitruvius", "tool": tool, "arguments": arguments}


@pytest.fixture
def launch(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fields = {
        "workspace": str(workspace), "read_paths": [], "write_paths": [], "read_files": [],
        "production": {"space_id": "estudio", "task_id": 37, "order_id": 6, "agent": "fixture-worker"},
        "apps": {"vitruvius": list(worker_app_scope._SUPPORTED["vitruvius"])},
    }
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure(fields, app_state_dir=workspace)
    return fields, workspace


def dispatch(fields):
    return worker_file_scope.connector_arguments(TOOL, fields)


def observe(sent, result, exit_code=0):
    worker_file_scope.current().apps.observe(
        sent, {"exit_code": exit_code, "structured_content": {"ok": True, "result": result}},
    )


def create():
    fields = call("app_project_create", name=TITLE)
    sent = dispatch(fields)
    observe(sent, {"id": OWN, "revision": "r1"})
    return sent


def model_project_notice():
    from src import agent_loop

    messages, _ = agent_loop._build_system_prompt(
        [{"role": "user", "content": "Continue the assigned task."}],
        "fixture", None, None, compact=True, suppress_local_context=True, suppress_skills=True,
        suppress_personal_memory=True,
    )
    return "\n".join(message["content"] for message in messages if message["role"] == "system")


@pytest.fixture
def execute_app(launch, monkeypatch):
    from src import tool_execution
    from src.mcp_manager import McpManager

    replies = []
    calls = []

    async def native_call(name, arguments, **_options):
        assert name == "hub_call_app"
        calls.append({key: arguments[key] for key in ("app", "tool", "arguments")})
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    manager = McpManager()
    manager._sessions["agora"] = SimpleNamespace(call_tool=native_call)
    manager._tools["agora"] = [{"name": "hub_call_app", "annotations": {"readOnlyHint": False}}]
    monkeypatch.setattr(manager, "_stdio_owner_alive", lambda _server: True)
    monkeypatch.setattr(manager, "_record_call_outcome", lambda *_args: None)
    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: manager)
    owner = launch[0]["production"]["agent"]
    monkeypatch.setattr(tool_execution, "owner_is_admin_or_single_user", lambda candidate: candidate == owner)

    async def execute(action):
        block = SimpleNamespace(tool_type=TOOL, content=json.dumps(action))
        _, result = await tool_execution.execute_tool_block(
            block, workspace=launch[0]["workspace"], owner=owner,
            security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
        )
        return result

    return execute, replies, calls


@pytest.fixture
def execute_create(execute_app):
    execute, replies, calls = execute_app

    async def create_project(**arguments):
        return await execute(call("app_project_create", name=TITLE, **arguments))

    return create_project, replies, calls


def test_launch_exposes_the_exact_scoped_tools(launch):
    supported = worker_file_scope.current().apps.tools["vitruvius"]
    assert supported == {
        "app_project_create", "app_project_get", "app_project_canvas_view", "app_project_canvas_act",
        "app_project_canvas_edit", "app_project_selection", "app_project_comments", "app_project_undo",
        "app_project_edit_source", "app_project_update", "app_project_preview", "app_project_render", "app_project_archive",
        "design_lint", "design_critique", "design_brief", "tokens_get", "page_check",
    }
    for tool in ("app_project_list", "app_project_delete", "app_project_export", "app_project_call",
                 "tokens_delete", "tokens_list", "render_preview", "tokens_generate",
                 "app_project_comment_reply"):
        assert 'declared "tool"' in worker_file_scope.call_denial(TOOL, call(tool))
    for tool in supported:
        if tool.startswith("app_project_") and tool != "app_project_create":
            assert "id" in worker_app_scope._SUPPORTED["vitruvius"][tool][0]


@pytest.mark.parametrize("tool, properties, withheld", [
    ("app_project_create", "name template description accent fields items lang description_es files include_files", ()),
    ("app_project_get", "id revision include_files", ()),
    ("app_project_edit_source", "id vsrc tag expected_revision change lang target actor include_files", ("actor",)),
    ("app_project_update", "id files expected_revision actor target examples tokens_id",
     ("actor", "target", "examples", "tokens_id")),
    ("app_project_render", "id revision widths detail", ()),
    ("page_check", "render_id timeout_s label criteria before kept snapshot_only html url path", ("html", "url", "path")),
])
def test_scope_accepts_catalog_arguments_for_project_reads_and_checks(tool, properties, withheld):
    # Synthetic MCP schema for the tools whose response controls are covered here.
    # Keep it independent of the worker allowlist so missing arguments fail CI.
    catalog = {"name": tool, "inputSchema": {
        "type": "object", "properties": dict.fromkeys(properties.split(), {}),
    }}
    required, optional = worker_app_scope._SUPPORTED["vitruvius"][catalog["name"]]
    published = catalog["inputSchema"]["properties"].keys()
    assert published - set(withheld) <= required | optional
    assert not (set(withheld) & (required | optional))


@pytest.mark.parametrize("include_files", [False, True])
def test_create_forwards_include_files_and_keeps_project_receipt(launch, include_files):
    fields = call("app_project_create", name=TITLE, include_files=include_files)
    sent = dispatch(fields)
    assert sent["arguments"] == fields["arguments"]
    observe(sent, {"id": OWN})
    assert worker_file_scope.call_denial(TOOL, fields).code == "worker_project_already_dispatched"


def test_page_check_needs_a_successful_capture_receipt_for_this_project(launch):
    create()
    check = call("page_check", render_id="render-fixture", timeout_s=10, label="Fixture",
                 criteria=[], before=[], kept=[], snapshot_only=True)
    denial_code = "worker_project_render_not_owned"
    assert worker_file_scope.call_denial(TOOL, check).code == denial_code
    assert worker_file_scope.call_denial(TOOL, call("page_check", render_id=[])).code == denial_code
    capture = dispatch(call("app_project_render", id=OWN, detail=True))
    observe(capture, {"id": "render-fixture"})
    observe(capture, {"id": "render-fixture", "app_project": {"id": OTHER}})
    observe(capture, {"id": "render-fixture", "app_project": {"id": OWN}}, exit_code=1)
    assert worker_file_scope.call_denial(TOOL, check).code == denial_code
    observe(capture, {"id": "render-fixture", "app_project": {"id": OWN}})
    assert dispatch(check)["arguments"] == check["arguments"]


@pytest.mark.parametrize("field", ["html", "url", "path"])
def test_page_check_denies_other_sources_even_with_an_owned_capture(launch, field):
    create()
    capture = dispatch(call("app_project_render", id=OWN, detail=True))
    observe(capture, {"id": "render-fixture", "app_project": {"id": OWN}})
    assert f'Unexpected argument "{field}"' in worker_file_scope.call_denial(
        TOOL, call("page_check", render_id="render-fixture", **{field: "fixture"}),
    )


def test_preflight_does_not_reserve_creation_and_names_the_invalid_argument(launch):
    invalid = call("app_project_create", name="Another project")
    denial = worker_file_scope.call_denial(TOOL, invalid)
    assert denial.code == "worker_project_name"
    assert '"name"' in denial and "Encargo del aprendiz · " in denial
    valid = call("app_project_create", name=TITLE)
    gate = ToolRunSecurityContext(workspace=launch[0]["workspace"], external_untrusted_context_seen=True)
    assert gate.decision_for(TOOL, valid).allowed
    assert worker_file_scope.call_denial(TOOL, valid) is None
    assert not (launch[1] / PROJECT_STATE_DIR).exists()
    sent = create()
    assert sent["arguments"] == valid["arguments"]
    assert not worker_file_scope.call_denial(TOOL, call("app_project_get", id=OWN))
    assert worker_file_scope.call_denial(TOOL, valid).code == "worker_project_already_dispatched"


@pytest.mark.parametrize("tool, arguments", [
    ("app_project_get", {}),
    ("app_project_get", {"include_files": True}),
    ("app_project_update", {"files": {"assets/app.css": "p { color: navy }"}, "expected_revision": "r1"}),
    ("app_project_canvas_view", {}),
    ("app_project_canvas_act", {"action": "click"}),
    ("app_project_canvas_edit", {"vsrc": "pages/index.html:1:1", "tag": "p", "expected_revision": "r1",
                                 "change": {"kind": "text", "value": "Next", "original": "Before", "index": 0}}),
    ("app_project_comments", {}),
    ("app_project_selection", {}),
    ("app_project_edit_source", {"vsrc": "pages/index.html:1:1", "tag": "p", "expected_revision": "r1",
                                 "change": {"kind": "text", "value": "New text"}}),
    ("app_project_edit_source", {"vsrc": "pages/index.html:1:1", "tag": "p", "expected_revision": "r1",
                                 "change": {"kind": "text", "value": "New text"}, "include_files": True}),
    ("app_project_render", {}),
    ("app_project_render", {"detail": True}),
    ("app_project_preview", {}),
    ("app_project_undo", {"expected_revision": "r1", "expected_updated_ts": 1.0}),
    ("app_project_archive", {"expected_revision": "r1", "confirm": True}),
])
def test_project_operations_only_accept_the_receipted_id(launch, tool, arguments):
    assert worker_file_scope.call_denial(TOOL, call(tool, id=OWN, **arguments)).code == "worker_project_not_owned"
    create()
    assert worker_file_scope.call_denial(TOOL, call(tool, id=OTHER, **arguments)).code == "worker_project_not_owned"
    sent = dispatch(call(tool, id=OWN, **arguments))
    assert {key: value for key, value in sent["arguments"].items() if key != "actor"} == {"id": OWN, **arguments}
    if tool in {
        "app_project_edit_source", "app_project_canvas_view", "app_project_canvas_act", "app_project_canvas_edit",
    }:
        assert sent["arguments"]["actor"] == {"id": "fixture-worker"}


@pytest.mark.parametrize("result", [
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "status": 503}},
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "status": 408}},
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "status": 499}},
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "status": None}},
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "code": ""}},
    {"exit_code": 1, "structured_content": {"ok": False, "status": 400, "code": "invalid", "error": "Hub refused"}},
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "id": OWN}},
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "result": {**REJECTED_CREATE, "id": OWN}}},
    {"exit_code": 1, "structured_content": {**REJECTED_CREATE, "details": {"outcome_unknown": True}}},
    {"exit_code": 1, "structured_content": REJECTED_CREATE, "outcome_unknown": True},
    {"exit_code": 1, "stderr": '{"status":400,'},
    {"structured_content": REJECTED_CREATE},
    {"exit_code": 0, "structured_content": {"ok": True, "result": {"id": "bad-id"}}},
])
def test_uncertain_or_malformed_creation_does_not_allow_another_project(launch, result):
    sent = dispatch(call("app_project_create", name=TITLE))
    worker_file_scope.current().apps.observe(sent, result)
    record, = (launch[1] / PROJECT_STATE_DIR).iterdir()
    assert record.read_bytes() == b""
    assert worker_file_scope.call_denial(TOOL, call("app_project_get", id=OWN)).code == "worker_project_not_owned"
    assert worker_file_scope.call_denial(TOOL, call("app_project_create", name=TITLE)).code == "worker_project_already_dispatched"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
async def test_executor_preserves_native_400_and_allows_corrected_creation(launch, execute_create, wrapped):
    execute, replies, calls = execute_create
    failure = {"reply": REJECTED_CREATE, "receipt_error": "No write receipt"} if wrapped else REJECTED_CREATE
    error_text = json.dumps(failure)
    replies.append(SimpleNamespace(content=[SimpleNamespace(text=error_text)], isError=True))
    success = {"ok": True, "app": "vitruvius", "tool": "app_project_create", "status": 200,
               "result": {"id": OWN, "revision": "r1"}}
    replies.append(SimpleNamespace(content=[SimpleNamespace(text=json.dumps(success))], isError=False))

    incomplete = {"pages/index.html": "<p>Fixture</p>"}
    first = await execute(files=incomplete)
    assert first["exit_code"] == 1
    assert first["stderr"] == error_text
    assert list((launch[1] / PROJECT_STATE_DIR).iterdir()) == []
    assert worker_file_scope.call_denial(TOOL, call("app_project_get", id=OWN)).code == "worker_project_not_owned"

    second = await execute()
    assert second["exit_code"] == 0
    assert json.loads(second["stdout"]) == success
    assert calls == [call("app_project_create", name=TITLE, files=incomplete),
                     call("app_project_create", name=TITLE)]
    record, = (launch[1] / PROJECT_STATE_DIR).iterdir()
    assert json.loads(record.read_bytes()) == {
        "id": OWN, "revision": "r1", "render_ids": [], "tokens_ids": [],
    }
    assert dispatch(call("app_project_get", id=OWN))["arguments"]["id"] == OWN
    assert (await execute())["error_code"] == "worker_project_already_dispatched"
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError("fixture deadline"), ConnectionError("fixture stream closed")])
async def test_executor_keeps_reservation_when_transport_loses_reply(launch, execute_create, error):
    execute, replies, calls = execute_create
    replies.append(error)
    assert (await execute())["outcome_unknown"] is True
    record, = (launch[1] / PROJECT_STATE_DIR).iterdir()
    assert record.read_bytes() == b""
    assert (await execute())["error_code"] == "worker_project_already_dispatched"
    assert calls == [call("app_project_create", name=TITLE)]


def test_create_reservation_is_exclusive_and_survives_reopening(launch, monkeypatch):
    fields, workspace = launch
    action = call("app_project_create", name=TITLE)
    concurrent = Barrier(2, timeout=5)

    def attempt(_):
        concurrent.wait()
        try:
            return dispatch(action)
        except WorkerAppScopeError as exc:
            return exc.denial.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, range(2)))
    assert outcomes.count("worker_project_already_dispatched") == 1
    sent = next(reply for reply in outcomes if isinstance(reply, dict))
    observe(sent, {"id": OWN})
    record, = (workspace / PROJECT_STATE_DIR).iterdir()
    assert json.loads(record.read_bytes())["id"] == OWN
    with pytest.raises(ValueError, match="Sensitive path"):
        worker_file_scope.current().resolve(str(record), write=True)

    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure(fields, app_state_dir=workspace)
    assert dispatch(call("app_project_get", id=OWN))["arguments"]["id"] == OWN
    assert worker_file_scope.call_denial(TOOL, action).code == "worker_project_already_dispatched"

    monkeypatch.setattr(worker_file_scope, "_scope", None)
    another = {**fields, "production": {**fields["production"], "task_id": 38}}
    worker_file_scope.configure(another, app_state_dir=workspace)
    assert worker_file_scope.call_denial(TOOL, call("app_project_get", id=OWN)).code == "worker_project_not_owned"
    assert worker_file_scope.call_denial(TOOL, action) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_worker", [False, True], ids=["continue", "replace"])
async def test_worker_can_get_its_project_from_the_model_notice_after_restart(
        launch, execute_app, monkeypatch, tmp_path, replace_worker):
    fields, _ = launch
    data = tmp_path / fields["production"]["agent"]
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure(fields, app_state_dir=data)
    execute, replies, calls = execute_app
    assert "Your Vitruvius project:" not in model_project_notice()

    async def call_app(action, result):
        envelope = {"receipt_id": "fixture", "reply": {
            "ok": True, "app": "vitruvius", "tool": action["tool"], "status": 200, "result": result,
        }}
        replies.append(SimpleNamespace(content=[SimpleNamespace(text=json.dumps(envelope))], isError=False))
        assert (await execute(action))["exit_code"] == 0

    create_call = call("app_project_create", name=TITLE)
    await call_app(create_call, {"id": OWN, "revision": "r1"})
    await call_app(call("app_project_update", id=OWN, files={}, expected_revision="r1"),
                   {"id": OWN, "revision": "r2"})
    await call_app(call("app_project_render", id=OWN, revision="r2"),
                   {"id": "capture", "app_project": {"id": OWN, "revision": "r2"}})
    await call_app(call("tokens_get", id="tokens"), {"id": "tokens"})

    monkeypatch.setattr(worker_file_scope, "_scope", None)
    if replace_worker:
        replacement = {**fields, "production": {**fields["production"], "agent": "fixture-relief"}}
        data = data.with_name("fixture-relief")
        worker_file_scope.configure(replacement, app_state_dir=data)
        assert "Your Vitruvius project:" not in model_project_notice()
        assert worker_file_scope.call_denial(TOOL, call("app_project_get", id=OWN)).code == "worker_project_not_owned"
        monkeypatch.setattr(worker_file_scope, "_scope", None)
        fields = {**replacement, "vitruvius_receipt_agent": fields["production"]["agent"]}
    worker_file_scope.configure(fields, app_state_dir=data)
    prompt = model_project_notice()
    label = "Tu proyecto de Vitruvius: "
    identifier = prompt.split(label, 1)[1].split(",", 1)[0]
    assert f"{label}{identifier}, revisión r2." in prompt
    assert f"Your Vitruvius project: {identifier}, revision r2." in prompt
    assert identifier == OWN

    rejected = await execute(call("app_project_get", id=OTHER))
    assert rejected["error_code"] == "worker_project_not_owned"
    assert calls[-1]["tool"] == "tokens_get"
    await call_app(call("app_project_get", id=identifier), {"id": OWN, "revision": "r2"})
    assert calls[-1] == call("app_project_get", id=OWN)
    duplicate = await execute(create_call)
    assert duplicate["error_code"] == "worker_project_already_dispatched"
    assert f"{label}{identifier}, revisión r2." in duplicate["error"]
    for tool in ("design_lint", "design_critique"):
        assert dispatch(call(tool, render_id="capture", tokens_id="tokens"))["arguments"]["render_id"] == "capture"
        assert worker_file_scope.call_denial(
            TOOL, call(tool, render_id="foreign"),
        ).code == "worker_project_render_not_owned"


@pytest.mark.parametrize("known_id", [False, True])
def test_legacy_receipts_keep_the_reservation_and_only_show_a_known_id(launch, monkeypatch, known_id):
    fields, data = launch
    action = call("app_project_create", name=TITLE)
    dispatch(action)
    record, = (data / PROJECT_STATE_DIR).iterdir()
    if known_id:
        record.write_text(OWN, encoding="ascii")
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure(fields, app_state_dir=data)
    state = worker_file_scope.current().apps.vitruvius
    denial = worker_file_scope.call_denial(TOOL, action)
    assert denial.code == "worker_project_already_dispatched"
    if known_id:
        assert f"Tu proyecto de Vitruvius: {OWN}, revisión desconocida." in state.project_notice()
        assert OWN in denial
        observe(dispatch(call("app_project_get", id=OWN)), {"id": OWN, "revision": "r1"})
        assert json.loads(record.read_bytes())["revision"] == "r1"
    else:
        assert not state.project_notice()
        assert "Aún se desconoce el identificador del proyecto." in denial


def test_changed_canvas_revision_survives_restart(launch, monkeypatch):
    fields, data = launch
    create()
    edit = dispatch(call("app_project_canvas_edit", id=OWN, vsrc="pages/index.html:1:1", tag="p",
                         expected_revision="r1", change={"kind": "text", "value": "Fixture"}))
    observe(edit, {"revision": "r2", "changed": True})
    observe(edit, {"revision": "r1", "changed": False})
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure(fields, app_state_dir=data)
    assert worker_file_scope.current().apps.vitruvius.project_revision == "r2"


def test_source_edits_keep_the_project_runtime_and_canvas_local(launch):
    custom_server = call("app_project_create", name=TITLE, files={"server.py": "fixture"})
    assert worker_file_scope.call_denial(TOOL, custom_server).code == "worker_project_source_files"
    source = {"pages/index.html": "<p>Fixture</p>", "assets/app.css": "p { color: navy }"}
    safe_create = call("app_project_create", name=TITLE, files=source)
    assert worker_file_scope.call_denial(TOOL, safe_create) is None
    escaped = call("app_project_create", name=TITLE, files={"assets/../server.py": "fixture"})
    assert worker_file_scope.call_denial(TOOL, escaped).code == "worker_project_source_files"
    create()
    edit = call("app_project_edit_source", id=OWN, vsrc="server.py:1:1", tag="p", expected_revision="r1",
                change={"kind": "text", "value": "Fixture"})
    assert worker_file_scope.call_denial(TOOL, edit).code == "worker_project_source_position"
    actions = lambda target: call("app_project_canvas_act", id=OWN, action="navigate", args={"to": target})
    assert not worker_file_scope.call_denial(TOOL, actions("/detail"))
    assert not worker_file_scope.call_denial(TOOL, actions("#details"))
    assert worker_file_scope.call_denial(TOOL, actions("https://example.invalid/")).code == "worker_project_preview_path"
    assert worker_file_scope.call_denial(TOOL, actions("//example.invalid/")).code == "worker_project_preview_path"
    assert worker_file_scope.call_denial(TOOL, call("app_project_canvas_view", id=OWN,
                                                  actor={"id": "other"})).startswith("Unexpected argument")


@pytest.mark.parametrize("path", [
    "server.py", "Server.PY", "PROJECT.JSON", "assets/worker.py", "pages/worker.PY",
    "assets/../app.css", "assets\\app.css", "/assets/app.css", "//server/assets/app.css",
    "C:/assets/app.css", "C:assets/app.css", "assets/app.css:stream",
    "assets//app.css", "assets/tool?/app.css", "assets/folder./app.css",
    "pages/folder /index.html", "assets/app.css.", "assets/app.css ",
    "assets/CON.css", "assets/PRN/palette.css", "assets/aux.svg", "assets/NuL/app.js",
    "assets/COM1.svg", "assets/cOm9/app.css", "pages/LPT1.html", "assets/lpt9/app.js",
    "assets/CON .css", "assets/COM².css",
    "app.css", "private/app.css", "pages/app.css", "layout/part.html",
])
def test_create_and_update_reject_unsafe_source_paths(launch, path):
    files = {path: "fixture"}
    assert worker_file_scope.call_denial(
        TOOL, call("app_project_create", name=TITLE, files=files),
    ).code == "worker_project_source_files"
    create()
    update = call("app_project_update", id=OWN, expected_revision="r1", files=files)
    with pytest.raises(WorkerAppScopeError) as refused:
        dispatch(update)
    assert refused.value.denial.code == "worker_project_source_files"


@pytest.mark.parametrize("path", ["project.json", "assets/theme.json", "assets/theme.mjs",
                                  "assets/theme.ts", "assets/theme.txt"])
def test_update_allowlist_excludes_metadata_and_other_text_assets(launch, path):
    files = {path: "{}"}
    assert worker_file_scope.call_denial(TOOL, call("app_project_create", name=TITLE, files=files)) is None
    create()
    denial = worker_file_scope.call_denial(
        TOOL, call("app_project_update", id=OWN, expected_revision="r1", files=files),
    )
    assert denial.code == "worker_project_source_files"
    assert ' / Indica en "files"' in denial and "CSS, JS o SVG" in denial


@pytest.mark.parametrize("files", [{"pages/index.html": 42}, ["assets/app.css"]])
def test_update_requires_a_file_to_text_mapping(launch, files):
    create()
    update = call("app_project_update", id=OWN, expected_revision="r1", files=files)
    assert worker_file_scope.call_denial(TOOL, update).code == "worker_project_source_files"


@pytest.mark.parametrize("argument", ["actor", "target", "examples", "tokens_id"])
def test_update_accepts_no_optional_arguments(launch, argument):
    create()
    update = call("app_project_update", id=OWN, expected_revision="r1", files={}, **{argument: "fixture"})
    assert f'Unexpected argument "{argument}"' in worker_file_scope.call_denial(TOOL, update)


@pytest.mark.parametrize("revision", [{}, {"expected_revision": ""}, {"expected_revision": "  "},
                                      {"expected_revision": None}, {"expected_revision": 42}])
def test_update_requires_a_nonblank_revision(launch, revision):
    create()
    update = call("app_project_update", id=OWN, files={"assets/app.css": "p { color: navy }"}, **revision)
    denial = worker_file_scope.call_denial(TOOL, update)
    if revision:
        assert denial.code == "worker_project_expected_revision"
    else:
        assert 'Missing argument "expected_revision"' in denial


def test_update_counts_utf8_bytes_per_file_and_across_the_patch(launch):
    create()
    full_file = "é" * (128 * 1024)
    files = {f"assets/sample{i}.css": full_file for i in range(4)}
    assert dispatch(call("app_project_update", id=OWN, expected_revision="r1", files=files))["arguments"]["files"] == files

    for oversized in ({"assets/app.css": full_file + "a"}, {**files, "assets/extra.css": "a"}):
        update = call("app_project_update", id=OWN, expected_revision="r1", files=oversized)
        denial = worker_file_scope.call_denial(TOOL, update)
        assert denial.code == "worker_project_source_size"
        assert "256 KiB" in denial and "1 MiB" in denial and " / Usa como máximo" in denial

    invalid = call("app_project_update", id=OWN, expected_revision="r1", files={"assets/app.css": "\ud800"})
    assert worker_file_scope.call_denial(TOOL, invalid).code == "worker_project_source_encoding"


@pytest.mark.asyncio
async def test_executor_forwards_update_and_native_conflict_and_observes_revision(launch, execute_app):
    create()
    execute, replies, calls = execute_app
    state = worker_file_scope.current().apps.vitruvius
    update = call("app_project_update", id=OWN, expected_revision="r1",
                  files={"layout.html": "<main>Fixture</main>", "pages/index.html": "<p>Fixture</p>",
                         "assets/app.css": "p { color: navy; line-height: 1.6; max-width: 60ch }",
                         "assets/app.js": "export const value = 1;", "assets/icon.svg": "<svg/>"})
    undo = {"tool": "app_project_undo", "arguments": {"id": OWN, "expected_revision": "r2",
                                                     "expected_updated_ts": 2.0, "revision": "r1"}}
    success = {"ok": True, "app": "vitruvius", "tool": "app_project_update", "status": 200,
               "result": {"id": OWN, "revision": "r2", "undo": undo}}
    conflict = {"ok": False, "app": "vitruvius", "tool": "app_project_update",
                "status": 400, "code": "invalid",
                "error": "Project files changed: assets/app.css; read their current source before applying edits"}
    for reply in (success, conflict):
        replies.append(SimpleNamespace(content=[SimpleNamespace(text=json.dumps(reply))], isError=not reply["ok"]))

    blocked = await execute(call("app_project_update", **{**update["arguments"], "files": {"project.json": "{}"}}))
    assert blocked["error_code"] == "worker_project_source_files"
    assert calls == []
    accepted = await execute(update)
    assert json.loads(accepted["stdout"]) == success
    assert state.project_revision == "r2"
    assert dispatch(call(undo["tool"], **undo["arguments"]))["arguments"] == undo["arguments"]
    stale = call("app_project_update", id=OWN, expected_revision="r1", files={"assets/app.css": "p { color: red }"})
    rejected = await execute(stale)
    assert rejected["exit_code"] == 1
    assert json.loads(rejected["stderr"]) == conflict
    assert calls == [update, stale]
    assert state.project_revision == "r2"

    capture = dispatch(call("app_project_render", id=OWN, revision=success["result"]["revision"]))
    render_id = "updated-capture"
    lint = call("design_lint", render_id=render_id)
    critique = call("design_critique", render_id=render_id, use_vision=False)
    observe(capture, {"id": render_id, "app_project": {"id": OWN, "revision": "r1"}})
    assert worker_file_scope.call_denial(TOOL, lint).code == "worker_project_render_not_owned"
    observe(capture, {"id": render_id, "app_project": {"id": OWN, "revision": "r2"}})
    assert dispatch(lint)["arguments"] == lint["arguments"]
    assert dispatch(critique)["arguments"] == critique["arguments"]


def test_lint_and_critique_only_receive_project_captures_and_read_tokens(launch):
    create()
    lint = call("design_lint", render_id="render-fixture", tokens_id="tokens-fixture")
    assert worker_file_scope.call_denial(TOOL, lint).code == "worker_project_render_not_owned"
    capture = dispatch(call("app_project_render", id=OWN))
    observe(capture, {"id": "render-fixture", "app_project": {"id": OTHER}})
    assert worker_file_scope.call_denial(TOOL, lint).code == "worker_project_render_not_owned"
    observe(capture, {"id": "render-fixture", "app_project": {"id": OWN}})
    assert worker_file_scope.call_denial(TOOL, lint).code == "worker_project_tokens_not_owned"
    assert worker_file_scope.call_denial(TOOL, call("tokens_get", id=" ")).code == "worker_project_tokens_id"
    get_tokens = dispatch(call("tokens_get", id="tokens-fixture", format="css"))
    assert get_tokens["arguments"] == {"id": "tokens-fixture", "format": "css"}
    observe(get_tokens, {"id": "other-tokens"})
    observe(get_tokens, {"id": "tokens-fixture"}, exit_code=1)
    assert worker_file_scope.call_denial(TOOL, lint).code == "worker_project_tokens_not_owned"
    observe(get_tokens, {"id": "tokens-fixture", "content": ":root { --accent: navy }"})
    assert dispatch(lint)["arguments"] == lint["arguments"]
    assert dispatch(call("design_critique", render_id="render-fixture", use_vision=False))["arguments"]["use_vision"] is False
    external = call("design_critique", render_id="render-fixture", url="https://example.invalid/")
    assert 'Unexpected argument "url"' in worker_file_scope.call_denial(TOOL, external)


@pytest.mark.asyncio
async def test_executor_returns_typed_refusal_before_mcp_dispatch(launch, monkeypatch):
    from src import tool_execution

    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: pytest.fail("contacted MCP for a foreign project"))
    block = SimpleNamespace(tool_type=TOOL, content=json.dumps(call("app_project_get", id=OTHER)))
    _description, result = await tool_execution.execute_tool_block(
        block, workspace=launch[0]["workspace"], security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
    )
    assert result["exit_code"] == 1 and result["blocked"] is True
    assert result["error_code"] == "worker_project_not_owned"
    assert '"id"' in result["error"] and result["policy"] == "worker_file_scope"
    assert deepcopy(result)["error"].code == "worker_project_not_owned"
