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
    assert rejection.message().endswith("Resend the complete call. The value must end with its closing tag.")
    assert rejection.message("es-ES").endswith(
        "Reenvía la llamada completa. El valor debe terminar con su etiqueta de cierre."
    )
    assert value not in rejection.message()


# This is the marked argument received by the tool. The provider frames
# for that turn were not captured.
MARKED_OLD = "          <div class=</｜DSML｜ parameter>_type"


@pytest.mark.parametrize("native", [False, True], ids=["text", "native"])
def test_reserved_markup_in_old_never_forms_an_executable_block(native, caplog):
    from src.agent_loop import _resolve_tool_blocks

    replacement = {"file": "pages/index.html", "old": MARKED_OLD, "new": "x"}
    arguments = {"id": "fixture", "replacements": [replacement]}
    replies = [{"id": "fixture-call", "name": NAME, "arguments": json.dumps(arguments)}] if native else []
    # Escaping the separator inside the JSON keeps it in the value until the
    # replacement array is decoded. The outer tags use actual fullwidth bars.
    content = "" if native else wrapped(OPEN + parameter(
        "replacements", json.dumps([replacement]), string="false",
    ) + CLOSE)
    rejections = []
    blocks, _, _ = _resolve_tool_blocks(content, replies, 1, is_api_model=True, text_call_rejections=rejections)
    forwarded = [json.loads(block.content)["replacements"][0] for block in blocks]
    assert not forwarded, f"would dispatch replacements: {forwarded!r}"
    [rejection] = rejections
    assert rejection.parameter == "replacements[0].old"
    assert rejection.characters == len(replacement["old"])
    assert rejection.tool == NAME
    if native:
        assert rejection.parameter_closed is None and rejection.invocation_closed is None
        assert "unknown" in rejection.message()
    else:
        assert rejection.parameter_closed and rejection.invocation_closed
    en = rejection.message()
    es = rejection.message("es-ES")
    assert "reserved tool-call marker counts differ between old and new" in en
    assert en.endswith("The patch requires preserving the count of each reserved marker from old to new.")
    assert "old y new tienen recuentos distintos de marcas reservadas" in es
    assert es.endswith("El parche exige conservar el recuento de cada marca reservada entre old y new.")
    assert replacement["old"] not in en and replacement["old"] not in es
    assert replacement["old"] not in caplog.text


@pytest.mark.parametrize("separators", [("｜", "｜"), ("||", "||"), ("|｜", "｜|")])
@pytest.mark.parametrize("string_attr", [' string="false"', ""])
def test_replacement_array_preserves_literal_complete_values_with_delimiter_variations(separators, string_attr):
    left, right = separators
    prefix = f"{left} DSML {right}"
    old = ' \n<input type="tel" title="Straight and “curly”">\n '
    new = ' \n<input type="tel" name="phone" data-note="a=b">\n '
    items = [{"file": "pages/index.html", "old": old, "new": new}]
    text = (
        f"< {prefix} tool_calls >"
        f'<{prefix} invoke name="{NAME}">'
        f'<{prefix} parameter name="replacements"{string_attr}>{json.dumps(items)}'
        f"</ {prefix} parameter ></ {prefix} invoke ></ {prefix} tool_calls >"
    )
    [block] = parse_tool_blocks(text, skip_fenced=True)
    assert json.loads(block.content)["replacements"] == items


@pytest.mark.parametrize("old,new", [
    ('<div class="notice">', '<div class="message">'),
    ('class="notice"', 'class="message"'),
    ('tokens=', 'markers='),
    ('<p>old =</p>', '<p>new =</p>'),
    ('<input type=', '<input type='),
    ('<div class=', ''),
    ('p::before { content: "<div class=', 'p::before { content: "<span class='),
    ('const line = \x60<input type=', 'const line = \x60<input name='),
    ('<input type=', '<input data-example="yes" type='),
    ('The code sample starts with \x60<input type=', 'This sample starts with \x60<input type='),
])
@pytest.mark.parametrize("native", [False, True], ids=["text", "native"])
def test_patch_values_without_reserved_markup_reach_the_tool(old, new, native):
    from src.agent_loop import _resolve_tool_blocks

    items = [{"file": "pages/index.html", "old": old, "new": new}]
    text = "" if native else wrapped(OPEN + parameter(
        "replacements", json.dumps(items), string="false",
    ) + CLOSE)
    calls = [{"id": "complete", "name": NAME, "arguments": json.dumps({"replacements": items})}] if native else []
    rejections = []
    blocks, used_native, _ = _resolve_tool_blocks(text, calls, 1, is_api_model=True, text_call_rejections=rejections)
    [block] = blocks
    assert used_native is native and not rejections
    assert json.loads(block.content)["replacements"] == items


