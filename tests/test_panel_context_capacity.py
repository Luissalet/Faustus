"""The panel editing context never costs the current request its place:
synthetic messages through the real candidate preparation and trimmer."""
import json

import pytest

from services.hoard_copilot import context_message, normalize_context
from src import context_compactor, llm_core, model_context
from tests.test_current_request_context import prepare

PK = "pages/index.html"
REV = "draft-012"
SOURCE = "<p>Texto sin guardar. QA_INLINE_DRAFT.</p>"
PRESET = {"role": "system", "content": "Mantén el formato del documento."}
OLD = [
    {"role": "user", "content": "Historial antiguo " * 4000},
    {"role": "assistant", "content": "Respuesta antigua " * 4000},
]
DATA_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="


@pytest.fixture(autouse=True)
def route_mode(monkeypatch):
    monkeypatch.setattr(llm_core, "_is_self_hosted_openai_compatible", lambda url: True)
    monkeypatch.setattr(llm_core, "_is_local_ollama_target", lambda url: False)
    monkeypatch.setattr(llm_core, "is_sparks_url", lambda url: True)
    monkeypatch.setattr(context_compactor, "get_setting", lambda key, default=None: default)


def panel(*, current=None, **extra):
    return context_message(normalize_context({
        "origin": {"app_id": "fixture", "data_space_id": "fixture-space"},
        "project": {"external_project_id": "fixture-project"},
        "view": {"source_editing": {
            "instruction": "Respeta el borrador y la selección.",
            "current": current if current is not None else {
                "path": PK, "revision": REV, "source": SOURCE,
            },
        }},
        **extra,
    }))


def editing_current(messages):
    for message in messages:
        content = message.get("content")
        if isinstance(content, str) and '"source_editing"' in content:
            payload = json.loads(content.split("\n", 1)[1])
            return payload["view"]["source_editing"]["current"]
    return {}


def human(body):
    return {"role": "user", "content": body}


def image():
    return {"type": "image_url", "image_url": {"url": DATA_URL}}


def tool_pair(call_id, value, name="read_file"):
    return [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function",
             "function": {"name": name, "arguments": json.dumps({"path": PK})}},
        ]},
        {"role": "tool", "tool_call_id": call_id, "content": value},
    ]


def assert_intact(messages, requested, *tool_messages):
    assert requested in messages, [
        (m.get("role"), model_context.estimate_tokens([m])) for m in messages
    ]
    for message in tool_messages:
        assert message in messages


def test_auto_window_dispatches_user_and_tool_result(monkeypatch):
    user = human("Revisa este bloque, luego aplica el resultado. " + "abc123 " * 5000)
    call, result = tool_pair("qa-read", "QA_TOOL_RESULT " + "xyz789 " * 2000)
    messages = [PRESET, panel(), *OLD, user, call, result]
    soft = int(16384 * 0.85)
    required = model_context.estimate_tokens([PRESET, panel(), user, call, result])
    assert soft < required < 16384 - 512
    print(f"auto: effective={soft}, required={required}, window=16384, output=512")
    got = prepare(monkeypatch, messages, window=16384, output=512)
    print(f"auto: dispatched={model_context.estimate_tokens(got)}")
    assert_intact(got, user, call, result)


def test_auto_million_window_dispatches_long_current_prompt(monkeypatch):
    user = human("Revisa el bloque entero. " + "abc123 " * 100000)
    assert 200000 < model_context.estimate_tokens([user]) < 1048576 - 512
    got = prepare(monkeypatch, [PRESET, panel(), *OLD, user], window=1048576, output=512)
    assert_intact(got, user)


def test_small_explicit_budget_drops_large_selection_before_rejecting_turn(monkeypatch):
    user = human("Cambia exclusivamente la etiqueta del formulario.")
    context = panel(selection={"text": "QA_SELECTED_TEXT " * 950})
    prepared = prepare(monkeypatch, [PRESET, *OLD, context, user], window=65536,
                       output=512, turn=4096)
    assert_intact(prepared, user)
    # The selection goes before the small inline source does.
    assert editing_current(prepared).get("source") == SOURCE


def test_legacy_history_trim_keeps_current_image_and_tool_pair():
    user = human([{"type": "text", "text": "QA_CURR: " + "abc123 " * 870}, image()])
    call, result = tool_pair("qa-legacy", "QA_TOOL_RESULT " + "x" * 800)
    context = panel(selection={"text": "Seleccion " * 400})
    assert model_context.estimate_tokens([PRESET, user, call, result]) < 4096
    assert model_context.estimate_tokens([PRESET, context, user, call, result]) > 4096
    got = context_compactor.trim_for_context([PRESET, *OLD, context, user, call, result],
                                              4096, reserve_tokens=0)
    print("legacy:", [(m.get("role"), model_context.estimate_tokens([m])) for m in got])
    assert_intact(got, user, call, result)


def test_current_images_and_tools_survive_history_trim_when_they_fit(monkeypatch):
    user = human([{"type": "text", "text": "Lee el icono adjunto."}, image()])
    call, result = tool_pair("qa-control", "QA_TOOL_RESULT xyz789")
    got = prepare(monkeypatch, [PRESET, *OLD, panel(), user, call, result],
                  window=65536, output=512, turn=4096)
    print("control:", [(m.get("role"), model_context.estimate_tokens([m])) for m in got])
    assert_intact(got, user, call, result)
    assert all(m not in got for m in OLD)
    assert model_context.estimate_tokens(got) <= 4096


