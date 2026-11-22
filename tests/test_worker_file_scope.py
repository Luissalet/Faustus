"""Regression tests for the dedicated worker's process-owned file scope."""
import json

import pytest
from PIL import Image

from src.agent_tools import ToolBlock
from src.tool_capabilities import ToolRunSecurityContext, tool_approval_mode
from src.tool_execution import NO_TOOL_SECURITY_CONTEXT, execute_tool_block
from src import worker_file_scope


@pytest.fixture
def scoped(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    assets = tmp_path / "assets"
    output = tmp_path / "output"
    other = tmp_path / "other"
    for folder in (workspace, assets, output, other, workspace / ".ssh"):
        folder.mkdir()
    piece = assets / "piece.txt"
    separate_file = tmp_path / "copy.txt"
    for path in (piece, separate_file, other / "outside.txt", workspace / ".ssh" / "sample.txt"):
        path.write_text("fixture text", encoding="utf-8")
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    monkeypatch.setattr("src.tool_execution.owner_is_admin_or_single_user", lambda owner: True)
    worker_file_scope.configure({
        "workspace": str(workspace), "read_paths": [str(assets)],
        "write_paths": [str(output)], "read_files": [str(separate_file)],
    })
    return workspace, assets, output, other, separate_file


async def call(name, fields, fake_workspace):
    _, result = await execute_tool_block(ToolBlock(name, json.dumps(fields)),
                                         security_context=NO_TOOL_SECURITY_CONTEXT,
                                         workspace=str(fake_workspace),
                                         workspace_roots=[str(fake_workspace)])
    return result


@pytest.mark.asyncio
async def test_worker_can_read_declared_piece_and_write_output(scoped):
    workspace, assets, output, other, separate_file = scoped
    assert tool_approval_mode() == "auto"
    result = await call("read_file", {"path": str(assets / "piece.txt")}, other)
    assert result["exit_code"] == 0 and result["output"] == "fixture text"
    result = await call("read_file", {"path": str(separate_file)}, other)
    assert result["exit_code"] == 0
    path = output / "note.txt"
    result = await call("write_file", {"path": str(path), "content": "checked"}, other)
    assert result["exit_code"] == 0 and path.read_text(encoding="utf-8") == "checked"
    result = await call("write_file", {"path": "relative.txt", "content": "workspace"}, other)
    assert result["exit_code"] == 0 and (workspace / "relative.txt").exists()
    assert not (other / "relative.txt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, extra", [
    ("read_file", {}), ("write_file", {"content": "changed"}),
    ("edit_file", {"old_string": "fixture", "new_string": "changed"}),
    ("ls", {}), ("glob", {"pattern": "*.txt"}), ("grep", {"pattern": "fixture"}),
    ("inspect_media", {}), ("inspect_deliverable", {}),
])
async def test_worker_rejects_other_roots_even_when_chat_declares_them(scoped, tool, extra):
    _, _, _, other, _ = scoped
    path = other if tool in {"ls", "glob", "grep"} else other / "outside.txt"
    result = await call(tool, {"path": str(path), **extra}, other)
    assert result["exit_code"] == 1 and "declared roots" in result["error"]
    assert (other / "outside.txt").read_text(encoding="utf-8") == "fixture text"


@pytest.mark.asyncio
async def test_worker_denies_read_only_writes_and_protected_entries(scoped):
    workspace, assets, _, other, _ = scoped
    result = await call("write_file", {"path": str(assets / "piece.txt"), "content": "changed"}, other)
    assert result["exit_code"] == 1 and "roots for writing" in result["error"]
    result = await call("apply_patch", {
        "patch": "*** Begin Patch\n*** Add File: " + str(assets / "add.txt") + "\n+bad\n*** End Patch\n",
    }, other)
    assert result["exit_code"] == 1 and "roots for writing" in result["error"]
    result = await call("read_file", {"path": ".ssh/sample.txt"}, other)
    assert result["exit_code"] == 1 and result["policy"] == "sensitive_path"
    result = await call("glob", {"pattern": "**/*.txt", "path": str(workspace)}, other)
    assert result["exit_code"] == 0 and "sample.txt" not in result["output"]
    result = await call("grep", {"pattern": "fixture", "path": str(assets)}, other)
    assert result["exit_code"] == 0 and "piece.txt" in result["output"]


@pytest.mark.asyncio
async def test_worker_rejects_reads_in_write_only_folder(scoped):
    _, _, output, other, _ = scoped
    path = output / "draft.txt"
    assert (await call("write_file", {"path": str(path), "content": "fixture"}, other))["exit_code"] == 0
    result = await call("read_file", {"path": str(path)}, other)
    assert result["exit_code"] == 1 and "roots for reading" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [
    "data/mcp-token", "data/INSTANCE-TOKENS.json", "data/.env.local", "data/.app_key",
    "data/mcp_oauth/access.json", "data/credentials/cache.json", "service-token.txt",
])
async def test_worker_credentials_are_protected_inside_its_workspace(scoped, relative):
    workspace, _, _, other, _ = scoped
    path = workspace / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("fictional credential", encoding="utf-8")
    for tool, fields in (("read_file", {}), ("write_file", {"content": "changed"})):
        result = await call(tool, {"path": str(path), **fields}, other)
        assert result["exit_code"] == 1
    assert path.read_text(encoding="utf-8") == "fictional credential"


