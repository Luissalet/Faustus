"""A confined production worker can export several of its datasets as one workbook."""
import pytest

from src import worker_file_scope
from src.tool_capabilities import ToolRunSecurityContext

TOOL = "mcp__agora__hub_call_app"


@pytest.fixture
def scope(tmp_path, monkeypatch):
    folders = {name: tmp_path / name for name in ("workspace", "output", "other")}
    for folder in folders.values():
        folder.mkdir()
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure({
        "workspace": str(folders["workspace"]), "read_paths": [],
        "write_paths": [str(folders["output"])], "read_files": [],
        "production": {"space_id": "estudio", "task_id": 74, "order_id": 6, "agent": "worker-fixture"},
        "apps": {"nightingale": ["data_ingest", "data_export", "data_export_undo"]},
    })
    return folders


def export(scope, **changes):
    arguments = {"dataset": "sales", "path": str(scope["output"] / "book.xlsx"), "mode": "sheets", **changes}
    return {"app": "nightingale", "tool": "data_export", "arguments": arguments}


def test_sheets_export_is_routed_with_every_dataset_in_the_job_namespace(scope):
    call = export(scope, sheet_name="Sales", totals=True, extra_sheets=[
        {"dataset": "costs", "version": 2, "sheet_name": "Costs", "totals": False}, {"dataset": "staff"}])
    assert not worker_file_scope.call_denial(TOOL, call)
    gate = ToolRunSecurityContext(workspace=str(scope["workspace"]), external_untrusted_context_seen=True)
    assert gate.decision_for(TOOL, call).allowed
    args = worker_file_scope.connector_arguments(TOOL, call)["arguments"]
    prefix = args["dataset"].removesuffix("sales")
    assert prefix.startswith("job_") and prefix.endswith("_")
    assert args["mode"] == "sheets" and args["format"] == "xlsx" and args["totals"] is True
    assert args["sheet_name"] == "Sales" and args["path"] == str(scope["output"] / "book.xlsx")
    assert args["extra_sheets"] == [
        {"dataset": prefix + "costs", "version": 2, "sheet_name": "Costs", "totals": False},
        {"dataset": prefix + "staff"}]


def test_sheets_export_without_options_and_flat_export_still_work(scope):
    assert not worker_file_scope.call_denial(TOOL, export(scope))
    flat = export(scope)
    flat["arguments"].pop("mode")
    assert not worker_file_scope.call_denial(TOOL, flat)
    assert worker_file_scope.connector_arguments(TOOL, flat)["arguments"]["mode"] == "flat"
    csv = export(scope, mode="flat", format="csv", path=str(scope["output"] / "table.csv"))
    assert not worker_file_scope.call_denial(TOOL, csv)


def denial(scope, **changes):
    return worker_file_scope.call_denial(TOOL, export(scope, **changes))


@pytest.mark.parametrize("changes, named", [
    ({"extra_sheets": [{"dataset": "Costs Table"}]}, None),
    ({"extra_sheets": [{"dataset": "a__b"}]}, None),
    ({"extra_sheets": [{"dataset": 7}]}, None),
    ({"extra_sheets": [{"dataset": "costs", "path": "x.xlsx"}]}, '"path"'),
    ({"extra_sheets": [{"dataset": "costs", "format": "csv", "mode": "flat"}]}, '"format", "mode"'),
    ({"extra_sheets": [{"sheet_name": "Costs"}]}, '"dataset"'),
    ({"extra_sheets": [{}]}, '"dataset"'),
    ({"extra_sheets": [{"dataset": "costs", "version": -1}]}, "version"),
    ({"extra_sheets": [{"dataset": "costs", "version": True}]}, "version"),
    ({"extra_sheets": [{"dataset": "costs", "version": "2"}]}, "version"),
    ({"extra_sheets": [{"dataset": "costs", "sheet_name": 3}]}, "sheet_name"),
    ({"extra_sheets": [{"dataset": "costs", "totals": "yes"}]}, "totals"),
    ({"extra_sheets": {"dataset": "costs"}}, "extra_sheets"),
    ({"extra_sheets": ["costs"]}, "extra_sheets"),
    ({"sheet_name": ["Sales"]}, "sheet_name"),
    ({"totals": 1}, "totals"),
    ({"format": "csv", "path": "table.csv"}, "xlsx"),
    ({"mode": "preserve_workbook"}, "mode"),
    ({"mode": "inventory"}, "mode"),
])
def test_sheets_export_refuses_what_is_outside_the_job(scope, changes, named):
    if changes.get("path") == "table.csv":
        changes = {**changes, "path": str(scope["output"] / "table.csv")}
    message = denial(scope, **changes)
    assert message
    if named:
        assert named in message and " / " in message


def test_rejection_names_the_extra_and_the_missing_argument_in_both_languages(scope):
    message = denial(scope, extra_sheets=[{"path": "x", "format": "csv"}])
    assert 'Unexpected arguments "format", "path"' in message and 'Sobran los argumentos "format", "path"' in message
    assert 'Missing argument "dataset"' in message and 'Falta el argumento "dataset"' in message


def test_sheet_options_need_sheets_mode(scope):
    for key, value in (("sheet_name", "Sales"), ("totals", True), ("extra_sheets", [{"dataset": "costs"}])):
        message = denial(scope, mode="flat", **{key: value})
        assert message and f'"{key}"' in message and "sheets" in message
    flat = export(scope, sheet_name="Sales")
    flat["arguments"].pop("mode")
    assert 'need "mode": "sheets"' in worker_file_scope.call_denial(TOOL, flat)


def test_sheets_export_path_stays_inside_the_write_paths(scope):
    assert denial(scope, path=str(scope["other"] / "book.xlsx"))
    assert denial(scope, path=str(scope["output"] / "book.csv"))
    assert denial(scope, path=str(scope["output"] / "%TEMP%.xlsx"))
    assert denial(scope, dataset="sales", path="book.xlsx")


def test_unknown_keys_still_fail_for_the_export_itself(scope):
    message = denial(scope, version=1)
    assert 'Unexpected argument "version"' in message


@pytest.mark.parametrize("mode", ["flat", "sheets"])
@pytest.mark.parametrize("lang", ["es", "en"])
def test_export_language_is_forwarded_for_both_modes(scope, mode, lang):
    call = export(scope, mode=mode, lang=lang)
    assert not worker_file_scope.call_denial(TOOL, call)
    assert worker_file_scope.connector_arguments(TOOL, call)["arguments"]["lang"] == lang


def test_export_without_a_language_sends_none(scope):
    assert "lang" not in worker_file_scope.connector_arguments(TOOL, export(scope))["arguments"]


@pytest.mark.parametrize("lang", ["fr", "ES", "", None, 1, ["es"]])
def test_export_language_is_only_es_or_en(scope, lang):
    message = worker_file_scope.call_denial(TOOL, export(scope, lang=lang))
    assert message and '"es"' in message and '"en"' in message and " / " in message
