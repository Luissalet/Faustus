"""A confined production worker can give its own document titles, headings and tables."""
import json

import pytest

from src import worker_file_scope

TOOL = "mcp__agora__hub_call_app"
REPORT = ("<h1>Informe</h1><h2>Resumen</h2><p>Texto con <strong>énfasis</strong> y "
          '<a href="https://example.invalid/fuente">una fuente</a>.</p><ul><li>Uno</li><li>Dos</li></ul>'
          '<table><caption>Cifras</caption><thead><tr><th>Región</th><th colspan="2">Valor</th></tr></thead>'
          "<tbody><tr><td>Norte</td><td>3</td><td>30</td></tr></tbody></table><hr><br>")


@pytest.fixture
def scope(tmp_path, monkeypatch):
    folders = {name: tmp_path / name for name in ("workspace", "output")}
    for folder in folders.values():
        folder.mkdir()
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure({
        "workspace": str(folders["workspace"]), "read_paths": [],
        "write_paths": [str(folders["output"])], "read_files": [],
        "production": {"space_id": "estudio", "task_id": 74, "order_id": 6, "agent": "worker-fixture"},
        "apps": {"writer": ["wh_document_new", "wh_document_import", "wh_document_save", "wh_document_save_new", "wh_document_close"]},
    })
    return folders


def importing(**arguments):
    return {"app": "writer", "tool": "wh_document_import", "arguments": arguments}


def test_structured_html_reaches_the_app_unchanged(scope):
    call = importing(html=REPORT)
    assert not worker_file_scope.call_denial(TOOL, call)
    assert worker_file_scope.connector_arguments(TOOL, call)["arguments"] == {"html": REPORT}


def test_import_may_only_replace_a_session_the_worker_owns(scope):
    apps = worker_file_scope.current().apps
    assert worker_file_scope.call_denial(TOOL, importing(html=REPORT, sessionId="foreign"))
    created = {"app": "writer", "tool": "wh_document_new", "arguments": {"text": "x"}}
    apps.observe(created, {"exit_code": 0, "stdout": json.dumps({"result": {"sessionId": "own"}})})
    assert not worker_file_scope.call_denial(TOOL, importing(html=REPORT, sessionId="own"))
    assert worker_file_scope.call_denial(TOOL, importing(html=REPORT, sessionId=7))


def test_an_imported_session_can_be_saved_and_a_foreign_one_cannot(scope):
    apps = worker_file_scope.current().apps
    target = str(scope["output"] / "report.docx")
    save = {"app": "writer", "tool": "wh_document_save_new", "arguments": {"sessionId": "made", "path": target}}
    assert worker_file_scope.call_denial(TOOL, save)
    apps.observe(importing(html=REPORT), {"exit_code": 0, "stdout": json.dumps({"result": {"sessionId": "made"}})})
    assert not worker_file_scope.call_denial(TOOL, save)
    apps.observe(importing(html=REPORT), {"exit_code": 1, "stdout": json.dumps({"result": {"sessionId": "failed"}})})
    assert "failed" not in apps.documents


@pytest.mark.parametrize("save_tool", ["wh_document_save", "wh_document_save_new"])
def test_existing_docx_names_the_path_and_preserves_the_file(scope, save_tool):
    apps = worker_file_scope.current().apps
    apps.observe(importing(html=REPORT), {"exit_code": 0, "structured_content": {"sessionId": "own"}})
    target = scope["output"] / "existing.docx"
    target.write_bytes(b"existing document")
    call = {"app": "writer", "tool": save_tool, "arguments": {"sessionId": "own", "path": str(target)}}

    denial = worker_file_scope.call_denial(TOOL, call)
    assert '"path" already exists' in denial and '"path" ya existe' in denial
    assert "different filename" in denial and "otro nombre" in denial
    assert target.read_bytes() == b"existing document"

    call["arguments"]["path"] = str(scope["output"] / "new.docx")
    assert worker_file_scope.call_denial(TOOL, call) is None
    assert worker_file_scope.connector_arguments(TOOL, call)["arguments"] == call["arguments"]


