"""The current panel guide and source outlive older chat history."""
import json

import pytest

from services.hoard_copilot import context_message, normalize_context
from src.context_compactor import prepare_current_request_input, trim_for_context
from src.model_context import estimate_tokens


def test_current_editing_context_survives_an_over_budget_history():
    budget = 200_000
    prefix = "<main><h1>Taller de papel</h1><form><label for='name'>Nombre</label></form></main>"
    padding = 65_536 - len(prefix.encode("utf-8")) - len("<p></p>")
    page = prefix + "<p>" + "á" * (padding // 2) + "x" * (padding % 2) + "</p>"
    assert len(page.encode("utf-8")) == 65_536
    guide = "Conserva los controles existentes. Modifica el formulario abierto con la revisión indicada."
    panel = context_message(normalize_context({
        "origin": {"app_id": "synthetic", "data_space_id": "qa"},
        "view": {"source_editing": {"instruction": guide, "current": {
            "path": "pages/index.html", "source": page, "revision": "saved",
        }}},
    }))
    preset = {"role": "system", "content": "Utiliza las herramientas del proyecto."}
    request = {"role": "user", "content": "Añade un teléfono opcional."}
    history = [
        {"role": "user" if index % 2 == 0 else "assistant",
         "content": f"Registro histórico {index}.\n" + "La sesión anterior guardó una prueba independiente. " * 350}
        for index in range(60)
    ]
    messages = [preset, *history, panel, request]

    assert estimate_tokens(messages) > budget
    prepared, allowance = prepare_current_request_input(
        messages, budget, 1_048_576, output_reserve=512, tool_reserve=256, explicit=False,
    )
    assert prepared == messages and allowance == budget
    result = trim_for_context(prepared, allowance, reserve_tokens=0, preserve_current_request=True)

    assert estimate_tokens(result) <= budget
    assert result[0] == preset and result[-1] == request
    kept = [message for message in history if message in result]
    assert kept and kept == history[-len(kept):] and history[0] not in result
    assert panel in result
    text = next(message["content"] for message in result if message == panel)
    editing = json.loads(text.split("\n", 1)[1])["view"]["source_editing"]
    assert editing["instruction"] == guide
    assert editing["current"]["source"] == page


def test_context_without_active_source_editing_keeps_its_usual_priority():
    context = normalize_context({"origin": {"app_id": "synthetic", "data_space_id": "qa"},
                                 "view": {"route": "/projects"}})
    assert set(context_message(context)) == {"role", "content"}

@pytest.mark.parametrize("explicit,budget,manifest_entries", [
    (True, 8192, 2),
    (False, 200_000, 6000),
])
def test_over_budget_snapshot_keeps_guide_exact_target_and_request(explicit, budget, manifest_entries):
    path = "pages/index.html"
    guide = "Conserva los controles."
    manifest = [{"path": f"assets/file-{i:05d}.css", "bytes": 20, "sha256": "f" * 64}
                for i in range(manifest_entries)]
    panel = context_message(normalize_context({
        "origin": {"app_id": "synthetic", "data_space_id": "qa"},
        "view": {"source_editing": {"instruction": guide, "current": {
            "path": path, "revision": "saved", "source": "<p>" + "ñ" * 32_764 + "</p>",
            "file_manifest": manifest,
        }}},
    }))
    request = {"role": "user", "content": "Añade un teléfono."}
    messages = [{"role": "system", "content": "Edita el proyecto."}, panel, request]
    assert estimate_tokens(messages) > budget

    prepared, allowance = prepare_current_request_input(
        messages, budget, 1_048_576, output_reserve=512, tool_reserve=256, explicit=explicit,
    )
    assert allowance == budget
    for candidate in (messages, prepared):
        result = trim_for_context(candidate, allowance, reserve_tokens=0, preserve_current_request=True)
        assert estimate_tokens(result) <= budget
        assert result[-1] == request
        prompt = next(message for message in result if message.get("_protected"))
        header, payload = prompt["content"].split("\n", 1)
        assert "app_project_get" in header and "current.path in file_paths" in header
        editing = json.loads(payload)["view"]["source_editing"]
        assert editing["instruction"] == guide
        current = editing["current"]
        assert current["path"] == path and current["revision"] == "saved"
        assert "source" not in current
        if explicit:
            assert current["file_manifest"] == manifest
        else:
            assert current["file_manifest_truncated"] is True
            assert "file_manifest" not in current

    original = json.loads(panel["content"].split("\n", 1)[1])["view"]["source_editing"]["current"]
    assert original["source"].startswith("<p>") and original["file_manifest"] == manifest


def test_route_keeps_inline_source_when_required_input_fits_after_reserves():
    panel = context_message(normalize_context({
        "origin": {"app_id": "synthetic", "data_space_id": "qa"},
        "view": {"source_editing": {"instruction": "Edit the open page.", "current": {
            "path": "pages/index.html", "revision": "draft", "source": "<p>First draft</p>",
        }}},
    }))
    request = {"role": "user", "content": "Change the title."}
    messages = [panel, request]
    used = estimate_tokens(messages)

    prepared, allowance = prepare_current_request_input(
        messages, used + 120, used + 150, output_reserve=70, tool_reserve=80, explicit=True,
    )

    assert allowance == used
    assert prepared == messages
