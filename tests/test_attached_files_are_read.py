"""What reaches the model of the files a person attaches: text of any origin, sheets, and the name they gave it."""
from __future__ import annotations

from datetime import date

import pytest

from src import document_processor as dp
from src.markitdown_runtime import _extract_xlsx_native
from src.personal_docs import decode_text, read_text_file


@pytest.mark.parametrize("raw", ["Señal, acentuación y 12 €".encode("cp1252"), "Señal, acentuación y 12 €".encode("utf-8"),
                                 "Señal, acentuación y 12 €".encode("utf-8-sig"), "Señal, acentuación y 12 €".encode("utf-16")])
def test_a_text_keeps_its_accents_whoever_wrote_it(raw):
    assert decode_text(raw) == "Señal, acentuación y 12 €"


def test_a_broken_byte_does_not_change_the_alphabet_of_a_long_text():
    assert decode_text("Año y mañana ".encode() * 20 + b"\xf1" + "y más ñ".encode()).endswith("mañana y más ñ")


class Handler:
    """Just what `build_user_content` asks of the upload handler."""

    def __init__(self, **files):
        self.files = files

    def resolve_upload(self, fid, owner=None):
        return self.files.get(fid)

    def inside_base_dir(self, path):
        return True

    is_image_file = is_audio_file = staticmethod(lambda name, mime: False)

    def is_document_file(self, name, mime=None):
        return name.endswith((".txt", ".csv", ".xlsx"))


def told(tmp_path, name, raw):
    path = tmp_path / ("0" * 32 + (("." + name.rsplit(".", 1)[1]) if "." in name else ""))
    path.write_bytes(raw)
    return dp.build_user_content("Mira", ["a"], str(tmp_path), Handler(a={"path": str(path), "name": name, "mime": "application/octet-stream"}))


def test_a_file_is_told_with_its_own_name(tmp_path):
    said = told(tmp_path, "nóminas de enero.csv", "Año;Señal\n2026;ñ\n".encode("cp1252"))
    assert "=== File: nóminas de enero.csv ===" in said and "Año;Señal" in said


def test_text_with_another_extension_or_none_is_read_and_the_rest_is_named(tmp_path):
    assert "Cuerpo ñ" in told(tmp_path, "correo.eml", "Subject: Hola\n\nCuerpo ñ".encode())
    assert "algo" in told(tmp_path, "sin_extension", b"algo")
    assert told(tmp_path, "pieza.bin", b"\x00\x01\x02" * 30).endswith("[Attached non-text file: pieza.bin]")


def test_a_workbook_is_read_without_the_optional_converter(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Gastos"
    for row in (["Fecha", "Concepto", "Importe"], [date(2026, 1, 2), "Tornillos | tuercas", 12.5], [None, "Total", "=SUM(C2:C2)"]):
        sheet.append(row)
    book.create_sheet("Vacía")
    path = tmp_path / "x.xlsx"
    book.save(path)
    text = _extract_xlsx_native(str(path))
    assert text.splitlines()[0] == "## Gastos" and "| 2026-01-02 | Tornillos \\| tuercas | 12.5 |" in text and "=SUM(C2:C2)" in text and "Vacía" not in text
    path.write_bytes(b"PK\x03\x04no")
    assert _extract_xlsx_native(str(path)) is None


def test_the_reader_of_the_library_keeps_the_accents_too(tmp_path):
    path = tmp_path / "n.txt"
    path.write_bytes("Mañana".encode("cp1252"))
    assert read_text_file(str(path)) == "Mañana"


@pytest.mark.parametrize("title", ["Gastos año 2026 ñ", "Отчёт", "Informe 😀", "", "a\"b\r\nX: y"])
def test_a_download_is_called_as_its_sheet_in_any_alphabet(title):
    from urllib.parse import unquote
    from src.download_name import attachment
    head = attachment(title, "xlsx", "sheet")
    assert head.encode("latin-1") and "\n" not in head and "\r" not in head and head.count('"') == 2
    named = unquote(head.split("UTF-8''")[1])
    assert named.endswith(".xlsx") and (not title.isalpha() or named == title + ".xlsx") and named != ".xlsx"


def test_the_page_reads_the_accents_like_the_server():
    import shutil
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    if not shutil.which("node") or not (root / "node_modules/esbuild").is_dir():
        pytest.skip("Studio's tools are not installed")
    result = subprocess.run(["node", str(root / "studio/checks/file-text.check.mjs")], cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
