"""The production connector grants only datasets ingested by this worker."""
import ast
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import worker_app_scope, worker_file_scope
from src.tool_capabilities import ToolRunSecurityContext

TOOL = "mcp__agora__hub_call_app"
SQL = "SELECT status, count(*) AS n FROM dataset GROUP BY status"


def nightingale(tool, **arguments):
    return {"app": "nightingale", "tool": tool, "arguments": arguments}


@pytest.fixture
def launch(tmp_path, monkeypatch):
    source = tmp_path / "status.csv"
    source.write_text("status\nopen\ndone\nopen\n", encoding="utf-8")
    fields = {
        "workspace": str(tmp_path),
        "read_paths": [],
        "write_paths": [],
        "read_files": [str(source)],
        "production": {"space_id": "estudio", "task_id": 3819, "order_id": None, "agent": "fixture-a"},
        "apps": {"nightingale": ["data_ingest", "data_query"]},
    }
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    return fields, source


def test_headless_launcher_accepts_the_query_scope(launch, monkeypatch, tmp_path):
    from integrations.harbor import serve_headless

    fields, _ = launch
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, "app", SimpleNamespace(app=object()))
    monkeypatch.chdir(tmp_path)
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **args: started.append(worker_file_scope.current()))
    assert serve_headless.main(["--data", str(tmp_path / "runtime"), "--endpoint-url", "",
                               "--agora-file-scope", json.dumps(fields)]) == 0
    assert started[0].apps.tools["nightingale"] == {"data_ingest", "data_query"}


@pytest.mark.parametrize("tool", ["data_transform", "data_profile", "unknown"])
def test_other_data_tools_are_rejected_at_startup_and_dispatch(launch, tool):
    fields, _ = launch
    with pytest.raises(ValueError, match="Unsupported tools") as rejected:
        worker_file_scope.configure({**fields, "apps": {"nightingale": [tool]}})
    english, spanish = str(rejected.value).split(" / ")
    for message in (english, spanish):
        assert all(word in message for word in ("nightingale", tool, "data_ingest", "data_query", "data_export"))
    worker_file_scope.configure(fields)
    assert 'Use a declared "tool"' in worker_file_scope.call_denial(TOOL, nightingale(tool))


def test_launch_reports_all_unknown_tools_for_the_app(launch):
    fields, _ = launch
    apps = {"nightingale": ["data_ingest", "data_profile", "data_query", "data_transform", "data_export"],
            "writer": ["wh_document_import", "wh_document_save", "wh_document_close"]}
    with pytest.raises(ValueError) as rejected:
        worker_file_scope.configure({**fields, "apps": apps})
    english, spanish = str(rejected.value).split(" / ")
    assert "Supported tools" in english and "Herramientas admitidas" in spanish
    assert all(text in message for message in (english, spanish)
               for text in ("nightingale", "data_profile", "data_transform", "data_export_undo", "data_undo"))


def test_launch_reports_unknown_app_and_supported_apps():
    with pytest.raises(ValueError) as rejected:
        worker_app_scope.WorkerApps.from_launch({"other": ["some_tool"]}, "workspace")
    english, spanish = str(rejected.value).split(" / ")
    assert "Supported apps" in english and "Aplicaciones admitidas" in spanish
    assert all(text in message for message in (english, spanish)
               for text in ("other", "some_tool", "nightingale", "writer"))


def test_launch_reports_apps_when_the_scope_is_not_an_object():
    with pytest.raises(ValueError) as rejected:
        worker_app_scope.WorkerApps.from_launch([], "workspace")
    english, spanish = str(rejected.value).split(" / ")
    assert '"apps"' in english and '"apps"' in spanish


def test_catalog_can_be_read_without_importing_the_application():
    source = Path(worker_app_scope.__file__).read_text(encoding="utf-8")
    declaration = next(node.value for node in ast.parse(source).body
                       if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                       and node.targets[0].id == "_SUPPORTED")
    catalog = ast.literal_eval(declaration)
    apps = {app: list(tools) for app, tools in catalog.items()}
    assert catalog == worker_app_scope._SUPPORTED
    accepted = worker_app_scope.WorkerApps.from_launch(apps, "workspace").tools
    assert accepted.keys() == {"nightingale", "writer", "vitruvius"}
    assert {app: accepted[app] for app in ("nightingale", "writer")} == {
        "nightingale": {"data_ingest", "data_query", "data_export", "data_export_undo", "data_undo"},
        "writer": {"wh_document_new", "wh_document_open", "wh_document_import", "wh_document_text",
                   "wh_document_close", "wh_document_save", "wh_document_save_new", "wh_document_save_undo"},
    }


