"""The current panel guide and source outlive older chat history."""
import json

import pytest

from services.hoard_copilot import context_message, normalize_context
from src.context_budget import CurrentRequestCapacityError
from src.context_compactor import trim_for_context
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
    result = trim_for_context(messages, budget, reserve_tokens=0, preserve_current_request=True)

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

def test_current_editing_context_cannot_exceed_the_input_limit():
    panel = context_message(normalize_context({
        "origin": {"app_id": "synthetic", "data_space_id": "qa"},
        "view": {"source_editing": {"instruction": "Conserva los controles.",
                                    "current": {"source": "Nombre " * 2000}}},
    }))
    messages = [{"role": "system", "content": "Edita el proyecto."}, panel,
                {"role": "user", "content": "Añade un teléfono."}]
    with pytest.raises(CurrentRequestCapacityError):
        trim_for_context(messages, 512, reserve_tokens=0, preserve_current_request=True)