@pytest.mark.parametrize("html, named", [
    ('<p>Texto</p><img src="C:/private/photo.png">', "<img>"),
    ('<p>Texto</p><img src="data:image/png;base64,AAAA">', "<img>"),
    ("<script>alert(1)</script>", "<script>"),
    ("<style>p{color:red}</style><p>x</p>", "<style>"),
    ('<link rel="stylesheet" href="file:///C:/x.css"><p>x</p>', "<link>"),
    ('<iframe src="http://example.invalid"></iframe>', "<iframe>"),
    ('<object data="x"></object>', "<object>"),
    ("<svg><circle/></svg>", "<svg>"),
    ('<p style="color:red">x</p>', "<p style>"),
    ('<p class="title">x</p>', "<p class>"),
    ('<p onclick="x()">x</p>', "<p onclick>"),
    ('<a href="file:///C:/private.txt">x</a>', "<a href>"),
    ('<a href="javascript:alert(1)">x</a>', "<a href>"),
    ('<a href="//host/share">x</a>', "<a href>"),
    ('<a name="x">x</a>', "<a name>"),
    ('<td colspan="two">x</td>', "<td colspan>"),
    ("<!DOCTYPE html><p>x</p>", "<!DOCTYPE>"),
    ("<![CDATA[x]]><p>x</p>", "<![…]]>"),
    ("<?xml version='1.0'?><p>x</p>", "<?xml>"),
])
def test_markup_outside_structure_and_emphasis_is_refused_by_name(scope, html, named):
    message = worker_file_scope.call_denial(TOOL, importing(html=html))
    assert message and named in message and " / " in message and "tablas" in message


@pytest.mark.parametrize("arguments", [
    {}, {"html": ""}, {"html": "   "}, {"html": 3}, {"html": ["<p>x</p>"]},
    {"html": "<p>x</p>", "assets": {"logo": "AAAA"}}, {"html": "<p>x</p>", "path": "x.html"},
])
def test_html_import_takes_text_and_an_own_session_only(scope, arguments):
    assert worker_file_scope.call_denial(TOOL, importing(**arguments))


def test_tags_in_capitals_and_every_refusal_are_named_once(scope):
    assert not worker_file_scope.call_denial(TOOL, importing(html="<H1>Título</H1><P>Texto</P>"))
    message = worker_file_scope.call_denial(TOOL, importing(html="<img src=a><img src=b><script></script>"))
    assert message.count("<img>") == 2 and "<script>" in message


def test_import_is_refused_when_the_task_does_not_declare_it(scope, monkeypatch):
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure({
        "workspace": str(scope["workspace"]), "read_paths": [], "write_paths": [str(scope["output"])],
        "read_files": [], "production": {"space_id": "estudio", "task_id": 74, "order_id": 6, "agent": "w"},
        "apps": {"writer": ["wh_document_new"]},
    })
    assert worker_file_scope.call_denial(TOOL, importing(html=REPORT))


@pytest.mark.parametrize("html", [
    '<table><tr><td colspan="1" rowspan="1">a</td><td colspan="50" rowspan="50">b</td></tr></table>',
    '<ol start="0"><li>a</li></ol>', '<ol start="10000"><li>a</li></ol>', '<td colspan="007">x</td>',
])
def test_table_spans_and_list_start_inside_their_caps_are_accepted(scope, html):
    assert not worker_file_scope.call_denial(TOOL, importing(html=html))


@pytest.mark.parametrize("html, named", [
    ('<td colspan="51">x</td>', "<td colspan> (1-50)"),
    ('<th colspan="999999999">x</th>', "<th colspan> (1-50)"),
    ('<td rowspan="0">x</td>', "<td rowspan> (1-50)"),
    ('<td rowspan="51">x</td>', "<td rowspan> (1-50)"),
    ('<ol start="10001"><li>x</li></ol>', "<ol start> (0-10000)"),
    ('<ol start="' + "9" * 5000 + '"><li>x</li></ol>', "<ol start> (0-10000)"),
])
def test_table_spans_and_list_start_over_their_caps_are_refused_naming_the_limit(scope, html, named):
    message = worker_file_scope.call_denial(TOOL, importing(html=html))
    assert message and named in message and " / " in message and "rango" in message and "range" in message


def test_a_digit_that_is_not_a_number_is_refused_as_an_attribute_not_a_crash(scope):
    message = worker_file_scope.call_denial(TOOL, importing(html='<td colspan="²">x</td>'))
    assert message and "<td colspan>" in message


def test_the_html_size_is_capped_in_bytes_and_the_message_names_the_limit(scope):
    limit = 512 * 1024
    assert not worker_file_scope.call_denial(TOOL, importing(html="<p>" + "a" * (limit - 7) + "</p>"))
    over = worker_file_scope.call_denial(TOOL, importing(html="<p>" + "a" * (limit - 6) + "</p>"))
    assert over and "512 KB" in over and " / " in over and "límite" in over
    # Two-byte characters count for what they weigh, not for how many there are.
    assert worker_file_scope.call_denial(TOOL, importing(html="<p>" + "é" * (limit // 2) + "</p>"))
