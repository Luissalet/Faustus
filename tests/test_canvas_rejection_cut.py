"""Drive the real turn loop, with doubles at the model and tool boundaries."""

import asyncio
import json

import pytest

import src.agent_tools  # noqa: F401 - initialize tool schemas before the loop
import src.agent_loop as loop
from src import hoard_copilot_turn as copilot
from src import teacher_escalation, tool_capabilities, tool_utils
from src.mcp_manager import McpManager

PATCH = "mcp__canvas__app_project_patch"
SOURCE = "mcp__canvas__app_project_edit_source"
EDIT = "mcp__canvas__app_project_canvas_edit"
VIEW = "mcp__canvas__app_project_canvas_view"
FOREIGN = "mcp__other__app_project_patch"

ERRORS = {
    "protected": ("form_control_removed", "La edición quita el botón de enviar."),
    "literal": ("literal_match", "El texto buscado no aparece."),
    "unchanged": ("no_source_change", "El texto ya tiene ese valor."),
}


def _call(tool, key, **args):
    return tool, {"id": "project", "expected_revision": "before", "marker": key, **args}


def _tool_result(key):
    if key in ERRORS:
        code, reason = ERRORS[key]
        return {"stdout": "", "stderr": json.dumps({"code": code, "error": reason}), "exit_code": 1}
    if key == "transport":
        return {"stdout": "", "stderr": '{"code":"outcome_unknown","error":"Timed out"}', "exit_code": 1}
    return {"stdout": json.dumps({"revision": "after" if key == "saved" else "before", "id": "project"}),
            "stderr": "", "exit_code": 0}