def test_native_tool_images_that_would_be_pruned_do_not_block_dispatch(monkeypatch):
    user = human("Observa las capturas sucesivas. " + "abc123 " * 5400)
    rounds = []
    results = []
    for index in range(3):
        call, result = tool_pair(f"qa-shot-{index}", f"QA_OBSERVATION_{index}", "screenshot")
        results.append(result)
        rounds.extend([
            call, result,
            {
                "role": "user",
                "metadata": {"source": "tool result: screenshot", "trusted": False},
                "content": [{"type": "text", "text": f"QA_SCREEN_{index}"}, image()],
            },
        ])
    messages = [PRESET, panel(), user, *rounds]
    full = model_context.estimate_tokens(messages)
    pruned = model_context.estimate_tokens(context_compactor.prune_tool_images(messages, 1))
    cap = int(16384 * 0.85)
    assert pruned < cap < full < 16384 - 512
    print(f"tool images: before={full}, after={pruned}, cap={cap}")
    got = prepare(monkeypatch, messages, window=16384, output=512)
    assert_intact(got, user, *results)
    assert sum(block.get("type") == "image_url" for m in got
               for block in (m.get("content") if isinstance(m.get("content"), list) else [])) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("large_selection", [False, True], ids=["control", "large-selection"])
async def test_chat_stream_with_explicit_budget_dispatches_the_user(monkeypatch, tmp_path, large_selection):
    import httpx
    from fastapi import FastAPI
    from routes import chat_routes
    from services import hoard_copilot
    from src import agent_loop, hoard_copilot_turn, tool_index, tool_utils
    from src.mcp_manager import McpManager
    from tests.test_foreground_model_routing import _chat_stream_endpoint

    endpoint_url = "http://127.0.0.1:9/v1"
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", {}, endpoint_url=endpoint_url)
    build_context = chat_routes.build_chat_context

    async def with_prior_turn(*args, **kwargs):
        ctx = await build_context(*args, **kwargs)
        ctx.messages = list(ctx.route_messages)
        return ctx

    monkeypatch.setattr(chat_routes, "build_chat_context", with_prior_turn)
    store = hoard_copilot.HoardCopilotStore(str(tmp_path / "panel.sqlite"))
    manager = McpManager()
    async def no_app(*args, **kwargs):
        return None

    monkeypatch.setattr(hoard_copilot, "get_store", lambda: store)
    monkeypatch.setattr(hoard_copilot, "refresh_global_model", lambda session: None)
    monkeypatch.setattr(hoard_copilot_turn, "connect_origin_app", no_app)
    monkeypatch.setattr(chat_routes, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(chat_routes, "stream_agent_loop", agent_loop.stream_agent_loop)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
    monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(tool_index, "get_tool_index", lambda: None)
    monkeypatch.setattr(agent_loop, "_build_base_prompt", lambda *args, **kwargs: ("Edita el formulario.", None))
    monkeypatch.setattr(agent_loop, "_agent_route_tool_mode", lambda *args, **kwargs: (True, False, True))
    monkeypatch.setattr(model_context, "budget_context_for_model", lambda *args, **kwargs: 65536)
    monkeypatch.setattr(llm_core, "is_sparks_url", lambda url: False)
    calls = []

    async def backend(url, model, messages, **kwargs):
        calls.append(messages)
        yield 'data: {"delta":"QA_BACKEND_OK"}\n\n'
        yield 'data: {"type":"finish","finish_reason":"stop"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", backend)
    context = {
        "origin": {"app_id": "synthetic", "data_space_id": "fixture-space"},
        "view": {"source_editing": {"instruction": "Respeta el borrador activo.",
                                  "current": {"path": PK, "revision": REV, "source": SOURCE}}},
    }
    if large_selection:
        context["selection"] = {"text": "QA_SELECTED_TEXT " * 950}
    store.attach("session-1", context, "alice")

    web = FastAPI()
    web.add_api_route("/api/chat_stream", endpoint, methods=["POST"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="http://test") as client:
        response = await client.post("/api/chat_stream", json={
            "session": "session-1", "message": "hello", "mode": "agent",
            "input_token_budget": 4096, "hoard_context": context,
        })
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
    errors = [{k: event[k] for k in ("type", "status", "error", "error_class") if k in event}
              for event in events if "error" in event or event.get("type") == "error"]
    print(f"chat stream: http={response.status_code}, dispatched={len(calls)}, errors={errors}")
    assert response.status_code == 200 and "data: [DONE]" in response.text
    assert "QA_BACKEND_OK" in response.text and calls, errors
    assert any(m.get("role") == "user" and m.get("content") == "hello" for m in calls[0])


def test_legacy_history_trim_keeps_the_current_result_with_its_call():
    user = human([{"type": "text", "text": "QA_CURR: Revisa la captura y conserva los datos."}, image()])
    call, result = tool_pair("qa-legacy-result", "QA_TOOL_RESULT " + "x" * 1300)
    call["tool_calls"][0]["function"]["arguments"] = json.dumps({"path": PK, "notes": "a" * 1400})
    empty_selection = panel(selection={"text": ""})
    allowance = 4000 - model_context.estimate_tokens([PRESET, empty_selection, result])
    context = panel(selection={"text": "x" * int(allowance / 0.3)})
    assert model_context.estimate_tokens([PRESET, user, call, result]) < 4096
    assert model_context.estimate_tokens([PRESET, context, result]) <= 4096
    assert model_context.estimate_tokens([PRESET, context, call, result]) > 4096
    got = context_compactor.trim_for_context([PRESET, *OLD, context, user, call, result],
                                              4096, reserve_tokens=0)
    print(f"legacy result: user={user in got}, call={call in got}, result={result in got}")
    assert result in got
    assert_intact(got, user, call)

