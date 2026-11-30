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
    if key == "limit":
        return {"stdout": "", "exit_code": 1, "stderr": json.dumps({
            "code": "literal_match", "error": "Replacement 1 in pages/index.html: at least 4 occurrences, expected 1.",
            "retry_limit_reached": True, "hint": "Stop editing in this turn."})}
    if key == "json":
        inner = json.dumps({"code": "literal_match", "error": "Replacement 1: 6 occurrences"})
        return {"stdout": "", "stderr": json.dumps({"code": "literal_match", "error": inner}), "exit_code": 1}
    if key == "transport":
        return {"stdout": "", "stderr": '{"code":"outcome_unknown","error":"Timed out"}', "exit_code": 1}
    return {"stdout": json.dumps({"revision": "after" if key == "saved" else "before", "id": "project"}),
            "stderr": "", "exit_code": 0}


def _run(monkeypatch, batches, *, canvas=True, verified=True, final="Fin normal.", offered=None, blocked=()):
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
            if final:
                yield sse({"delta": final})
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
    monkeypatch.setattr(loop, "blocked_tools_for_owner", lambda owner: set(blocked))

    async def drive():
        copilot.remember_origin_server(manager, context, offered=offered)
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
    assert visible == ("Detuve el turno sin guardar el cambio: intenté editar el código fuente y la "
                       "aplicación lo rechazó 3 veces seguidas (motivo: El texto ya tiene ese valor).")
    assert not any(event.get("type") == "test_teacher_takeover" for event in events)
    _assert_one_plain_sentence(visible)


def _assert_one_plain_sentence(visible):
    assert "\n" not in visible and "`" not in visible and "{" not in visible
    assert visible.endswith(".") and not any(code in visible for code, _ in ERRORS.values())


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


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "unverified"])
def test_a_silent_end_after_a_refused_edit_explains_it_in_one_sentence(monkeypatch, verified):
    model_calls, tool_calls, events, visible = _run(
        monkeypatch, [[_call(PATCH, "protected")], [_call(PATCH, "literal")]], verified=verified, final="")
    # The loop's own empty-answer retries may ask the model again; no more tools run.
    assert len(model_calls) >= 3 and len(tool_calls) == 2
    assert visible == ("No se guardó el cambio: intenté aplicar un parche y la aplicación lo rechazó "
                       "2 veces seguidas (motivo: El texto buscado no aparece).")
    _assert_one_plain_sentence(visible)
    assert not any(event.get("type") == "test_teacher_takeover" for event in events)


def test_a_silent_end_after_a_saved_edit_gets_no_rejection_text(monkeypatch):
    _, _, _, visible = _run(monkeypatch, [[_call(PATCH, "literal")], [_call(PATCH, "saved")]], final="")
    assert "No se guardó" not in visible


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "unverified"])
def test_the_app_retry_limit_ends_the_turn_with_its_reason(monkeypatch, verified):
    model_calls, tool_calls, events, visible = _run(
        monkeypatch, [[_call(PATCH, "limit", replacements=[{"file": "pages/index.html"}])], [_call(PATCH, "late")]],
        verified=verified)
    assert len(model_calls) == 1 and tool_calls == [(PATCH, "limit")]
    assert visible == ("Detuve el turno sin guardar el cambio: intenté aplicar un parche en pages/index.html "
                       "y la aplicación lo rechazó (motivo: Replacement 1 in pages/index.html: at least 4 "
                       "occurrences, expected 1).")


def test_an_unverified_panel_keeps_going_after_three_refusals(monkeypatch):
    model_calls, _, _, visible = _run(
        monkeypatch, [[_call(PATCH, "protected")], [_call(PATCH, "literal")], [_call(SOURCE, "unchanged")]],
        verified=False)
    assert len(model_calls) == 4 and visible.strip() == "Fin normal."


@pytest.mark.parametrize(("verified", "offered", "blocked", "expected"), [
    (True, {"lookup_tools", PATCH, SOURCE, EDIT, VIEW}, (), {"edit_tools": True, "reason": "ok", "candidates": 1}),
    # Not pinned and not sent by any other way either: the reason why it was not pinned.
    (False, {"lookup_tools", VIEW}, (PATCH, SOURCE, EDIT),
     {"edit_tools": False, "reason": "data_space_unanswered", "candidates": 1}),
    # Not pinned, but the round still sends them (retrieved): what the round sends wins.
    (False, {"lookup_tools", VIEW}, (), {"edit_tools": True, "reason": "ok", "candidates": 1}),
])
def test_the_turn_reports_whether_its_first_round_got_the_edit_tools(monkeypatch, verified, offered, blocked, expected):
    _, _, events, _ = _run(monkeypatch, [], verified=verified, offered=offered, blocked=blocked)
    first = [event for event in events if event.get("type") == "panel_tools"]
    assert first == [{"type": "panel_tools", **expected}]
    model_output = next(i for i, event in enumerate(events) if event.get("delta") or event.get("type") == "round_info")
    assert events.index(first[0]) < model_output


