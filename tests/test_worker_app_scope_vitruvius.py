"""Production worker tool validation against Vitruvius result doubles."""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace

import pytest

from src import worker_app_scope, worker_file_scope
from src.tool_capabilities import ToolRunSecurityContext
from src.worker_vitruvius_scope import PROJECT_STATE_DIR, WorkerAppScopeError

TOOL = "mcp__agora__hub_call_app"
OWN = "a" * 16
OTHER = "b" * 16
TITLE = "Encargo del aprendiz · Prueba sintética"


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


def test_launch_exposes_the_exact_sixteen_requested_tools(launch):
    supported = worker_file_scope.current().apps.tools["vitruvius"]
    assert supported == {
        "app_project_create", "app_project_get", "app_project_canvas_view", "app_project_canvas_act",
        "app_project_canvas_edit", "app_project_selection", "app_project_comments", "app_project_undo",
        "app_project_edit_source", "app_project_preview", "app_project_render", "app_project_archive",
        "design_lint", "design_critique", "design_brief", "tokens_get",
    }
    for tool in ("app_project_list", "app_project_delete", "app_project_export", "app_project_call",
                 "tokens_delete", "tokens_list", "render_preview", "tokens_generate",
                 "app_project_update", "app_project_comment_reply"):
        assert 'declared "tool"' in worker_file_scope.call_denial(TOOL, call(tool))
    for tool in supported:
        if tool.startswith("app_project_") and tool != "app_project_create":
            assert "id" in worker_app_scope._SUPPORTED["vitruvius"][tool][0]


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
    ("app_project_canvas_view", {}),
    ("app_project_canvas_act", {"action": "click"}),
    ("app_project_canvas_edit", {"vsrc": "pages/index.html:1:1", "tag": "p", "expected_revision": "r1",
                                 "change": {"kind": "text", "value": "Next", "original": "Before", "index": 0}}),
    ("app_project_comments", {}),
    ("app_project_selection", {}),
    ("app_project_edit_source", {"vsrc": "pages/index.html:1:1", "tag": "p", "expected_revision": "r1",
                                 "change": {"kind": "text", "value": "New text"}}),
    ("app_project_render", {}),
    ("app_project_preview", {}),
    ("app_project_undo", {"expected_revision": "r1", "expected_updated_ts": 1.0}),
    ("app_project_archive", {"expected_revision": "r1", "confirm": True}),
])
def test_project_operations_only_accept_the_receipted_id(launch, tool, arguments):
    assert worker_file_scope.call_denial(TOOL, call(tool, id=OWN, **arguments)).code == "worker_project_not_owned"
    create()
    assert worker_file_scope.call_denial(TOOL, call(tool, id=OTHER, **arguments)).code == "worker_project_not_owned"
    sent = dispatch(call(tool, id=OWN, **arguments))
    assert sent["arguments"]["id"] == OWN
    if tool in {
        "app_project_edit_source", "app_project_canvas_view", "app_project_canvas_act", "app_project_canvas_edit",
    }:
        assert sent["arguments"]["actor"] == {"id": "fixture-worker"}


@pytest.mark.parametrize("exit_code, result", [(1, {"id": OWN}), (0, {"id": "bad-id"})])
def test_uncertain_or_malformed_creation_does_not_allow_another_project(launch, exit_code, result):
    sent = dispatch(call("app_project_create", name=TITLE))
    observe(sent, result, exit_code)
    assert worker_file_scope.call_denial(TOOL, call("app_project_get", id=OWN)).code == "worker_project_not_owned"
    assert worker_file_scope.call_denial(TOOL, call("app_project_create", name=TITLE)).code == "worker_project_already_dispatched"


def test_create_reservation_is_exclusive_and_survives_reopening(launch, monkeypatch):
    fields, workspace = launch
    action = call("app_project_create", name=TITLE)

    def attempt(_):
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
