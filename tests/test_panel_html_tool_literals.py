"""Reject text-call delimiters in HTML edit arguments of a panel turn."""

import json

import pytest

import src.hoard_copilot_turn as copilot
from test_fenced_example_not_executed_for_native_models import _patch_common, _run_loop

DELIMITER = "\uff5cDSML\uff5c"
MARKER = f"</{DELIMITER} parameter>"
PATCH = "mcp__fixture__app_project_patch"
EDIT_SOURCE = "mcp__fixture__app_project_edit_source"
UPDATE = "mcp__fixture__app_project_update"
# Exact old/new from the second rejection in the 21:11 field probe.
RECEIPT_LITERAL = f"<div class={MARKER}  <div class="
HTML_REASON = "reserved tool-call marker in panel HTML edit"


def _replacement(file, old, new):
    return {"file": file, "old": old, "new": new}


def _turn(monkeypatch, tool, args, *, transport, panel=True):
    executed, received = [], []
    _patch_common(monkeypatch, executed)
    context = {
        "origin": {"app_id": "fixture", "data_space_id": "test-space"},
        "view": {"route": "/canvas/project"},
        "active_objects": [{"kind": "app_project", "object_id": "project"}],
    }
    copilot.remember_origin_server(
        None, context, offered=set() if panel else None, observations={} if panel else None,
    )
    args = {"id": "project", "expected_revision": "before", **args}
    encoded = json.dumps(args)
    parameters = "".join(
        f'<{DELIMITER}parameter name="{key}" string="false">{json.dumps(value)}'
        f'</{DELIMITER}parameter>'
        for key, value in args.items()
    )
    text = (
        f'<{DELIMITER}tool_calls><{DELIMITER}invoke name="{tool}">{parameters}'
        f'</{DELIMITER}invoke></{DELIMITER}tool_calls>'
    )
    calls = [{"name": tool, "arguments": encoded, "id": "edit-1"}]
    try:
        events = _run_loop(
            monkeypatch, "gpt-4o", [text] if transport == "text" else [],
            native_calls=calls if transport == "native" else None,
            endpoint_url="http://127.0.0.1:9/v1/chat/completions",
            seen_messages=received, max_rounds=3,
        )
    finally:
        copilot.remember_origin_server(None, None)
    notices = [event for event in events if event.get("type") == "tool_output" and event.get("blocked")]
    return executed, notices, events, received


def _assert_blocked(result, field, value, reason=HTML_REASON):
    executed, notices, events, received = result
    assert executed == []
    assert not any(event.get("type") == "tool_start" for event in events)
    [notice] = notices
    assert notice["exit_code"] == 1
    assert field in notice["output"] and str(len(value)) in notice["output"]
    assert reason in notice["output"]
    assert value not in notice["output"] and MARKER not in notice["output"]
    assert len(received) >= 2
    [note] = [row["content"] for row in received[1]
              if row.get("content", "").startswith("[Harness: text tool call rejected]")]
    assert notice["output"] in note
    assert value not in note and MARKER not in note
    if reason == HTML_REASON:
        assert "without reserved" in note
        assert "preserving the count" not in note


@pytest.mark.parametrize("transport", ["native", "text"])
def test_real_balanced_marker_receipt_is_blocked_in_panel_html(monkeypatch, transport):
    args = {"replacements": [_replacement("pages/index.html", RECEIPT_LITERAL, RECEIPT_LITERAL)]}
    result = _turn(monkeypatch, PATCH, args, transport=transport)
    _assert_blocked(result, "replacements[0].old", RECEIPT_LITERAL)


@pytest.mark.parametrize("file,field", [("pages/form.htm", "new"), ("pages/FORM.HTML", "old")])
def test_one_sided_marker_reports_html_rule(monkeypatch, file, field):
    row = _replacement(file, "previous", "replacement")
    row[field] += MARKER
    _assert_blocked(
        _turn(monkeypatch, PATCH, {"replacements": [row]}, transport="native"),
        f"replacements[0].{field}", row[field],
    )


def test_a_marked_html_replacement_blocks_the_whole_mixed_call(monkeypatch):
    docs = _replacement("guide.md", f"Before {MARKER}", f"After {MARKER}")
    html = _replacement("pages/index.html", RECEIPT_LITERAL, RECEIPT_LITERAL)
    _assert_blocked(
        _turn(monkeypatch, PATCH, {"replacements": [docs, html]}, transport="text"),
        "replacements[1].old", RECEIPT_LITERAL,
    )


@pytest.mark.parametrize("transport", ["native", "text"])
def test_positioned_html_edit_checks_its_new_literal(monkeypatch, transport):
    args = {"vsrc": "pages/index.html:8:4", "tag": "label", "change": {"kind": "text", "value": MARKER}}
    _assert_blocked(_turn(monkeypatch, EDIT_SOURCE, args, transport=transport), "change.value", MARKER)


@pytest.mark.parametrize("transport", ["native", "text"])
def test_project_file_update_checks_only_html_bodies(monkeypatch, transport):
    args = {"files": {"guide.md": MARKER, "pages/form.htm": RECEIPT_LITERAL}}
    result = _turn(monkeypatch, UPDATE, args, transport=transport)
    _assert_blocked(result, "files[1]", RECEIPT_LITERAL)
    assert "pages/form.htm" not in result[1][0]["output"]


@pytest.mark.parametrize("scope", [
    "markdown", "direct", "clean-html", "docs-update", "remove-attribute", "unrelated-tool",
])
def test_compatible_edits_still_dispatch(monkeypatch, scope):
    tool = PATCH
    if scope == "docs-update":
        tool, args = UPDATE, {"files": {"guide.md": MARKER, "pages/index.html": "<h1>Title</h1>"}}
    elif scope == "remove-attribute":
        tool = EDIT_SOURCE
        args = {"vsrc": "pages/index.html:8:4", "tag": "label",
                "change": {"kind": "attribute", "name": "title", "value": None}}
    else:
        row = _replacement(
            "guide.md" if scope == "markdown" else "pages/index.html",
            RECEIPT_LITERAL, RECEIPT_LITERAL,
        )
        if scope == "clean-html":
            row.update(old='<div class="field">\nBefore</div>', new='<div class="field">\nAfter</div>')
        if scope == "unrelated-tool":
            tool = "mcp__fixture__app_project_get"
            row["new"] = ""
        args = {"replacements": [row]}
    executed, notices, _, _ = _turn(monkeypatch, tool, args, transport="native", panel=scope != "direct")
    [block] = executed
    assert block.tool_type == tool
    assert json.loads(block.content) == {"id": "project", "expected_revision": "before", **args}
    assert not notices


def test_markdown_retains_the_original_marker_count_error(monkeypatch):
    old = f"An example: {MARKER}"
    args = {"replacements": [_replacement("guide.md", old, "An example.")]}
    _assert_blocked(
        _turn(monkeypatch, PATCH, args, transport="native"),
        "replacements[0].old", old, "reserved tool-call marker counts differ between old and new",
    )