def _diagnose(monkeypatch, servers, context, spaces, offered=frozenset()):
    manager = McpManager()
    for sid in servers:
        manager._connections[sid] = {"name": sid, "transport": "stdio"}
        manager._tools[sid] = [{"name": "app_project_patch", "input_schema": {"type": "object"}}]
    monkeypatch.setattr(copilot, "server_data_spaces", lambda ids: {k: v for k, v in spaces.items() if k in ids})
    copilot.remember_origin_server(manager, context, offered=offered)
    try:
        return copilot.current_panel_tools()
    finally:
        copilot.remember_origin_server(manager, None)


CANVAS = {"origin": {"app_id": "canvas", "data_space_id": "space"}, "view": {"route": "/canvas/p"},
          "active_objects": [{"kind": "app_project", "object_id": "p"}]}


@pytest.mark.parametrize(("servers", "context", "spaces", "reason", "candidates"), [
    (["canvas"], {**CANVAS, "view": {"route": "/projects"}}, {"canvas": "space"}, "route_not_canvas", 1),
    (["canvas"], {**CANVAS, "active_objects": []}, {"canvas": "space"}, "no_active_project", 1),
    (["other"], CANVAS, {}, "no_app_server", 0),
    (["canvas"], {**CANVAS, "origin": {"app_id": "canvas"}}, {}, "panel_without_data_space", 1),
    (["canvas"], CANVAS, {}, "data_space_unanswered", 1),
    (["canvas"], CANVAS, {"canvas": "elsewhere"}, "data_space_mismatch", 1),
    (["canvas", "canvas-2"], CANVAS, {}, "several_servers_unverified", 2),
    (["canvas", "canvas-2"], CANVAS, {"canvas": "space", "canvas-2": "space"}, "several_servers_match", 2),
    (["canvas"], CANVAS, {"canvas": "space"}, "edit_tools_not_published", 1),
])
def test_the_diagnosis_names_only_a_reason_and_a_count(monkeypatch, servers, context, spaces, reason, candidates):
    diagnosis = _diagnose(monkeypatch, servers, context, spaces)
    assert diagnosis == {"type": "panel_tools", "edit_tools": False, "reason": reason, "candidates": candidates}


def test_no_diagnosis_without_the_offered_tools(monkeypatch):
    manager = McpManager()
    copilot.remember_origin_server(manager, CANVAS)
    assert copilot.current_panel_tools() is None


def test_a_raw_receipt_reason_never_reaches_the_sentence(monkeypatch):
    _, _, _, visible = _run(monkeypatch, [[_call(PATCH, "json")]], verified=False, final="")
    assert visible == "No se guardó el cambio: intenté aplicar un parche y la aplicación lo rechazó."
    assert "literal_match" not in visible and "{" not in visible


def test_the_report_follows_the_schemas_the_first_round_sends(monkeypatch):
    _, _, events, _ = _run(monkeypatch, [], offered={"lookup_tools", PATCH, SOURCE, EDIT, VIEW},
                           blocked={PATCH, SOURCE, EDIT})
    assert [event for event in events if event.get("type") == "panel_tools"] == [
        {"type": "panel_tools", "edit_tools": False, "reason": "edit_tools_filtered", "candidates": 1}]


def test_the_diagnosis_reads_the_lookup_the_origin_was_chosen_with(monkeypatch):
    manager = McpManager()
    manager._connections["canvas"] = {"name": "canvas", "transport": "stdio"}
    manager._tools["canvas"] = [{"name": "app_project_patch", "input_schema": {"type": "object"}}]
    lookups = []
    monkeypatch.setattr(copilot, "server_data_spaces", lambda ids: lookups.append(tuple(ids)) or {})
    copilot.remember_origin_server(manager, CANVAS, offered=set())
    try:
        assert copilot.current_panel_tools()["reason"] == "data_space_unanswered"
        assert lookups == [("canvas",)]
    finally:
        copilot.remember_origin_server(manager, None)
