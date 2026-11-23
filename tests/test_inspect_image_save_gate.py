"""tests/test_inspect_image_save_gate.py — inspect_image writes only with
`save_to` / `unsave`, and then goes through the write gate of a workspace
write; the .json next to a saved crop never replaces a file that is not its own."""
from __future__ import annotations

import json

import pytest
from PIL import Image

from src import tool_capabilities as tc
from src.agent_tools.image_inspect_tool import InspectImageTool
from src.tool_capabilities import ToolEffect, ToolRunSecurityContext, capabilities_for_action, capabilities_for_tool

LOOK = {"action": "view", "path": "plano.png"}


def _effects(args):
    return capabilities_for_action("inspect_image", args).effects


def test_only_a_call_that_saves_or_unsaves_is_a_write():
    assert ToolEffect.WRITE_WORKSPACE not in capabilities_for_tool("inspect_image").effects
    assert ToolEffect.WRITE_WORKSPACE not in _effects(LOOK)
    assert ToolEffect.WRITE_WORKSPACE not in _effects({**LOOK, "save_to": ""})
    assert ToolEffect.WRITE_WORKSPACE not in _effects(json.dumps({**LOOK, "action": "compare"}))
    for args in ({**LOOK, "save_to": "recortes"}, json.dumps({**LOOK, "save_to": "recortes"}),
                 {"action": "compare", "path": "a.png", "path_b": "b.png", "save_to": "x.png"},
                 {"action": "unsave", "path": "recortes/a.png"}, json.dumps({"action": "unsave", "path": "a.png"})):
        effects = _effects(args)
        assert ToolEffect.WRITE_WORKSPACE in effects and ToolEffect.READ_WORKSPACE in effects, args


@pytest.fixture
def asking(monkeypatch, tmp_path):
    monkeypatch.setattr(tc, "tool_approval_mode", lambda: "ask")
    ws = tmp_path / "ws"
    ws.mkdir()
    # A run that already took in outside content: the mode where a write asks.
    return ToolRunSecurityContext(external_untrusted_context_seen=True, external_sources=["web_fetch"],
                                  workspace=str(ws)), ws


def test_a_save_asks_for_a_card_where_a_workspace_write_does_and_a_look_does_not(asking):
    run, _ws = asking
    assert run.decision_for("write_file", {"path": "x.txt", "content": "a"}).allowed is False
    assert run.decision_for("inspect_image", LOOK).allowed is True
    assert run.decision_for("inspect_image", {**LOOK, "action": "compare", "path_b": "b.png"}).allowed is True
    for args in ({**LOOK, "save_to": "recortes"}, {"action": "unsave", "path": "recortes/a.png"},
                 {"action": "compare", "path": "a.png", "path_b": "b.png", "save_to": "par.png"}):
        decision = run.decision_for("inspect_image", args)
        assert decision.allowed is False and "inspect_image" in decision.reason, args


def test_the_trusted_workspace_rule_looks_at_where_it_saves_not_at_what_it_reads(asking, tmp_path):
    run, ws = asking
    run.trusted_workspace = str(ws)
    elsewhere = tmp_path / "elsewhere"
    assert run.decision_for("inspect_image", {**LOOK, "save_to": str(ws / "recortes")}).allowed is True
    # The image read is inside the trusted folder; the crop goes outside it: still a card.
    assert run.decision_for("inspect_image", {"action": "view", "path": str(ws / "plano.png"),
                                              "save_to": str(elsewhere)}).allowed is False
    assert run.decision_for("inspect_image", {"action": "unsave", "path": str(elsewhere / "a.png")}).allowed is False


def test_a_clean_run_in_ask_mode_is_unchanged(monkeypatch):
    monkeypatch.setattr(tc, "tool_approval_mode", lambda: "ask")
    run = ToolRunSecurityContext()
    assert run.decision_for("inspect_image", {**LOOK, "save_to": "recortes"}).allowed is True


# --- the .json next to the PNG -------------------------------------------------

async def _run(args):
    return await InspectImageTool().execute(json.dumps(args), {})


def _png(path, color="white"):
    Image.new("RGB", (40, 30), color).save(path)
    return str(path)


@pytest.mark.parametrize("overwrite", [False, True])
async def test_a_foreign_json_is_never_replaced_and_nothing_is_written(tmp_path, overwrite):
    src = _png(tmp_path / "plano.png")
    package = tmp_path / "package.json"
    package.write_text('{"name": "mine"}', encoding="utf-8")
    result = await _run({"action": "view", "path": src, "save_to": str(tmp_path / "package.png"),
                         "overwrite": overwrite})
    assert result["exit_code"] == 1 and "package.json" in result["error"] and "not written by inspect_image" in result["error"]
    assert package.read_text(encoding="utf-8") == '{"name": "mine"}'
    assert not (tmp_path / "package.png").exists()


async def test_a_json_of_another_crop_needs_overwrite_and_only_then_is_replaced(tmp_path):
    src = _png(tmp_path / "plano.png")
    other = _png(tmp_path / "otro.png", "red")
    target = str(tmp_path / "recorte.png")
    assert (await _run({"action": "view", "path": src, "save_to": target}))["exit_code"] == 0
    first_json = (tmp_path / "recorte.json").read_text(encoding="utf-8")
    # Same file name, other crop: the PNG rule already refuses; the .json says so too.
    refused = await _run({"action": "view", "path": other, "save_to": target})
    assert refused["exit_code"] == 1
    assert (tmp_path / "recorte.json").read_text(encoding="utf-8") == first_json
    replaced = await _run({"action": "view", "path": other, "save_to": target, "overwrite": True})
    assert replaced["exit_code"] == 0
    assert json.loads((tmp_path / "recorte.json").read_text(encoding="utf-8"))["source"] == other


async def test_a_png_with_a_stray_foreign_json_is_refused_even_if_the_png_is_new(tmp_path):
    src = _png(tmp_path / "plano.png")
    (tmp_path / "config.json").write_text("[1, 2]", encoding="utf-8")  # not even an object
    result = await _run({"action": "view", "path": src, "save_to": str(tmp_path / "config.png")})
    assert result["exit_code"] == 1
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == "[1, 2]"
