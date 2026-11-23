"""tests/test_inspect_image_crops_saved.py — `save_to` of inspect_image view and
compare (the crop that was shown is kept as PNG + .json), `unsave`, and the
zoom of image B in `compare` following A unless `zoom_b` says otherwise."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PIL import Image

from src import document_processor as dp
from src.agent_tools.image_inspect_tool import InspectImageTool


def _png(path, w=400, h=300, color="white"):
    Image.new("RGB", (w, h), color).save(path)
    return str(path)


async def _run(args, ctx=None):
    return await InspectImageTool().execute(json.dumps(args), ctx or {})


async def test_view_saves_the_crop_in_a_folder_named_after_box_and_zoom(tmp_path):
    src = _png(tmp_path / "plano.png")
    out = tmp_path / "recortes"
    result = await _run({"action": "view", "path": src, "region": [0.0, 0.0, 0.5, 0.5],
                         "zoom": 2, "save_to": str(out)})
    assert result["exit_code"] == 0
    (saved,) = result["saved"]
    assert saved["path"].endswith("plano_box0000-0000-0500-0500_z2.png")
    assert saved["path"] in result["output"]
    # The file is the image that was shown: 200x150 crop, doubled.
    assert Image.open(saved["path"]).size == (400, 300) == tuple(saved["size"])
    meta = json.loads(open(saved["json"], encoding="utf-8").read())
    assert meta["saved_by"] == "inspect_image"
    assert meta["box_px"] == [0, 0, 200, 150] and meta["zoom"] == 2.0 and meta["action"] == "view"
    assert meta["sha256"] == saved["sha256"] == hashlib.sha256(open(saved["path"], "rb").read()).hexdigest()
    assert meta["source"] == src


async def test_view_exact_png_name_and_same_look_twice_is_fine(tmp_path):
    src = _png(tmp_path / "a.png")
    target = tmp_path / "salida" / "mi_recorte.png"
    args = {"action": "view", "path": src, "region": [0.1, 0.1, 0.6, 0.6], "save_to": str(target)}
    assert (await _run(args))["saved"][0]["path"] == str(target)
    assert target.is_file() and target.with_suffix(".json").is_file()
    again = await _run(args)  # identical bytes: not a conflict
    assert again["exit_code"] == 0


async def test_view_without_save_to_writes_nothing(tmp_path):
    src = _png(tmp_path / "a.png")
    result = await _run({"action": "view", "path": src})
    assert "saved" not in result
    assert [p.name for p in tmp_path.iterdir()] == ["a.png"]


async def test_a_different_file_is_not_replaced_unless_asked(tmp_path):
    src = _png(tmp_path / "a.png")
    target = tmp_path / "keep.png"
    Image.new("RGB", (5, 5), "red").save(target)
    before = target.read_bytes()
    refused = await _run({"action": "view", "path": src, "save_to": str(target)})
    assert refused["exit_code"] == 1 and "already exists" in refused["error"]
    assert target.read_bytes() == before
    replaced = await _run({"action": "view", "path": src, "save_to": str(target), "overwrite": True})
    assert replaced["exit_code"] == 0 and Image.open(target).size == (400, 300)


async def test_compare_saves_both_sides_and_zooms_b_like_a(tmp_path, monkeypatch):
    a = _png(tmp_path / "a.png", 400, 300, "white")
    b = _png(tmp_path / "b.png", 400, 300, "black")
    seen = {}

    def fake(images, prompt, owner=None, model_override=None):
        seen["n"] = len(images)
        return {"text": "different", "model": "vl"}

    monkeypatch.setattr(dp, "analyze_image_with_vl_prompt", fake)
    out = tmp_path / "cmp"
    result = await _run({"action": "compare", "path": a, "path_b": b, "region": [0, 0, 0.5, 0.5],
                         "region_b": [0.5, 0.5, 1, 1], "zoom": 2, "save_to": str(out)},
                        ctx={"turn_model": "text-only-model"})
    assert result["exit_code"] == 0 and seen["n"] == 2
    side_a, side_b = result["saved"]
    assert side_a["path"].endswith("_a.png") and side_b["path"].endswith("_b.png")
    assert "_box0000-0000-0500-0500_z2_a" in side_a["path"]
    assert "_box0500-0500-1000-1000_z2_b" in side_b["path"]
    assert Image.open(side_a["path"]).size == Image.open(side_b["path"]).size == (400, 300)
    assert result["measurements"]["a"]["zoom"] == result["measurements"]["b"]["zoom"] == 2.0
    assert json.loads(open(side_b["json"], encoding="utf-8").read())["side"] == "B"


async def test_compare_zoom_b_overrides_and_exact_png_adds_suffixes(tmp_path):
    a = _png(tmp_path / "a.png")
    b = _png(tmp_path / "b.png")
    # A main model that can see gets both images attached, no vision call.
    result = await _run({"action": "compare", "path": a, "path_b": b, "zoom": 2, "zoom_b": 1,
                         "region": [0, 0, 0.5, 0.5], "region_b": [0, 0, 0.5, 0.5],
                         "save_to": str(tmp_path / "par.png")}, ctx={})
    names = [s["path"] for s in result["saved"]]
    assert names == [str(tmp_path / "par_a.png"), str(tmp_path / "par_b.png")]
    assert Image.open(names[0]).size == (400, 300) and Image.open(names[1]).size == (200, 150)
    assert result["measurements"]["b"]["zoom"] == 1.0


async def test_view_answered_by_the_vision_model_still_saves_the_crop(tmp_path, monkeypatch):
    src = _png(tmp_path / "a.png")
    monkeypatch.setattr(dp, "analyze_image_with_vl_prompt",
                        lambda images, prompt, owner=None, model_override=None: {"text": "plain", "model": "vl"})
    result = await _run({"action": "view", "path": src, "region": [0, 0, 0.5, 1], "save_to": str(tmp_path / "o")},
                        ctx={"turn_model": "text-only-model"})
    assert "plain" in result["output"] and len(result["saved"]) == 1
    assert Image.open(result["saved"][0]["path"]).size == (200, 300)


async def test_unsave_removes_only_an_unchanged_crop_it_saved(tmp_path):
    src = _png(tmp_path / "a.png")
    saved = (await _run({"action": "view", "path": src, "save_to": str(tmp_path / "o")}))["saved"][0]
    undone = await _run({"action": "unsave", "path": saved["path"]})
    assert undone["exit_code"] == 0 and undone["removed"] == [saved["path"], saved["json"]]
    assert not Path(saved["path"]).exists() and not Path(saved["json"]).exists()
    assert (tmp_path / "a.png").is_file()


async def test_unsave_refuses_foreign_or_edited_files(tmp_path):
    src = _png(tmp_path / "a.png")
    refused = await _run({"action": "unsave", "path": src})  # no sidecar: not ours
    assert refused["exit_code"] == 1 and "nothing deleted" in refused["error"]
    saved = (await _run({"action": "view", "path": src, "save_to": str(tmp_path / "o")}))["saved"][0]
    Image.new("RGB", (3, 3), "red").save(saved["path"])  # edited since
    again = await _run({"action": "unsave", "path": saved["path"]})
    assert again["exit_code"] == 1
    assert (tmp_path / "o").is_dir() and any((tmp_path / "o").iterdir())