def test_rejected_native_replacement_does_not_fall_back_to_prose_tools():
    from src.agent_loop import _resolve_tool_blocks

    items = [{"old": MARKED_OLD, "new": ""}]
    calls = [{"id": "damaged", "name": NAME, "arguments": json.dumps({"replacements": items})}]
    text = wrapped(OPEN + parameter("replacements", '[{"old":"<p>old</p>","new":"<p>new</p>"}]',
                                    string="false") + CLOSE)
    rejections = []
    blocks, _, converted = _resolve_tool_blocks(text, calls, 1, is_api_model=True, text_call_rejections=rejections)
    assert blocks == [] and converted == [] and len(rejections) == 1


def test_reserved_markup_in_new_rejects_the_whole_transaction():
    items = [
        {"file": "pages/index.html", "old": '<p>Before</p>', "new": '<p>After</p>'},
        {"file": "pages/index.html", "old": '<div class="notice">', "new": MARKED_OLD},
    ]
    text = wrapped(OPEN + parameter("replacements", json.dumps(items), string="false") + CLOSE)
    rejections = []
    assert parse_tool_blocks(text, skip_fenced=True, rejections=rejections) == []
    [rejection] = rejections
    assert rejection.parameter == "replacements[1].new" and rejection.characters == len(items[1]["new"])


@pytest.mark.parametrize("native", [False, True], ids=["text", "native"])
@pytest.mark.parametrize(("old_marks", "new_marks", "blocked_side"), [
    (("parameter",), ("parameter",), None),
    (("parameter", "parameter"), ("parameter", "parameter"), None),
    (("parameter",), (), "old"),
    ((), ("parameter",), "new"),
    (("parameter", "parameter"), ("parameter",), "old"),
    (("parameter",), ("parameter", "parameter"), "new"),
    (("parameter",), ("invoke",), "old"),
], ids=["preserve-one", "preserve-two", "remove", "insert", "remove-one-of-two", "add-second", "different-tag"])
def test_patch_documentation_preserves_matching_marker_counts(old_marks, new_marks, blocked_side, native):
    from src.agent_loop import _resolve_tool_blocks

    old = "In the manual: " + " ".join(f"</{PREFIX} {mark}>" for mark in old_marks) + " ends a value."
    new = "In this guide: " + " ".join(f"</{PREFIX} {mark}>" for mark in new_marks) + " ends a value."
    items = [{"file": "notes.md", "old": old, "new": new}]
    arguments = {"replacements": items}
    text = "" if native else wrapped(OPEN + parameter(
        "replacements", json.dumps(items), string="false",
    ) + CLOSE)
    calls = [{"id": "documentation", "name": NAME, "arguments": json.dumps(arguments)}] if native else []
    rejections = []
    blocks, used_native, _ = _resolve_tool_blocks(text, calls, 1, is_api_model=True, text_call_rejections=rejections)

    if blocked_side is None:
        assert not rejections, [receipt.message() for receipt in rejections]
        [block] = blocks
        assert used_native is native and block.tool_type == NAME
        assert json.loads(block.content) == arguments
    else:
        assert not blocks
        [receipt] = rejections
        value = items[0][blocked_side]
        assert receipt.parameter == f"replacements[0].{blocked_side}"
        assert receipt.characters == len(value)
        assert value not in receipt.message()
        assert PREFIX not in receipt.message()


@pytest.mark.parametrize("native", [False, True], ids=["text", "native"])
@pytest.mark.parametrize("mismatch", [False, True])
def test_simple_patch_applies_the_same_marker_rule(native, mismatch):
    from src.agent_loop import _resolve_tool_blocks

    old = MARKED_OLD
    new = 'text with "straight quotes"' if mismatch else old.replace("div", "aside")
    arguments = {"file": "notes.md", "old": old, "new": new}
    # Encode the test marker so it belongs to the argument rather than the DSML envelope.
    text = "" if native else wrapped(OPEN + "".join(
        parameter(key, json.dumps(value), string="false") for key, value in arguments.items()
    ) + CLOSE)
    calls = [{"id": "simple", "name": NAME, "arguments": json.dumps(arguments)}] if native else []
    rejections = []
    blocks, used_native, _ = _resolve_tool_blocks(text, calls, 1, is_api_model=True, text_call_rejections=rejections)
    if mismatch:
        assert not blocks
        [notice] = rejections
        assert notice.parameter == "old" and notice.characters == len(old)
        assert old not in notice.message() and "preserving the count" in notice.message()
    else:
        assert not rejections and used_native is native
        assert json.loads(blocks[0].content) == arguments
