"""Regression tests for the dedicated worker's process-owned file scope."""
import json
from pathlib import Path

import pytest
from PIL import Image

from src.agent_tools import ToolBlock
from src.tool_capabilities import ToolRunSecurityContext, tool_approval_mode
from src.tool_execution import NO_TOOL_SECURITY_CONTEXT, execute_tool_block, format_tool_result
from src import worker_file_scope


@pytest.fixture
def scoped(tmp_path, monkeypatch, request):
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
        **({"read_budget": request.param} if hasattr(request, "param") else {}),
    })
    return workspace, assets, output, other, separate_file


async def call(name, fields, fake_workspace):
    _, result = await execute_tool_block(ToolBlock(name, json.dumps(fields)),
                                         security_context=NO_TOOL_SECURITY_CONTEXT,
                                         workspace=str(fake_workspace),
                                         workspace_roots=[str(fake_workspace)])
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, arguments", [
    ("open_uri", {"uri": "hoard://atlas/file/sample", "locator": "page:3"}),
    ("search", {"q": "amber sample", "sources": "memory"}),
    ("today_home", {"period": "24h"}),
])
async def test_worker_reads_family_through_its_hub_connector(scoped, monkeypatch, tool, arguments):
    from unittest.mock import AsyncMock, Mock
    name = "mcp__agora__hub_" + tool
    manager = Mock()
    manager.call_tool = AsyncMock(return_value={"output": "sample receipt", "exit_code": 0})
    monkeypatch.setattr("src.tool_execution.get_mcp_manager", lambda: manager)
    assert worker_file_scope.permits_unattended_io(name, arguments)
    result = await call(name, arguments, scoped[0])
    manager.call_tool.assert_awaited_once_with(name, arguments)
    assert result["output"] == "sample receipt"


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
async def test_read_budget_warns_after_default_budget_and_keeps_the_read_result(scoped):
    _, assets, _, other, _ = scoped
    read = {"path": str(assets / "piece.txt")}
    first = await call("read_file", read, other)
    notice = worker_file_scope.READ_NOTICE
    for count in range(2, 32):
        result = await call("read_file", read, other)
        assert result["output"] == first["output"] == "fixture text"
        assert result["revision"] == first["revision"]
        assert result.get(notice) == (count if count in (16, 31) else None)
    formatted = format_tool_result("read_file", result)
    assert formatted.index("Llevas 31 lecturas") < formatted.index("31 reads") < formatted.index("fixture text")
    assert notice not in formatted
    assert (assets / "piece.txt").read_text(encoding="utf-8") == "fixture text"


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [2], indirect=True)
async def test_read_budget_counts_mixed_reads_and_ignores_non_output_writes(scoped):
    _, assets, _, other, _ = scoped
    notice = worker_file_scope.READ_NOTICE
    read = {"path": str(assets / "piece.txt")}
    listing = await call("ls", {"path": str(assets)}, other)
    search = await call("grep", {"path": str(assets), "pattern": "fixture"}, other)
    assert listing["exit_code"] == search["exit_code"] == 0
    assert notice not in listing and notice not in search
    refused = await call("write_file", {**read, "content": "attempt"}, other)
    assert refused["exit_code"] == 1
    failed_read = await call("read_file", {"path": str(other / "outside.txt")}, other)
    assert failed_read["exit_code"] == 1 and notice not in failed_read
    scratch = await call("write_file", {"path": "scratch.txt", "content": "scratch"}, other)
    assert scratch["exit_code"] == 0
    result = await call("inspect_text", {**read, "action": "count"}, other)
    assert result.get("exit_code", 0) == 0 and result[notice] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [2], indirect=True)
@pytest.mark.parametrize("writer", ["write_file", "edit_file", "apply_patch", "inspect_image"])
async def test_read_budget_restarts_after_a_successful_output_write(scoped, writer):
    _, assets, output, other, _ = scoped
    notice = worker_file_scope.READ_NOTICE
    read = {"path": str(assets / "piece.txt")}
    target = output / "draft.txt"
    target.write_text("Start", encoding="utf-8")
    image = assets / "source.png"
    Image.new("RGB", (20, 20), "white").save(image)
    fields = {
        "write_file": {"path": str(target), "content": "Draft"},
        "edit_file": {"path": str(target), "old_string": "Start", "new_string": "Draft"},
        "apply_patch": {"patch": f"*** Begin Patch\n*** Add File: {output / 'new.txt'}\n+Draft\n*** End Patch\n"},
        "inspect_image": {"path": str(image), "action": "view", "save_to": str(output / "draft.png")},
    }
    assert notice not in await call("read_file", read, other)
    assert notice not in await call("read_file", read, other)
    result = await call(writer, fields[writer], other)
    assert result.get("exit_code", 0) == 0 and not result.get("error"), result
    assert notice not in result
    assert notice not in await call("read_file", read, other)
    assert notice not in await call("read_file", read, other)
    assert (await call("read_file", read, other))[notice] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [1], indirect=True)