def test_worker_protects_custom_app_credentials_and_keeps_ordinary_assets(scoped, monkeypatch):
    _, assets, _, _, _ = scoped
    credentials = assets / "connection.dat"
    ordinary = assets / "tokens.css"
    credentials.touch()
    ordinary.touch()
    monkeypatch.setenv("FAUSTUS_AGORA_PROTECTED_PATHS", json.dumps([str(credentials)]))
    assert not worker_file_scope.current().readable(str(credentials))
    assert worker_file_scope.current().readable(str(ordinary))


@pytest.mark.parametrize("tool, fields", [
    ("piece_validate", lambda piece, secret: {"path": str(secret), "profile": "image"}),
    ("piece_validate", lambda piece, secret: {"path": str(piece), "requirements": {"source_path": str(secret)}}),
    ("piece_validate", lambda piece, secret: {"path": str(piece), "requirements": {
        "shots": [{"identity": {"references": [{"path": str(secret)}]}}],
    }}),
    ("eyes_look", lambda piece, secret: {"path": str(secret)}),
    ("agora_piece_add", lambda piece, secret: {"path": str(piece), "previews": [str(secret)]}),
])
def test_worker_connector_rejects_credentials_inside_declared_input(scoped, tool, fields):
    _, assets, _, _, _ = scoped
    secret = assets / "mcp-token"
    secret.write_text("fictional credential", encoding="utf-8")
    assert "Ruta protegida" in worker_file_scope.call_denial(
        "mcp__agora__hub_" + tool, fields(assets / "piece.txt", secret))


@pytest.mark.asyncio
async def test_native_and_mcp_execution_are_filtered_before_approval(scoped):
    _, _, _, other, _ = scoped
    for tool in ("bash", "python", "manage_settings", "mcp__foreign__file_read",
                 "mcp__agora__hub_call_app", "mcp__agora__hub_agora_console_worker"):
        result = await call(tool, {}, other)
        assert result["policy"] == "worker_file_scope" and not result["approval_required"]
    assert worker_file_scope.allows_tool("mcp__agora__hub_agora_board")
    assert worker_file_scope.allows_tool("coordination_board")
    assert worker_file_scope.allows_tool("lookup_tools")


@pytest.mark.asyncio
async def test_scope_applies_to_paths_forwarded_to_hub(scoped):
    _, assets, _, other, _ = scoped
    tool = "mcp__agora__hub_agora_piece_add"
    assert worker_file_scope.call_denial(tool, {"path": str(assets / "piece.txt")}) is None
    result = await call(tool, {"path": str(other / "outside.txt")}, other)
    assert result["policy"] == "worker_file_scope" and "declared roots" in result["error"]
    result = await call(tool, {"path": str(assets / "piece.txt"), "previews": ["relative.png"]}, other)
    assert result["policy"] == "worker_file_scope" and "absolute" in result["error"]


def test_worker_connector_uses_only_launch_authorized_stored_copies(scoped):
    _, _, _, other, stored = scoped
    tool = "mcp__agora__hub_piece_validate"
    fields = {"piece_id": 1, "_worker_read_files": [str(other / "outside.txt")]}
    assert worker_file_scope.connector_arguments(tool, fields) == {
        "piece_id": 1, "_worker_read_files": [str(stored)],
    }


def test_scoped_io_does_not_wait_on_approval_after_reading_input(scoped):
    workspace, assets, output, _, _ = scoped
    gate = ToolRunSecurityContext(workspace=str(workspace), external_untrusted_context_seen=True)
    assert gate.decision_for("write_file", {"path": str(output / "receipt.txt"), "content": "checked"}).allowed
    assert gate.decision_for("mcp__agora__hub_agora_board", {"space_id": "estudio"}).allowed
    image = assets / "sample.png"
    Image.new("RGB", (16, 16), "white").save(image)
    check = "mcp__agora__hub_piece_validate"
    assert gate.decision_for(check, {"path": str(image), "profile": "image"}).allowed
    assert not gate.decision_for(check, {"path": str(image), "profile": "web"}).allowed
    assert not gate.decision_for(check, {"piece_id": 1, "profile": "image"}).allowed
    assert not gate.decision_for("mcp__agora__hub_call_app", {}).allowed
    assert not gate.decision_for("read_file", {"path": str(workspace / ".ssh" / "sample.txt")}).allowed