def test_query_requires_this_workers_successful_ingest_receipt(launch, monkeypatch):
    fields, source = launch
    worker_file_scope.configure(fields)
    scope = worker_file_scope.current()
    gate = ToolRunSecurityContext(workspace=fields["workspace"], external_untrusted_context_seen=True)
    ingest = worker_file_scope.connector_arguments(TOOL, nightingale("data_ingest", path=str(source), name="status"))
    name = ingest["arguments"]["name"]
    receipt = {"id": 17, "name": name}

    def query(dataset):
        return nightingale("data_query", dataset=dataset, sql=SQL)

    def denied(dataset):
        error = worker_file_scope.call_denial(TOOL, query(dataset))
        english, spanish = error.split(" / ")
        assert '"dataset"' in english and "you ingested in this task" in english
        assert '"dataset"' in spanish and "hayas ingerido en esta tarea" in spanish

    denied("status")
    for exit_code, reply in ((1, receipt), (0, {"ok": False, "result": receipt}),
                             (0, {"id": 17, "name": "unrelated"}), (0, {"id": True, "name": name})):
        scope.apps.observe(ingest, {"exit_code": exit_code, "structured_content": reply})
        denied("status")

    scope.apps.observe(ingest, {"exit_code": 0, "structured_content": {
        "ok": True, "result": receipt}})
    for selector in ("status", name, 17, "17"):
        assert gate.decision_for(TOOL, query(selector)).allowed
        assert worker_file_scope.connector_arguments(TOOL, query(selector))["arguments"] == {
            "sql": {"dataset_id": 17, "name": name, "statement": SQL}, "limit": 200}
    for selector in ("unrelated", 18, "18", True, {"id": 17}):
        denied(selector)
    assert 'Unexpected argument "dataset_id"' in worker_file_scope.call_denial(
        TOOL, nightingale("data_query", dataset="status", sql=SQL, dataset_id=18))

    # Even a separate launch using the same workspace and task has no receipt.
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure({**fields, "production": {**fields["production"], "agent": "fixture-b"}})
    for selector in ("status", name, 17, "17"):
        denied(selector)

    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure({**fields, "production": {**fields["production"], "task_id": 3820}})
    denied(17)


@pytest.mark.asyncio
async def test_dispatch_records_ingest_before_allowing_query(launch, monkeypatch):
    from src.agent_tools import ToolBlock
    from src.tool_execution import NO_TOOL_SECURITY_CONTEXT, execute_tool_block

    fields, source = launch
    worker_file_scope.configure(fields)
    forwarded = []

    async def connector(tool, call):
        assert tool == TOOL
        forwarded.append(call)
        if call["tool"] == "data_ingest":
            data = {"id": 17, "name": call["arguments"]["name"]}
        else:
            assert call["arguments"]["sql"]["dataset_id"] == 17
            data = {"rows": [{"status": "open", "n": 2}]}
        return {"exit_code": 0, "structured_content": {"ok": True, "result": data}}

    monkeypatch.setattr("src.tool_execution.get_mcp_manager", lambda: SimpleNamespace(call_tool=connector))
    monkeypatch.setattr("src.tool_execution.owner_is_admin_or_single_user", lambda owner: True)

    async def dispatch(call):
        _, result = await execute_tool_block(ToolBlock(TOOL, json.dumps(call)),
                                             security_context=NO_TOOL_SECURITY_CONTEXT,
                                             workspace=fields["workspace"])
        return result

    query = nightingale("data_query", dataset="status", sql=SQL)
    assert (await dispatch(query))["exit_code"] == 1
    ingested = await dispatch(nightingale("data_ingest", path=str(source), name="status"))
    assert ingested["exit_code"] == 0, ingested
    assert (await dispatch(query))["structured_content"]["result"]["rows"] == [{"status": "open", "n": 2}]
    assert (await dispatch(nightingale("data_query", dataset=18, sql=SQL)))["exit_code"] == 1
    assert [call["tool"] for call in forwarded] == ["data_ingest", "data_query"]