def _run(monkeypatch, batches, *, canvas=True, verified=True):
    model_calls = []
    tool_calls = []
    manager = McpManager()
    for qualified in (PATCH, SOURCE, EDIT, VIEW, FOREIGN):
        _, server, name = qualified.split("__", 2)
        manager._connections[server] = {"name": server, "transport": "stdio"}
        manager._tools.setdefault(server, []).append({
            "name": name,
            "description": "Read or edit the application project.",
            "input_schema": {"type": "object", "additionalProperties": True},
        })
    context = {
        "origin": {"app_id": "canvas", "data_space_id": "space"},
        "view": {"route": "/canvas/project" if canvas else "/projects/project", "locale": "es"},
        "active_objects": [{"kind": "app_project", "object_id": "project"}],
    }
    monkeypatch.setattr(copilot, "server_data_spaces", lambda ids: {"canvas": "space"} if verified else {})

    def sse(frame):
        return "data: " + json.dumps(frame) + "\n\n"

    async def model(*args, **kwargs):
        index = len(model_calls)
        model_calls.append(index)
        if index < len(batches):
            offered = {row["function"]["name"] for row in kwargs.get("tools") or []}
            assert all(name in offered for name, _ in batches[index]), offered
            yield sse({"delta": "Voy a revisar el formulario."})
            yield sse({"type": "tool_calls", "calls": [
                {"name": name, "id": f"call-{index}-{i}", "arguments": json.dumps(arguments)}
                for i, (name, arguments) in enumerate(batches[index])
            ]})
            yield sse({"type": "finish", "finish_reason": "tool_calls"})
        else:
            yield sse({"delta": "Fin normal."})
            yield sse({"type": "finish", "finish_reason": "stop"})
        yield "data: [DONE]\n\n"

    async def execute(block, *args, **kwargs):
        key = json.loads(block.content)["marker"]
        tool_calls.append((block.tool_type, key))
        return block.tool_type, _tool_result(key)

    async def teacher(**kwargs):
        yield sse({"type": "test_teacher_takeover"})

    monkeypatch.setattr(teacher_escalation, "run_teacher_inline", teacher)
    monkeypatch.setattr(loop, "stream_llm_with_fallback", model)
    monkeypatch.setattr(loop, "execute_tool_block", execute)
    monkeypatch.setattr(loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
    # Exercise the real loop with its existing Full setting in this synthetic
    # turn, so general MCP approval requests do not interrupt the scripted calls.
    monkeypatch.setattr(tool_capabilities, "get_setting",
                        lambda key, default=None: "full" if key == "tool_approval_mode" else default)
    monkeypatch.setattr(loop, "estimate_tokens", lambda *args, **kwargs: 10)
    monkeypatch.setattr(loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(loop, "_agent_route_tool_mode", lambda *args, **kwargs: (True, False, True))
    monkeypatch.setattr(loop, "blocked_tools_for_owner", lambda owner: set())

    async def drive():
        copilot.remember_origin_server(manager, context)
        try:
            return [frame async for frame in loop.stream_agent_loop(
                endpoint_url="http://127.0.0.1:9/v1/chat/completions",
                model="simulated",
                messages=[{"role": "user", "content": "Cambia los textos del formulario de reservas."}],
                headers={},
                owner="admin",
                context_length=32768,
                max_rounds=10,
                relevant_tools={PATCH, SOURCE, EDIT, VIEW, FOREIGN},
                forced_tools={PATCH, SOURCE, EDIT, VIEW, FOREIGN},
                harness_options={"checkpoints": False, "run_tests": False, "repo_map": False},
            )]
        finally:
            copilot.remember_origin_server(manager, None)

    chunks = asyncio.run(drive())
    assert any(chunk.strip() == "data: [DONE]" for chunk in chunks)
    events = [json.loads(chunk[6:]) for chunk in chunks
              if chunk.startswith("data: ") and chunk.strip() != "data: [DONE]"]
    visible = ""
    for event in events:
        if event.get("type") == "response_replace":
            visible = event["text"]
        elif event.get("delta"):
            visible += event["delta"]
    return model_calls, tool_calls, events, visible


def _assert_cut(turn, models):
    model_calls, tool_calls, events, visible = turn
    assert len(model_calls) == models, (tool_calls, events, visible)
    assert tool_calls[-1] == (SOURCE, "unchanged")
    assert [event["tool"] for event in events if event.get("type") == "tool_output"] == [
        name for name, _ in tool_calls
    ]
    assert any(event.get("data", {}).get("harness", {}).get("stop_reason")
               == "canvas_edit_rejections" for event in events if event.get("type") == "metrics")
    assert "Fin normal." not in visible
    assert "Detuve el turno tras tres ediciones rechazadas seguidas." in visible
    assert not any(event.get("type") == "test_teacher_takeover" for event in events)
    for code, reason in ERRORS.values():
        assert code in visible
        assert reason in visible


def test_three_rejections_end_the_turn_before_another_model_or_tool_call(monkeypatch):
    turn = _run(monkeypatch, [
        [_call(PATCH, "protected")],
        [_call(PATCH, "literal")],
        [_call(SOURCE, "unchanged"), _call(VIEW, "late")],
        [_call(PATCH, "late")],
    ])
    _assert_cut(turn, 3)
    assert turn[1] == [(PATCH, "protected"), (PATCH, "literal"), (SOURCE, "unchanged")]


def test_reads_plans_noops_and_other_targets_do_not_change_the_streak(monkeypatch):
    turn = _run(monkeypatch, [
        [_call(PATCH, "protected"), _call(VIEW, "read")],
        [_call(PATCH, "literal"), _call(EDIT, "saved", operation="plan")],
        [_call(PATCH, "saved", id="other"), _call(FOREIGN, "saved")],
        [_call(EDIT, "no-change"), _call(PATCH, "transport")],
        [_call(SOURCE, "unchanged"), _call(VIEW, "late")],
    ])
    _assert_cut(turn, 5)
    assert len(turn[1]) == 9


@pytest.mark.parametrize(
    ("steps", "canvas", "verified"),
    [
        ([(PATCH, "protected"), (PATCH, "literal"), (EDIT, "saved"), (SOURCE, "unchanged")], True, True),
        ([(PATCH, "protected"), (PATCH, "literal")], True, True),
        ([(PATCH, "protected"), (PATCH, "literal"), (SOURCE, "unchanged")], False, True),
        ([(PATCH, "protected"), (PATCH, "literal"), (SOURCE, "unchanged")], True, False),
    ],
    ids=["saved-edit-resets", "two-rejections", "outside-canvas", "unverified-destination"],
)
def test_ordinary_turn_keeps_its_final_model_answer(monkeypatch, steps, canvas, verified):
    model_calls, tool_calls, events, visible = _run(
        monkeypatch, [[_call(tool, key)] for tool, key in steps], canvas=canvas, verified=verified
    )
    assert len(model_calls) == len(steps) + 1, (tool_calls, events, visible)
    assert tool_calls == steps
    assert visible.strip() == "Fin normal."