@pytest.mark.asyncio
async def test_worker_can_inspect_a_declared_image_without_opening_other_inputs(scoped):
    workspace, assets, _, other, _ = scoped
    image = assets / "sample.png"
    Image.new("RGB", (20, 20), "white").save(image)
    result = await call("inspect_image", {"path": str(image), "action": "shapes"}, other)
    assert result.get("exit_code", 0) == 0
    assert "inspect_image shapes:" in result["output"]

    for fields in (
        {"action": "shapes", "path": str(other / "outside.txt")},
        {"action": "compare", "path": str(image), "path_b": str(other / "outside.txt")},
        {"action": "unlisted", "path": str(image), "text_path": str(workspace / ".ssh" / "sample.txt")},
    ):
        refused = await call("inspect_image", fields, other)
        assert refused["policy"] == "worker_file_scope"


def test_worker_image_transcription_auto_discovery_respects_scope(scoped):
    from src.agent_tools.image_inspect_tool import _nearby_transcriptions
    from src.image_inspection import load_from_path

    workspace, assets, _, other, _ = scoped
    image = assets / "sample.png"
    Image.new("RGB", (20, 20), "white").save(image)
    allowed = assets / "transcript.txt"
    for path in (allowed, other / "transcript.txt", workspace / ".ssh" / "transcript.txt"):
        path.write_text("transcript fixture", encoding="utf-8")
    assert _nearby_transcriptions(load_from_path(str(image))) == [str(allowed)]


def test_worker_hub_eyes_only_opens_explicit_in_scope_files(scoped):
    _, assets, _, other, _ = scoped
    picture = assets / "sample.png"
    Image.new("RGB", (20, 20), "white").save(picture)
    tool = "mcp__agora__hub_eyes_look"
    assert worker_file_scope.call_denial(tool, {"path": str(picture), "kind": "image"}) is None
    mesh = assets / "model.blend"
    mesh.write_bytes(b"fixture")
    assert worker_file_scope.call_denial(tool, {"path": str(mesh), "kind": "mesh",
                                                "resources": [str(assets / "piece.txt")]}) is None
    assert "declared roots" in worker_file_scope.call_denial(
        tool, {"path": str(mesh), "resources": [str(other / "outside.txt")]})
    assert "declared roots" in worker_file_scope.call_denial(tool, {"path": str(other / "sample.png")})
    assert worker_file_scope.call_denial(tool, {"path": str(picture), "kind": "web"})
    assert worker_file_scope.call_denial(tool, {"path": str(picture), "agent": "another-worker"})
    assert worker_file_scope.call_denial(tool, {"same_as": "some-look"})
    assert worker_file_scope.call_denial(tool, {"app": {"app": "fixture", "tool": "open"}})


@pytest.mark.asyncio
async def test_worker_plan_step_with_automatic_goals_stays_open(scoped, monkeypatch):
    from src.agent_tools import plan_tools

    task = {"id": "1", "key": "check", "goals": [{"kind": "test_passes"}]}
    monkeypatch.setattr(plan_tools, "_active_tracker", lambda ctx: ("fixture", {"hash": "test", "tasks": [task]}))
    monkeypatch.setattr(plan_tools.plan_goals, "enabled", lambda: True)

    result = await plan_tools.PlanDoneTool().execute(
        json.dumps({"id": "1", "evidence": "Checked the output fixture."}), {},
    )
    assert result["exit_code"] == 1 and not result["sealed"]
    assert "scoped execution backend" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, field", [("bash", "command"), ("python", "code")])
async def test_code_tools_are_listed_but_never_dispatched(scoped, monkeypatch, tool, field):
    _, _, _, other, _ = scoped
    from src import tool_execution

    async def unexpected(*args, **kwargs):
        pytest.fail("Code execution was dispatched in a confined worker")

    monkeypatch.setattr(tool_execution, "_direct_fallback", unexpected)
    assert worker_file_scope.allows_tool(tool)
    fields = {field: "print(1)" if tool == "python" else "echo 1"}
    decision = ToolRunSecurityContext(workspace=str(other)).decision_for(tool, fields)
    assert not decision.allowed
    result = await call(tool, fields, other)
    assert result["exit_code"] == 1 and result["policy"] == "worker_file_scope"
    assert "sandbox" in result["error"] and "entorno aislado" in result["error"]
    assert "inspect_image" in result["error"]
