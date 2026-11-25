import json

import pytest
from PIL import Image

from src import worker_file_scope
from src.agent_tools import ToolBlock
from src.tool_execution import NO_TOOL_SECURITY_CONTEXT, execute_tool_block


@pytest.fixture
def scoped_image(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    workspace.mkdir()
    allowed = tmp_path / "declared.png"
    image = Image.new("RGB", (4, 3), (89, 103, 113))
    image.putpixel((1, 1), (83, 109, 119))
    image.putpixel((2, 1), (89, 103, 120))
    image.putpixel((1, 2), (95, 97, 107))
    image.save(allowed)
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    monkeypatch.setattr("src.tool_execution.owner_is_admin_or_single_user", lambda owner: True)
    worker_file_scope.configure({
        "workspace": str(workspace), "read_paths": [], "write_paths": [], "read_files": [str(allowed)],
    })
    return workspace, allowed


async def call(scoped_image, **overrides):
    workspace, path = scoped_image
    fields = {"action": "measure", "measure": "color_count", "path": str(path),
              "region": [1, 1, 3, 3], "units": "px", "color": [89, 103, 113], **overrides}
    _, result = await execute_tool_block(
        ToolBlock("inspect_image", json.dumps(fields)), workspace=str(workspace),
        security_context=NO_TOOL_SECURITY_CONTEXT,
    )
    return result


async def test_rgb_count_includes_tolerance_and_uses_original_pixels(scoped_image):
    source = scoped_image[1].read_bytes()
    result = await call(scoped_image, tolerance=6, zoom=5, rotate=90)
    assert result["exit_code"] == 0, result
    assert result["answered_by"] == "local_measurement"
    assert not result.get("images")
    assert result["measurements"] == [
        {"box_px": [1, 1, 3, 3], "color": [89, 103, 113], "tolerance": 6,
         "count": 3, "total": 4, "fraction": 0.75},
    ]
    result = await call(scoped_image, region=[0.25, 1/3, 0.75, 1], units="fraction")
    assert result["measurements"][0]["count"] == 1
    assert result["measurements"][0]["total"] == 4
    assert scoped_image[1].read_bytes() == source


async def test_rgb_count_handles_channel_endpoints(scoped_image):
    _, allowed = scoped_image
    image = Image.new("RGB", (2, 1))
    image.putdata([(3, 252, 0), (255, 0, 0)])
    image.save(allowed)
    result = await call(scoped_image, region=[0, 0, 2, 1], color=[0, 255, 0], tolerance=3)
    assert result["measurements"][0]["count"] == 1
    assert result["measurements"][0]["total"] == 2


@pytest.mark.parametrize("fields", [
    {"color": [True, 0, 255]},
    {"color": [0, 256, 255]},
    {"tolerance": -1},
    {"region": [1, 1, 1, 3]},
    {"region": [0, 0, float("nan"), 1]},
    {"units": "percent"},
])
async def test_rgb_count_rejects_invalid_arguments(scoped_image, fields):
    result = await call(scoped_image, **fields)
    assert result["exit_code"] == 1
    assert result["error_class"] == "inspect_image.invalid"


async def test_rgb_count_cannot_read_undeclared_file(scoped_image):
    workspace, _ = scoped_image
    other = workspace.parent / "other.png"
    Image.new("RGB", (3, 3)).save(other)
    result = await call(scoped_image, path=str(other))
    assert result["policy"] == "worker_file_scope"
