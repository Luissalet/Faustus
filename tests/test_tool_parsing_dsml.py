"""Literal argument handling for the text tool-call format."""
import json
import logging

import pytest

import src.agent_tools  # noqa: F401  (break the existing import cycle)
from src.tool_parsing import parse_tool_blocks, strip_tool_blocks


NAME = "mcp__fixture__app_project_patch"
PREFIX = "｜DSML｜"
HTML = '<div class="field new-field">\n  <label for="telefono">Teléfono</label>\n</div>'
OPEN = f'<{PREFIX}invoke name="{NAME}">'
CLOSE = f'</{PREFIX}invoke>'


def parameter(name, value, *, string="true"):
    return f'<{PREFIX}parameter name="{name}" string="{string}">{value}</{PREFIX} parameter>'


def wrapped(body):
    return f"Voy a editar.\n<{PREFIX}tool_calls>{body}</{PREFIX}tool_calls>"


@pytest.mark.parametrize("old", [HTML, "\n  " + HTML + "\n", 'id="telefono"'])
def test_old_is_the_exact_text_between_parameter_tags(old):
    text = wrapped(OPEN + parameter("old", old) + CLOSE)
    [block] = parse_tool_blocks(text, skip_fenced=True)
    assert block.tool_type == NAME
    assert json.loads(block.content) == {"old": old}
    assert strip_tool_blocks(text, skip_fenced=True) == "Voy a editar."


def test_replacements_json_preserves_escaped_quotes_and_newlines():
    items = [{"old": HTML, "new": HTML.replace('for="telefono"', 'for="phone"') + "\n"
                                   '<input id="telefono" value="&quot;literal&quot;">'}]
    raw = json.dumps(items, ensure_ascii=False)
    text = wrapped(OPEN + parameter("replacements", raw, string="false") + CLOSE)
    [block] = parse_tool_blocks(text, skip_fenced=True)
    assert json.loads(block.content)["replacements"] == items


def test_xml_looking_text_is_part_of_the_literal_value():
    old = HTML + "\n<template></parameter></invoke></tool_call></template>"
    text = wrapped(OPEN + parameter("old", old) + CLOSE)
    [block] = parse_tool_blocks(text, skip_fenced=True)
    assert json.loads(block.content) == {"old": old}
    assert strip_tool_blocks(text, skip_fenced=True) == "Voy a editar."


@pytest.mark.parametrize("tail", [
    "</｜DSML｜ parameter>,</｜DSML｜ invoke_terminal_call_placeholder",
    "</｜DSML｜ invoke></｜DSML｜tool_calls>",
    "</｜DSML｜ invoke></｜DSML｜tool_calls> trailing prose",
])
def test_truncated_call_never_dispatches_partial_old(tail, caplog):
    start = f'Voy a editar.\n<{PREFIX}tool_calls>{OPEN}'
    if tail.startswith("</｜DSML｜ parameter>"):
        text = start + f'<{PREFIX}parameter name="old" string="true"><div class=' + tail
    else:
        text = start + parameter("path", "pages/index.html")
        text += f'<{PREFIX}parameter name="old" string="true">id=' + tail
    with caplog.at_level(logging.WARNING, logger="src.tool_parsing"):
        assert parse_tool_blocks(text, skip_fenced=True) == []
    assert "missing closing" in caplog.text
    expected = "Voy a editar.\n trailing prose" if tail.endswith("trailing prose") else "Voy a editar."
    assert strip_tool_blocks(text, skip_fenced=True) == expected



def test_string_parameter_does_not_decode_json_looking_literal():
    value = '{"old":"id=\\"telefono\\""}'
    [block] = parse_tool_blocks(wrapped(OPEN + parameter("old", value) + CLOSE), skip_fenced=True)
    assert json.loads(block.content) == {"old": value}


@pytest.mark.parametrize("body,reason", [
    (OPEN + parameter("replacements", '["unfinished', string="false") + CLOSE,
     "invalid JSON"),
    (OPEN + '<｜DSML｜parameter name="old" string="true"><div class='
     + parameter("new", HTML) + CLOSE,
     "missing closing parameter"),
])
def test_invalid_parameter_is_rejected_with_its_reason(body, reason, caplog):
    with caplog.at_level(logging.WARNING, logger="src.tool_parsing"):
        assert parse_tool_blocks(wrapped(body), skip_fenced=True) == []
    assert reason in caplog.text


def test_complete_native_call_keeps_precedence_and_literal_values():
    from src.agent_loop import _resolve_tool_blocks

    native_call = {"id": "fixture", "name": NAME, "arguments": json.dumps({"old": HTML})}
    textual = wrapped(OPEN + parameter("old", 'id="otro"') + CLOSE)
    blocks, used_native, converted = _resolve_tool_blocks(textual, [native_call], 0, is_api_model=True)
    assert used_native and converted == [native_call]
    assert [json.loads(block.content) for block in blocks] == [{"old": HTML}]


@pytest.mark.parametrize("skip_fenced", [False, True])
@pytest.mark.parametrize("truncated", [False, True])
def test_text_call_in_python_fence_never_dispatches_as_code(skip_fenced, truncated, caplog):
    value = '<div class="borde">Etiqueta</div>'
    param = parameter("old", value)
    if truncated:
        param = param.split(f"</{PREFIX} parameter>", 1)[0]
    text = "Voy a editar.\n```python\n" + wrapped(OPEN + param + CLOSE).split("\n", 1)[1] + "\n```"
    rejections = []
    blocks = parse_tool_blocks(text, skip_fenced=skip_fenced, rejections=rejections)

    if not truncated:
        [block] = blocks
        assert block.tool_type == NAME
        assert json.loads(block.content) == {"old": value}
        assert rejections == []
    else:
        assert blocks == []
        [rejection] = rejections
        assert "missing closing parameter tag" in caplog.text
        assert rejection.tool == NAME
        assert rejection.parameter == "old"
        assert rejection.characters == len(value)
        assert not rejection.parameter_closed and rejection.invocation_closed
        es = rejection.message("es")
        assert f"Caracteres recibidos: {len(value)}" in es
        assert "Cierre del parámetro: no" in es and "Cierre de la invocación: sí" in es
        assert value not in es
    assert strip_tool_blocks(text, skip_fenced=skip_fenced) == "Voy a editar."
    assert all("\ufffc" not in block.content for block in blocks)


def test_shape_of_missing_invoke_close_does_not_include_the_value():
    value = 'id="no divulgar"'
    text = wrapped(OPEN + parameter("old", value))
    rejections = []
    assert parse_tool_blocks(text, rejections=rejections) == []
    [rejection] = rejections
    assert rejection.characters == len(value)
    assert rejection.parameter_closed and not rejection.invocation_closed
    assert "missing closing invoke tag" in rejection.message()
    assert value not in rejection.message()
