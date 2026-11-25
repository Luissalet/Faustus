import json

import pytest

from src import worker_file_scope
from src.agent_tools import ToolBlock
from src.tool_execution import NO_TOOL_SECURITY_CONTEXT, execute_tool_block
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS, validate_tool_arguments


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    path = tmp_path / "work"
    path.mkdir()
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    monkeypatch.setattr("src.tool_execution.owner_is_admin_or_single_user", lambda owner: True)
    worker_file_scope.configure({
        "workspace": str(path), "read_paths": [], "write_paths": [],
        "read_files": [str(tmp_path / "declared.json")],
    })
    return path


async def call(workspace, **fields):
    _, result = await execute_tool_block(
        ToolBlock("inspect_text", json.dumps(fields)), workspace=str(workspace),
        security_context=NO_TOOL_SECURITY_CONTEXT,
    )
    return result


async def inspect(workspace, **fields):
    result = await call(workspace, **fields)
    assert result["exit_code"] == 0, result
    return json.loads(result["output"])


def test_native_schema_available_to_worker(workspace):
    fields = {"action": "diff", "path": "a.txt", "path_b": "b.txt", "pattern": r"`([^`]+)`"}
    assert any(entry["function"]["name"] == "inspect_text" for entry in FUNCTION_TOOL_SCHEMAS)
    assert worker_file_scope.allows_tool("inspect_text")
    assert worker_file_scope.permits_unattended_io("inspect_text", fields)
    assert not validate_tool_arguments("inspect_text", fields)


async def test_count_lines_character_and_pattern(workspace):
    path = workspace / "notes.txt"
    source = "\ufefféé cat cat\r\n\r\ncat."
    path.write_bytes(source.encode("utf-8"))
    assert await inspect(workspace, action="count", path=path.name) == {"line_count": 3}
    result = await inspect(workspace, action="count", path=path.name, character="é", limit=2)
    assert result == {"line_count": 3, "total": 2, "lines": [{"line": 1, "count": 2},
                                                            {"line": 2, "count": 0}], "next_offset": 2}
    result = await inspect(workspace, action="count", path=path.name, pattern=r"\bcat\b", offset=2, limit=1)
    assert result == {"line_count": 3, "total": 3, "lines": [{"line": 3, "count": 1}], "next_offset": None}
    assert path.read_bytes() == source.encode("utf-8")
    path.write_bytes(b"")
    assert await inspect(workspace, action="count", path=path.name) == {"line_count": 0}


async def test_pytest_progress_and_summary(workspace):
    path = workspace / "run.log"
    path.write_text(
        "# Metadata... F, E and s are prose\n"
        "\x1b[32m..sF\x1b[0m [ 50%]\n"
        "tests/test_one.py .ExX [100%]\n"
        "traceback... and more dots\n"
        "=== 1 failed, 3 passed, 1 skipped, 1 error in 0.08s ===\n",
        encoding="utf-8",
    )
    for offset, line in ((0, 2), (1, 3)):
        result = await inspect(workspace, path=path.name, action="pytest", offset=offset, limit=1)
        assert result["counts"] == {".": 3, "s": 1, "F": 1, "E": 1, "x": 1, "X": 1}
        assert result["progress_lines"] == 2
        assert result["summary"] == {"line": 5, "text": "=== 1 failed, 3 passed, 1 skipped, 1 error in 0.08s ==="}
        assert result["lines"][0]["line"] == line
        assert result["next_offset"] == (1 if offset == 0 else None)
    path.write_text("........s...", encoding="utf-8")
    assert (await inspect(workspace, path=path.name, action="pytest"))["summary"] is None


async def test_diff_uses_declared_files_and_returns_sorted_unique_sets(workspace):
    manual = workspace / "manual.md"
    saved = workspace.parent / "declared.json"
    manual.write_text("`same`, `same`, `manual`, `another`", encoding="utf-8")
    saved.write_text(json.dumps([{"name": "same"}, {"name": "listed"}, {"name": "listed"}]), encoding="utf-8")
    args = dict(action="diff", path=manual.name, path_b=str(saved),
                pattern=r"`([a-z]+)`", pattern_b=r'"name"\s*:\s*"([a-z]+)"')
    result = await inspect(workspace, **args, limit=1)
    assert result == {
        "a_count": 3, "b_count": 2,
        "only_a": {"count": 2, "items": ["another"], "next_offset": 1},
        "only_b": {"count": 1, "items": ["listed"], "next_offset": None},
        "both": {"count": 1, "items": ["same"], "next_offset": None},
    }
    assert (await inspect(workspace, **args, offset=1))["only_a"]["items"] == ["manual"]
    manual.write_text("   same   \n\n", encoding="utf-8")
    assert (await inspect(workspace, **{**args, "pattern": r"\bsame\b"}))["both"]["items"] == ["same"]
    del args["pattern"]
    assert (await inspect(workspace, **args))["both"]["items"] == ["same"]


@pytest.mark.parametrize("field", ["path", "path_b"])
async def test_diff_denies_undeclared_inputs(workspace, field):
    permitted = workspace / "a.txt"
    permitted.write_text("public", encoding="utf-8")
    unrelated = workspace.parent / "b.txt"
    unrelated.write_text("outside", encoding="utf-8")
    args = dict(action="diff", path=permitted.name, path_b=permitted.name)
    result = await call(workspace, **{**args, field: str(unrelated)})
    assert result["policy"] == "worker_file_scope"


async def test_public_owner_cannot_read_worker_files(workspace, monkeypatch):
    monkeypatch.setattr("src.tool_execution.owner_is_admin_or_single_user", lambda owner: False)
    (workspace / "notes.txt").write_text("fixture", encoding="utf-8")
    result = await call(workspace, action="count", path="notes.txt")
    assert result["exit_code"] == 1
    assert "restricted to admin users" in result["error"]


@pytest.mark.parametrize("args, error", [
    ({"character": ".."}, "one non-newline"),
    ({"character": "\n"}, "one non-newline"),
    ({"character": ".", "pattern": "."}, "either"),
    ({"pattern": "("}, "Invalid regular expression"),
    ({"limit": 0}, "limit"),
    ({"save_to": "output.txt"}, "Unexpected argument"),
])
async def test_count_rejects_bad_arguments(workspace, args, error):
    (workspace / "notes.txt").write_text("abc", encoding="utf-8")
    result = await call(workspace, action="count", path="notes.txt", **args)
    assert result["exit_code"] == 1
    assert error in result["error"]
    assert not (workspace / "output.txt").exists()


async def test_count_times_out_on_slow_pattern(workspace, monkeypatch):
    from src.agent_tools import text_inspect_tool

    monkeypatch.setattr(text_inspect_tool, "_REGEX_SECONDS", 0.01)
    (workspace / "notes.txt").write_text("a" * 20_000 + "!", encoding="utf-8")
    result = await call(workspace, action="count", path="notes.txt", pattern=r"^(a+)+$")
    assert result["exit_code"] == 1
    assert "took too long" in result["error"]


@pytest.mark.parametrize("source", [b"abc\0def", b"\xff"])
async def test_count_rejects_non_text_file(workspace, source):
    (workspace / "notes.txt").write_bytes(source)
    result = await call(workspace, action="count", path="notes.txt")
    assert result["exit_code"] == 1
    assert "Expected UTF-8 text" in result["error"]