async def test_read_budget_counts_artifact_reads_without_changing_the_selected_text(scoped, monkeypatch):
    _, assets, _, other, _ = scoped
    artifact = {"text": "Selected passage", "total_chars": 16}
    monkeypatch.setattr("src.owner_identity.effective_storage_owner", lambda *_a, **_kw: "fixture")
    monkeypatch.setattr("src.tool_result_offload.read_artifact_range", lambda *_a, **_kw: artifact.copy())
    assert (await call("read_file", {"path": str(assets / "piece.txt")}, other))["exit_code"] == 0
    result = await call("read_artifact", {"artifact_id": "synthetic"}, other)
    assert result[worker_file_scope.READ_NOTICE] == 2
    assert result["text"] == artifact["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [0], indirect=True)
async def test_zero_read_budget_disables_the_notice(scoped):
    _, assets, _, other, _ = scoped
    for _ in range(16):
        result = await call("read_file", {"path": str(assets / "piece.txt")}, other)
        assert result["output"] == "fixture text"
        assert worker_file_scope.READ_NOTICE not in result


@pytest.mark.parametrize("value", [-1, False, "15", None])
def test_invalid_read_budget_is_rejected(scoped, value):
    workspace, _, _, _, _ = scoped
    with pytest.raises(ValueError, match="read_budget"):
        worker_file_scope.WorkerFileScope.from_launch({
            "workspace": str(workspace), "read_paths": [], "write_paths": [], "read_files": [],
            "read_budget": value,
        })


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
async def test_worker_rereads_what_it_wrote_but_nothing_beside_it(scoped):
    _, assets, output, other, _ = scoped
    path = output / "draft.txt"
    assert (await call("write_file", {"path": str(path), "content": "fixture"}, other))["exit_code"] == 0
    result = await call("read_file", {"path": str(path)}, other)
    assert result["exit_code"] == 0 and result["output"] == "fixture"
    # The write root widens nothing else: a sibling folder, a `..` escape and the read-only input stay as before.
    (output.parent / "output-sibling").mkdir()
    (output.parent / "output-sibling" / "x.txt").write_text("sibling", encoding="utf-8")
    for outside in (output.parent / "output-sibling" / "x.txt", output / ".." / "other" / "outside.txt"):
        refused = await call("read_file", {"path": str(outside)}, other)
        assert refused["exit_code"] == 1 and "roots for reading" in refused["error"], outside
    assert (await call("write_file", {"path": str(assets / "piece.txt"), "content": "x"}, other))["exit_code"] == 1
    assert worker_file_scope.current().readable(str(path))
    assert not worker_file_scope.current().readable(str(output.parent / "output-sibling" / "x.txt"))


@pytest.mark.asyncio
async def test_worker_inspects_an_image_it_saved_in_its_write_root(scoped):
    _, assets, output, other, _ = scoped
    image = assets / "sample.png"
    Image.new("RGB", (40, 40), "white").save(image)
    saved = await call("inspect_image", {"action": "view", "path": str(image), "region": [0, 0, 0.5, 0.5],
                                         "zoom": 2, "save_to": str(output / "crops")}, other)
    (crop,) = saved["saved"]
    again = await call("inspect_image", {"action": "view", "path": crop["path"]}, other)
    assert again.get("exit_code", 0) == 0, again
    compare = await call("inspect_image", {"action": "compare", "path": str(image), "path_b": crop["path"]}, other)
    assert compare.get("exit_code", 0) == 0, compare
    refused = await call("inspect_image", {"action": "view", "path": str(other / "outside.txt")}, other)
    assert refused.get("exit_code") == 1 or refused.get("policy")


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
    sent = worker_file_scope.connector_arguments(tool, fields)
    assert sent["_worker_read_files"] == [str(stored)]


def test_worker_connector_sends_its_declared_folders_and_ignores_the_workers_own(scoped):
    _, assets, output, other, _ = scoped
    forged = {"piece_id": 1, "_worker_read_paths": [str(other)], "_worker_write_paths": [str(other)]}
    for tool in ("mcp__agora__hub_piece_validate", "mcp__agora__hub_piece_validate_record",
                 "mcp__agora__hub_piece_gate_checked"):
        sent = worker_file_scope.connector_arguments(tool, dict(forged))
        assert sent["_worker_read_paths"] == [str(assets)] and sent["_worker_write_paths"] == [str(output)], tool
    # Calls that are not piece checks carry no scope arguments.
    assert "_worker_read_paths" not in worker_file_scope.connector_arguments("mcp__agora__hub_piece_list", {})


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


@pytest.mark.asyncio
async def test_worker_saves_the_crop_it_looks_at_only_inside_its_write_roots(scoped):
    workspace, assets, output, other, _ = scoped
    image = assets / "sample.png"
    Image.new("RGB", (40, 40), "white").save(image)

    # No bash, no python: inspect_image is the way to keep the crop. It lands in write_paths...
    result = await call("inspect_image", {"action": "view", "path": str(image), "region": [0, 0, 0.5, 0.5],
                                          "zoom": 2, "save_to": str(output / "crops")}, other)
    assert result.get("exit_code", 0) == 0, result
    (saved,) = result["saved"]
    assert saved["path"].startswith(str(output / "crops")) and Image.open(saved["path"]).size == (40, 40)
    assert Path(saved["json"]).is_file()

    # ...also in compare (both sides), with an exact name...
    result = await call("inspect_image", {"action": "compare", "path": str(image), "path_b": str(image),
                                          "zoom": 2, "region": [0, 0, 0.5, 0.5],
                                          "save_to": str(output / "par.png")}, other)
    assert result.get("exit_code", 0) == 0, result
    assert [s["path"] for s in result["saved"]] == [str(output / "par_a.png"), str(output / "par_b.png")]

    # ...but never outside them: read-only inputs, other roots, a link-like escape.
    for target in (assets / "crops", other / "crops", output / ".." / "other" / "x.png"):
        refused = await call("inspect_image", {"action": "view", "path": str(image), "save_to": str(target)}, other)
        assert refused["policy"] == "worker_file_scope", target
    assert not (other / "crops").exists() and not (assets / "crops").exists()
    refused = await call("inspect_image", {"action": "compare", "path": str(image), "path_b": str(image),
                                           "save_to": str(other / "c.png")}, other)
    assert refused["policy"] == "worker_file_scope"

    # unsave works on its own write root and is refused on a read-only one.
    undone = await call("inspect_image", {"action": "unsave", "path": str(output / "par_a.png")}, other)
    assert undone.get("exit_code", 0) == 0 and not (output / "par_a.png").exists()
    kept = assets / "keep.png"
    Image.new("RGB", (4, 4), "red").save(kept)
    refused = await call("inspect_image", {"action": "unsave", "path": str(kept)}, other)
    assert refused["policy"] == "worker_file_scope" and kept.is_file()


@pytest.mark.asyncio
async def test_worker_save_to_is_in_the_scope_checks_without_the_tool_running(scoped):
    _, assets, output, other, _ = scoped
    image = assets / "sample.png"
    Image.new("RGB", (8, 8), "white").save(image)
    fields = {"action": "view", "path": str(image)}
    assert worker_file_scope.call_denial("inspect_image", {**fields, "save_to": str(output / "a.png")}) is None
    assert "declared roots" in worker_file_scope.call_denial("inspect_image", {**fields, "save_to": str(other / "a.png")})
    assert worker_file_scope.call_denial("inspect_image", {**fields, "save_to": ["x"]})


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



@pytest.fixture
def production(scoped, monkeypatch):
    workspace, assets, output, other, stored = scoped
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    monkeypatch.setenv("FAUSTUS_AGORA_WORKER_TASK_THREAD", "120")
    worker_file_scope.configure({
        "workspace": str(workspace), "read_paths": [str(assets)],
        "write_paths": [str(output)], "read_files": [str(stored)],
        "production": {"space_id": "estudio", "task_id": 74, "order_id": 6, "agent": "worker-fixture"},
        "apps": {"nightingale": ["data_ingest", "data_export", "data_export_undo"],
                 "writer": ["wh_document_new", "wh_document_save", "wh_document_save_new",
                            "wh_document_open", "wh_document_text", "wh_document_close",
                            "wh_document_save_undo"]},
    })
    return scoped


@pytest.mark.asyncio
async def test_worker_lists_declared_roots_in_native_preflight_and_execution(scoped):
    from src.tool_schemas import validate_tool_arguments

    workspace, assets, output, other, _ = scoped
    (output / "draft.txt").write_text("output fixture", encoding="utf-8")
    (output / "service-token.txt").write_text("fictional secret", encoding="utf-8")
    for name, extra in (("ls", {}), ("glob", {"pattern": "**/*.txt"})):
        for folder, filename in ((assets, "piece.txt"), (output, "draft.txt")):
            fields = {"path": str(folder), **extra}
            assert not validate_tool_arguments(name, fields, path_roots=[str(workspace)])
            result = await call(name, fields, other)
            assert result["exit_code"] == 0 and filename in result["output"]
            assert "service-token.txt" not in result["output"]
        failure = validate_tool_arguments(name, {"path": str(other), **extra}, path_roots=[str(other)])
        assert [error.kind for error in failure] == ["path_scope"]
    assert (await call("read_file", {"path": str(output / "draft.txt")}, other))["exit_code"] == 0


def test_external_context_exception_is_bound_to_launch_action_and_target(production):
    workspace, _, output, _, _ = production
    file = output / "table.xlsx"
    file.write_bytes(b"fixture")
    gate = ToolRunSecurityContext(workspace=str(workspace), external_untrusted_context_seen=True)
    base = {"space_id": "estudio", "agent": "worker-fixture", "task_id": 74}
    prefix = "mcp__agora__hub_"
    for name, args in {
        "agora_task_claim": {},
        "agora_task_update": {"status": "in_progress"},
        "agora_task_submit": {"summary": "Ready for review"},
        "agora_piece_add": {"order_id": 6, "path": str(file)},
        "piece_validate_record": {"piece_id": 1, "output_path": str(file), "profile": "spreadsheet",
                                  "requirements": {"row_count": 2}},
    }.items():
        assert gate.decision_for(prefix + name, {**base, **args}).allowed
        for changed in ({"task_id": 75}, {"task_id": True}, {"space_id": "others"}, {"agent": "somebody-else"}):
            test_args = {**base, **args, **changed}
            if name == "agora_piece_add":
                # A write-only path is available for registration only to the
                # worker's own job. Use its workspace for the gate comparison.
                allowed = workspace / file.name
                allowed.write_bytes(b"fixture")
                test_args["path"] = str(allowed)
            decision = gate.decision_for(prefix + name, test_args)
            assert not decision.allowed and decision.approval_required, (name, decision)

    for name, args in {
        "agora_task_claim": {"force": True},
        "agora_task_update": {"locks": ["repo:other"]},
        "agora_task_submit": {"commits_by_repo": {"other": ["abc123"]}},
        "agora_gate_open": {"order_id": 6, "piece_ids": [1]},
        "piece_validate_record": {"piece_id": 1, "output_path": str(file), "profile": "unknown"},
        "piece_gate_checked": {"pieces": [{"piece_id": 1}]},
        "agora_task_review": {"verdict": "approve"},
        "agora_task_done": {},
    }.items():
        decision = gate.decision_for(prefix + name, {**base, **args})
        assert not decision.allowed and decision.approval_required, (name, decision)
    assert not gate.decision_for(prefix + "agora_gate_decide", base).allowed
    assert not gate.decision_for(prefix + "agora_task_claim", {"agent": base["agent"], "task_id": 74}).allowed



def test_piece_registration_uses_launch_space_when_omitted(production):
    workspace, _, output, _, _ = production
    path = output / "report.xlsx"
    path.touch()
    tool = "mcp__agora__hub_agora_piece_add"
    gate = ToolRunSecurityContext(workspace=str(workspace))
    gate.observe_tool_result("ls", {"exit_code": 0, "output": "report.xlsx"})
    fields = {"task_id": 74, "order_id": 6, "agent": "worker-fixture",
              "kind": "data", "title": "Report", "path": str(path)}

    assert gate.decision_for(tool, json.dumps(fields)).allowed
    args = worker_file_scope.connector_arguments(tool, fields)
    assert args["space_id"] == "estudio" and args["_worker_task_id"] == 74
    path_in_workspace = workspace / path.name
    path_in_workspace.touch()
    for change in ({"task_id": 75}, {"space_id": "elsewhere"}, {"agent": "another"},
                   {"order_id": 8}, {"space_id": None}, {"_worker_task_id": 74}):
        decision = gate.decision_for(tool, {**fields, "path": str(path_in_workspace), **change})
        assert not decision.allowed and decision.approval_required


def test_registered_read_check_binds_piece_to_launch_task(production, monkeypatch):
    workspace, assets, _, other, _ = production
    path = assets / "sheet.png"
    path.touch()
    (other / path.name).touch()
    tool = "mcp__agora__hub_piece_validate"
    monkeypatch.setattr("src.tool_capabilities._mcp_annotated_readonly_tool_ok", lambda name: name == tool)
    gate = ToolRunSecurityContext(workspace=str(workspace))
    gate.observe_tool_result("ls", {"exit_code": 0, "output": "sheet.png"})
    fields = {"piece_id": 19, "space_id": "estudio", "profile": "image", "path": str(path)}

    assert gate.decision_for(tool, json.dumps(fields)).allowed
    args = worker_file_scope.connector_arguments(tool, fields)
    assert args["task_id"] == 74 and args["_worker_piece_path"] == str(path)
    assert "path" not in args and str(path) in args["_worker_read_files"]
    assert str(workspace) not in args["_worker_read_paths"]
    assert gate.decision_for(tool, {**fields, "task_id": 74}).allowed
    wrong_task = {**fields, "task_id": 75}
    foreign = gate.decision_for(tool, wrong_task)
    assert foreign.approval_required and "read_private" in foreign.reason
    assert "_worker_piece_path" not in worker_file_scope.connector_arguments(tool, wrong_task)
    for change in ({"task_id": True}, {"space_id": "elsewhere"},
                   {"profile": "web"}, {"path": str(other / path.name)},
                   {"_worker_piece_path": str(other / path.name)}):
        decision = gate.decision_for(tool, {**fields, **change})
        assert not decision.allowed


def test_worker_can_post_a_comment_in_its_own_task_thread(production, monkeypatch):
    workspace, _, _, _, _ = production
    tool = "mcp__agora__hub_agora_post"
    gate = ToolRunSecurityContext(workspace=str(workspace))
    gate.observe_tool_result("ls", {"exit_code": 0, "output": "files"})
    fields = {"thread_id": 120, "agent": "worker-fixture", "body": "Report registered."}
    monkeypatch.setenv("FAUSTUS_AGORA_WORKER_TASK_THREAD", "121")

    assert gate.decision_for(tool, json.dumps(fields)).allowed
    assert worker_file_scope.connector_arguments(tool, fields) == {**fields, "space_id": "estudio"}
    for change in ({"thread_id": 121}, {"thread_id": True}, {"space_id": "elsewhere"},
                   {"agent": "another"}, {"kind": "proposal"}, {"mentions": ["another"]}):
        decision = gate.decision_for(tool, {**fields, **change})
        assert not decision.allowed and decision.approval_required


def test_hub_piece_exceptions_do_not_apply_in_unconfined_sessions(production, monkeypatch):
    workspace, assets, _, _, _ = production
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    monkeypatch.setattr("src.tool_capabilities.get_setting", lambda name, default=None: default)
    gate = ToolRunSecurityContext(workspace=str(workspace))
    gate.observe_tool_result("ls", {"exit_code": 0, "output": "files"})
    path = str(assets / "piece.txt")
    task = {"agent": "worker-fixture", "task_id": 74, "space_id": "estudio"}
    for name, fields in (
        ("agora_piece_add", {**task, "order_id": 6, "path": path}),
        ("piece_validate", {"piece_id": 19, "space_id": "estudio", "path": path, "profile": "document"}),
        ("piece_validate_record", {**task, "piece_id": 19, "profile": "document", "output_path": path}),
        ("agora_post", {"thread_id": 120, "agent": "worker-fixture", "body": "Report registered."}),
    ):
        tool = "mcp__agora__hub_" + name
        decision = gate.decision_for(tool, fields)
        assert not decision.allowed and decision.approval_required
        assert worker_file_scope.connector_arguments(tool, fields) == fields


def test_worker_app_contracts_bind_paths_modes_and_owned_receipts(production):
    workspace, assets, output, other, _ = production
    tool = "mcp__agora__hub_call_app"
    source = assets / "data.csv"
    source.write_text("sample,value\none,1\n", encoding="utf-8")
    private = other / source.name
    private.write_bytes(source.read_bytes())
    base = {"app": "nightingale", "tool": "data_ingest",
            "arguments": {"path": str(source), "name": "sample"}}
    gate = ToolRunSecurityContext(workspace=str(workspace), external_untrusted_context_seen=True)
    assert gate.decision_for(tool, base).allowed
    routed = worker_file_scope.connector_arguments(tool, base)
    assert routed["arguments"]["name"].startswith("job_")
    assert routed["arguments"]["path"] == str(source)
    for changes in ({"path": str(private)}, {"kind": "folder"}, {"kind": "hoard"},
                    {"action": "delete"}, {"options": {"source": str(private)}}):
        assert worker_file_scope.call_denial(tool, {**base, "arguments": {**base["arguments"], **changes}})
    assert worker_file_scope.call_denial(tool, {**base, "tool": "data_list"})
    assert worker_file_scope.call_denial(tool, {**base, "app": "other"})
    export = {**base, "tool": "data_export",
              "arguments": {"dataset": "sample", "path": str(output / "table.xlsx")}}
    assert gate.decision_for(tool, export).allowed
    args = worker_file_scope.connector_arguments(tool, export)["arguments"]
    assert args["dataset"] == routed["arguments"]["name"]
    assert args["format"] == "xlsx"
    for path in (assets / "table.xlsx", other / "table.xlsx", output / "%TEMP%.xlsx"):
        assert worker_file_scope.call_denial(tool, {**export, "arguments": {**export["arguments"], "path": str(path)}})
    undo = {**base, "tool": "data_export_undo", "arguments": {"token": "fixture"}}
    assert worker_file_scope.call_denial(tool, undo)
    scope = worker_file_scope.current()
    scope.apps.observe(export, {"exit_code": 0, "stdout": json.dumps({
        "undo": {"tool": "data_export_undo", "arguments": {"token": "fixture"}},
    })})
    assert gate.decision_for(tool, undo).allowed

    new = {"app": "writer", "tool": "wh_document_new", "arguments": {"text": "Fixture"}}
    save = {"app": "writer", "tool": "wh_document_save",
            "arguments": {"sessionId": "observed", "path": str(output / "draft.docx")}}
    assert gate.decision_for(tool, new).allowed
    assert worker_file_scope.call_denial(tool, save)
    scope.apps.observe(new, {"exit_code": 0, "stdout": json.dumps({"result": {"sessionId": "observed"}})})
    assert gate.decision_for(tool, save).allowed
    assert worker_file_scope.call_denial(tool, {**save, "arguments": {**save["arguments"], "sessionId": "other"}})
    (output / "draft.docx").touch()
    assert worker_file_scope.call_denial(tool, save)


def test_worker_can_check_its_output_workbook_after_external_context(production):
    workspace, assets, output, other, _ = production
    gate = ToolRunSecurityContext(workspace=str(workspace), external_untrusted_context_seen=True)
    table = output / "table.xlsx"
    table.touch()
    assert worker_file_scope.current().readable(str(table))
    validate = "mcp__agora__hub_piece_validate"
    direct = {"path": str(table), "profile": "spreadsheet", "requirements": {"row_count": 2}}
    assert gate.decision_for(validate, direct).allowed
    assert not gate.decision_for(validate, {**direct, "piece_id": 1}).allowed
    for folder in (assets, other):
        candidate = folder / table.name
        candidate.touch()
        assert not gate.decision_for(validate, {**direct, "path": str(candidate)}).allowed

    record = "mcp__agora__hub_piece_validate_record"
    fields = {**direct, "piece_id": 1, "task_id": 74, "space_id": "estudio"}
    assert gate.decision_for(record, fields).allowed
    args = worker_file_scope.connector_arguments(record, fields)
    assert args["_worker_output_path"] == str(table) and args["agent"] == "worker-fixture"
    assert "path" not in args and "output_path" not in args
    assert gate.decision_for(record, {**fields, "output_path": str(table)}).allowed
    without_space = {key: value for key, value in fields.items() if key != "space_id"}
    assert gate.decision_for(record, without_space).allowed
    assert worker_file_scope.connector_arguments(record, without_space)["space_id"] == "estudio"
    second = output / "other.xlsx"
    second.touch()
    assert "same output" in worker_file_scope.call_denial(record, {**fields, "output_path": str(second)})
    for tool, base in ((record, fields), (validate, direct)):
        decision = gate.decision_for(tool, {**base, "requirements": {"dataset": {"name": "ungranted"}}})
        assert not decision.allowed and not decision.approval_required
        assert '"dataset"' in decision.reason
    for change in ({"space_id": "another"}, {"task_id": 75}, {"agent": "another"}):
        assert not gate.decision_for(record, {**fields, **change}).allowed


_PROFILE_OUTPUTS = {
    "document": ("report.docx", {"resolve_remote": False}),
    "slides": ("deck.pptx", {"slide_count": 3, "size_emu": [12192000, 6858000]}),
    "narrative": ("story.pdf", {"min_words": 10, "page_count": 2, "continuity_declarations": {"4": "kept"}}),
    "print-mesh": ("figure.3mf", {"min_wall_mm": 1.2, "build_volume_mm": [220, 220, 250]}),
    "image": ("sheet.png", {"size_px": [1024, 1024]}),
    "spreadsheet": ("table.xlsx", {"row_count": 2}),
}


@pytest.mark.parametrize("profile", sorted(_PROFILE_OUTPUTS))
def test_worker_checks_its_own_output_of_every_profile_without_a_card(production, profile):
    workspace, assets, output, other, _ = production
    name, requirements = _PROFILE_OUTPUTS[profile]
    gate = ToolRunSecurityContext(workspace=str(workspace), external_untrusted_context_seen=True)
    record, validate = "mcp__agora__hub_piece_validate_record", "mcp__agora__hub_piece_validate"
    piece = output / name
    piece.touch()
    base = {"piece_id": 1, "task_id": 74, "space_id": "estudio", "agent": "worker-fixture", "profile": profile,
            "requirements": requirements}
    fields = {**base, "output_path": str(piece)}
    assert gate.decision_for(record, fields).allowed
    args = worker_file_scope.connector_arguments(record, fields)
    assert args["_worker_output_path"] == str(piece) and args["agent"] == "worker-fixture"
    # Registered pieces of another task, space or agent, and files outside the scope, keep the card.
    for change in ({"task_id": 75}, {"space_id": "another"}, {"agent": "another"}):
        decision = gate.decision_for(record, {**fields, **change})
        assert not decision.allowed and decision.approval_required, change
    for folder in (assets, other):
        (folder / name).touch()
        assert not gate.decision_for(record, {**fields, "output_path": str(folder / name)}).allowed
    direct = {"path": str(piece), "profile": profile, "requirements": requirements}
    assert gate.decision_for(validate, direct).allowed
    assert not gate.decision_for(validate, {**direct, "path": str(other / name)}).allowed
    # Only ordinary image checks may read a file that is merely declared for reading.
    assert gate.decision_for(validate, {**direct, "path": str(assets / name)}).allowed == (profile == "image")
    assert not gate.decision_for(validate, {**direct, "piece_id": 1}).allowed
    if profile in {"document", "slides"}:
        # A worker never asks the Hub to fetch remote links, whatever Hub version is deployed.
        for tool, base_fields in ((record, fields), (validate, direct)):
            reached = gate.decision_for(tool, {**base_fields, "requirements": {**requirements, "resolve_remote": True}})
            assert not reached.allowed and not reached.approval_required and '"resolve_remote"' in reached.reason
            assert gate.decision_for(tool, {**base_fields, "requirements": {**requirements, "resolve_remote": False}}).allowed
    # A requirement the profile does not define is named instead of forwarded.
    extra = gate.decision_for(record, {**fields, "requirements": {**requirements, "unknown_key": 1}})
    assert not extra.allowed and not extra.approval_required and '"unknown_key"' in extra.reason


def test_worker_keeps_the_card_for_video_web_and_game_mesh_checks_and_other_undeclared_inputs(production):
    workspace, assets, output, other, _ = production
    gate = ToolRunSecurityContext(workspace=str(workspace), external_untrusted_context_seen=True)
    record, validate = "mcp__agora__hub_piece_validate_record", "mcp__agora__hub_piece_validate"
    base = {"piece_id": 1, "task_id": 74, "space_id": "estudio", "agent": "worker-fixture"}
    # These profiles can reach resources outside the file, so they ask for the person's go-ahead.
    for name, profile in (("clip.mp4", "video"), ("site.zip", "web"), ("hero.glb", "game-mesh"),
                          ("hero.gltf", "game-mesh")):
        piece = output / name
        piece.touch()
        decision = gate.decision_for(record, {**base, "profile": profile, "output_path": str(piece)})
        assert not decision.allowed and decision.approval_required, profile
        assert not gate.decision_for(validate, {"path": str(piece), "profile": profile}).allowed
    # Remote or undeclared sources are not whitelisted keys, and a path check needs the profile's own suffix.
    clip = output / "story.pdf"
    clip.touch()
    inside = assets / "source.docx"
    inside.touch()
    for profile, requirements in (("document", {"citations": {"S1": "https://example.test/"}}),
                                  ("narrative", {"source_path": str(inside)}),
                                  ("spreadsheet", {"dataset": {"name": "x", "version": 1}})):
        decision = gate.decision_for(record, {**base, "profile": profile, "output_path": str(clip),
                                              "requirements": requirements})
        assert not decision.allowed and not decision.approval_required
    for suffix, profile in ((".docx", "spreadsheet"), (".xlsx", "document")):
        piece = output / f"piece{suffix}"
        piece.touch()
        assert not gate.decision_for(validate, {"path": str(piece), "profile": profile}).allowed


def test_worker_reports_extra_and_missing_app_arguments(production):
    workspace, assets, _, _, _ = production
    gate = ToolRunSecurityContext(workspace=str(workspace), external_untrusted_context_seen=True)
    tool = "mcp__agora__hub_call_app"
    data = {"app": "nightingale", "tool": "data_ingest",
            "arguments": {"path": str(assets / "in.csv"), "fmt": "csv", "options": {}}}
    decision = gate.decision_for(tool, data)
    assert not decision.allowed and not decision.approval_required
    assert 'Unexpected arguments "fmt", "options"' in decision.reason
    assert 'Sobran los argumentos "fmt", "options"' in decision.reason
    assert 'Missing argument "name"' in decision.reason
    assert 'Falta el argumento "name"' in decision.reason
    outer = worker_file_scope.call_denial(tool, {"app": "nightingale", "tool": "data_ingest", "action": "ingest"})
    assert '"action"' in outer and '"arguments"' in outer
    writer = {"app": "writer", "tool": "wh_document_save_new", "arguments": {"path": "unused.docx"}}
    assert 'Missing argument "sessionId"' in worker_file_scope.call_denial(tool, writer)


def test_worker_distinguishes_unknown_hub_tool_from_known_tool_outside_scope(production, monkeypatch):
    from src import tool_utils

    prefix = "mcp__agora__hub_"
    known = prefix + "agora_gate_decide"
    available = prefix + "agora_piece_add"

    class Catalog:
        def get_all_tools(self):
            return [{"qualified_name": name} for name in (known, available)]

    monkeypatch.setattr(tool_utils, "get_mcp_manager", Catalog)
    assert worker_file_scope.call_denial(known, {}) == worker_file_scope.TOOL_DENIAL
    error = worker_file_scope.call_denial(prefix + "piece_add", {})
    assert '"hub_piece_add" does not exist' in error
    assert '"hub_piece_add" no existe' in error
    assert available in error
    assert known not in error


def test_worker_reopens_readable_docx_and_undoes_only_its_own_save(production):
    _, assets, output, other, _ = production
    scope = worker_file_scope.current()
    tool = "mcp__agora__hub_call_app"

    def args(name, **fields):
        return {"app": "writer", "tool": name, "arguments": fields}

    for folder in (assets, output, other):
        (folder / "draft.docx").touch()
    reopen = args("wh_document_open", path=str(assets / "draft.docx"))
    assert not worker_file_scope.call_denial(tool, reopen)
    # Its own output folder can be reopened too; a folder it never declared cannot.
    assert not worker_file_scope.call_denial(tool, args("wh_document_open", path=str(output / "draft.docx")))
    assert worker_file_scope.call_denial(tool, args("wh_document_open", path=str(other / "draft.docx")))
    read = args("wh_document_text", sessionId="opened")
    assert worker_file_scope.call_denial(tool, read)
    scope.apps.observe(reopen, {"exit_code": 0, "structured_content": {"sessionId": "opened"}})
    assert not worker_file_scope.call_denial(tool, read)

    target = str(output / "new.docx")
    save = args("wh_document_save_new", sessionId="opened", path=target)
    assert not worker_file_scope.call_denial(tool, save)
    for folder in (assets, other):
        assert worker_file_scope.call_denial(tool, args("wh_document_save_new", sessionId="opened",
                                                       path=str(folder / "new.docx")))
    undo = args("wh_document_save_undo", token="issued")
    assert worker_file_scope.call_denial(tool, undo)
    success = {"undo": {"tool": undo["tool"], "arguments": undo["arguments"]}}
    scope.apps.observe(save, {"exit_code": 0, "structured_content": {"ok": False, "result": success}})
    assert worker_file_scope.call_denial(tool, undo)
    scope.apps.observe(save, {"exit_code": 0, "structured_content": {"ok": True, "result": success}})
    assert not worker_file_scope.call_denial(tool, undo)
    assert worker_file_scope.call_denial(tool, args("wh_document_save_undo", token="other"))
    scope.apps.observe(undo, {"exit_code": 0, "structured_content": {"undone": True}})
    assert worker_file_scope.call_denial(tool, undo)

    close = args("wh_document_close", sessionId="opened")
    scope.apps.observe(close, {"exit_code": 0, "structured_content": {"closed": True}})
    assert worker_file_scope.call_denial(tool, read)
