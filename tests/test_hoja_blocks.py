"""Hoja: results of several cells, filters by list, accepted values, merged cells, summaries and chart edits."""
import io

import pytest

from src import hoja, hoja_xlsx
from src import hoja_formula as H


@pytest.fixture
def wb():
    w = hoja.Workbook()
    w.new_tab("Data")
    return w


def run(w, *ops, view=None):
    return hoja.apply_ops(w, list(ops), view=view)


def val(w, a, tab="Data"):
    r, c = H.parse_addr(a)
    cell = w.tab(tab).at(r, c)
    return None if cell is None else cell.v.code if isinstance(cell.v, H.Err) else cell.v


def block(w, rng, tab="Data"):
    r0, c0, r1, c1 = H.parse_range(rng)
    return [[val(w, H.addr(r, c), tab) for c in range(c0, c1 + 1)] for r in range(r0, r1 + 1)]


SALES = [["City", "Amount", "Date", "State"], ["Lugo", 10, "2026-01-05", "open"], ["Vigo", 30, "2026-01-20", "done"],
         ["Lugo", 5, "2026-02-03", "done"], ["Oviedo", 8, "2026-04-10", "open"], ["Vigo", 2, "2026-02-14", "open"]]


@pytest.fixture
def sales(wb):
    run(wb, {"op": "set", "at": "A1", "values": SALES})
    return wb


# -- formulas ------------------------------------------------------------------------------
@pytest.mark.parametrize("formula,expected", [
    ("=SUM(OFFSET(B1,1,0,2,1))", 40), ("=SUM(DESREF(B1;1;0;2;1))", 40), ("=OFFSET(A1,2,0)", "Vigo"),
    ("=SUM({1,2;3,4})", 10), ("=SUMA({1\\\\2;3\\\\4,5})", 10.5), ("=IRR({-100;60;60})", 0.13066238629181),
    ("=SUMPRODUCT((LEN(A2:A6)>4)*B2:B6)", 8), ("=SUM(IF(B2:B6>5,B2:B6,0))", 48), ("=SUM(COUNTIF(A2:A6,UNIQUE(A2:A6)))", 5),
    ("=TEXTJOIN(\"+\",TRUE,SORT(UNIQUE(A2:A6)))", "Lugo+Oviedo+Vigo"), ("=INDEX(SORT(B2:B6,1,-1),1)", 30),
    ("=SUM(IFERROR(B1:B6,0))", 55), ("=SUM(TAKE(B2:B6,-2))", 10), ("=COUNT(TOCOL(A1:B6))", 5), ("=SUM(--ISNUMBER(SEARCH(\"o\",A2:A6)))", 5),
    ("=XLOOKUP(\"Oviedo\",A2:A6,B2:B6)", 8), ("=ROWS(FILTER(A2:B6,B2:B6>100,\"none\"))", 1),
])
def test_values(sales, formula, expected):
    run(sales, {"op": "set", "at": "H1", "values": [[formula.replace("\\\\", "\\")]]})
    got = val(sales, "H1")
    assert got == pytest.approx(expected) if isinstance(expected, float) else got == expected


def test_a_formula_fills_the_cells_it_needs_and_follows_its_data(sales):
    run(sales, {"op": "set", "at": "F1", "values": [["=FILTER(A2:B6,D2:D6=\"open\")"]]}, {"op": "set", "at": "I1", "values": [["=SUM(G1:G9)"], ["=G2*10"], ["=COUNTA(F1#)"]]})
    assert block(sales, "F1:G3") == [["Lugo", 10], ["Oviedo", 8], ["Vigo", 2]]
    assert block(sales, "I1:I3") == [[20], [80], [6]]
    run(sales, {"op": "set", "at": "D3", "values": [["open"]]})
    assert block(sales, "F1:G5") == [["Lugo", 10], ["Vigo", 30], ["Oviedo", 8], ["Vigo", 2], [None, None]]
    assert block(sales, "I1:I3") == [[50], [300], [8]]
    run(sales, {"op": "set", "at": "D2", "values": [["done"], ["done"]]})
    assert block(sales, "F1:G4") == [["Oviedo", 8], ["Vigo", 2], [None, None], [None, None]]
    assert block(sales, "I1:I3") == [[10], [20], [4]]


def test_nothing_of_the_person_is_written_over(sales):
    run(sales, {"op": "set", "at": "F3", "values": [["mine"]]}, {"op": "set", "at": "F1", "values": [["=SORT(A2:A6)"]]})
    assert block(sales, "F1:F4") == [["#SPILL!"], [None], ["mine"], [None]]
    run(sales, {"op": "clear", "range": "F3"})
    assert block(sales, "F1:F5") == [["Lugo"], ["Lugo"], ["Oviedo"], ["Vigo"], ["Vigo"]]
    run(sales, {"op": "set", "at": "F2", "values": [["note"]]})
    assert block(sales, "F1:F3") == [["#SPILL!"], ["note"], [None]]
    run(sales, {"op": "clear", "range": "F1"})
    assert block(sales, "F1:F3") == [[None], ["note"], [None]] and sales.tab("Data").max_c == 6


def test_a_loop_between_two_blocks_ends(wb):
    run(wb, {"op": "set", "at": "A1", "values": [["=SEQUENCE(COUNT(C1:C50)+1)", None, "=SEQUENCE(COUNT(A1:A50)+1)"]]})
    assert val(wb, "A1") in (1, "#CIRC!", "#SPILL!")


def test_blocks_survive_undo_reload_and_inserted_rows(sales):
    run(sales, {"op": "set", "at": "F1", "values": [["=UNIQUE(A2:A6)"]]}, {"op": "set", "at": "H1", "values": [["=F2"]]})
    again = hoja.load_model(hoja.dump_model(sales))
    assert block(again, "F1:F3") == [["Lugo"], ["Vigo"], ["Oviedo"]] and val(again, "H1") == "Vigo"
    run(sales, {"op": "insert_rows", "at": 1})
    assert block(sales, "F1:F4") == [[None], ["Lugo"], ["Vigo"], ["Oviedo"]] and val(sales, "H2") == "Vigo"


def test_the_window_says_where_a_value_comes_from(sales):
    run(sales, {"op": "set", "at": "F1", "values": [["=UNIQUE(A2:A6)"]]})
    rows = {(row[0], row[1]): row for row in hoja.window(sales, sales.tab("Data"), 1, 1, 10, 10)["cells"]}
    assert rows[(1, 6)][4] == "=UNIQUE(A2:A6)" and len(rows[(1, 6)]) == 7
    assert rows[(2, 6)][2:5] == ["Vigo", "Vigo", None] and rows[(2, 6)][7:] == ["F1", "=UNIQUE(A2:A6)"]


# -- filters -------------------------------------------------------------------------------
def test_filters_by_list_add_up_across_columns(sales):
    tab = sales.tab("Data")
    run(sales, {"op": "filter", "range": "A1:D6", "column": "City", "values": ["lugo", "Vigo"]})
    assert tab.hidden == {5}
    run(sales, {"op": "filter", "column": "State", "where": "done"})
    assert tab.hidden == {2, 5, 6}
    listed = hoja.column_values(sales, tab, 1)
    assert [(v["shown"], v["count"], v["on"]) for v in listed["values"]] == [("Lugo", 1, True), ("Vigo", 1, True)]
    assert [(v["shown"], v["count"], v["on"]) for v in hoja.column_values(sales, tab, 4)["values"]] == [("done", 2, True), ("open", 2, False)]
    run(sales, {"op": "insert_cols", "at": "A"})
    assert [f["col"] for f in tab.filter["by"]] == [2, 5] and tab.hidden == {2, 5, 6}
    run(sales, {"op": "filter", "clear": True, "column": "State"})
    assert tab.hidden == {5}
    run(sales, {"op": "filter", "clear": True})
    assert tab.filter is None and not tab.hidden


def test_a_filter_saved_before_there_could_be_several_still_works(sales):
    tab = sales.tab("Data")
    tab.filter = {"range": "A1:D6", "rg": [1, 1, 6, 4], "col": 1, "values": ["Lugo"], "where": None}
    hoja.apply_filter(tab)
    assert tab.hidden == {3, 5, 6}
    run(sales, {"op": "filter", "column": "State", "values": ["open"]})
    assert tab.hidden == {3, 4, 5, 6}


# -- accepted values -----------------------------------------------------------------------
def test_a_range_takes_only_its_list(sales):
    run(sales, {"op": "add_tab", "name": "Lists"}, {"op": "set", "tab": "Lists", "at": "A1", "values": [["open"], ["done"]]},
        {"op": "validate", "tab": "Data", "range": "D2:D100", "source": "Lists!A1:A10"})
    with pytest.raises(hoja.SheetError) as exc:
        run(sales, {"op": "set", "tab": "Data", "at": "D2", "values": [["late"], ["open"]]})
    assert "one of open, done" in exc.value.message and block(sales, "D2:D3") == [["open"], ["done"]]
    run(sales, {"op": "set", "tab": "Lists", "at": "A3", "values": [["late"]]}, {"op": "set", "tab": "Data", "at": "D2", "values": [["late"]]})
    assert val(sales, "D2") == "late"
    assert hoja.tab_meta(sales, sales.tab("Data"))["dv"][0]["options"] == ["open", "done", "late"]


@pytest.mark.parametrize("rule,good,bad", [
    ({"type": "number", "min": 0, "max": 10}, 3.5, 11), ({"type": "integer", "min": 1}, 4, 4.5), ({"type": "date", "min": "2026-01-01"}, "2026-03-01", "2025-12-31"),
    ({"type": "text", "max": 3}, "abc", "abcd"), ({"type": "formula", "formula": "=COUNTIF(F$1:F$9,F1)=1"}, "new", "old"),
])
def test_other_kinds(wb, rule, good, bad):
    run(wb, {"op": "set", "at": "F9", "values": [["old"]]}, {"op": "validate", "range": "F1:F5", **rule})
    run(wb, {"op": "set", "at": "F2", "values": [[good]]})
    with pytest.raises(hoja.SheetError):
        run(wb, {"op": "set", "at": "F3", "values": [[bad]]})
    run(wb, {"op": "validate", "range": "F1:F5", "strict": False, **rule}, {"op": "set", "at": "F3", "values": [[bad]]})
    marks = {row[0]: (row[6] or {}).get("bad") for row in hoja.window(wb, wb.tab("Data"), 1, 6, 5, 6)["cells"]}
    assert marks[3] == 1 and marks[2] is None


# -- merged cells --------------------------------------------------------------------------
def test_merge_keeps_the_first_value_and_moves_with_the_sheet(wb):
    tab = wb.tab("Data")
    res, _ = run(wb, {"op": "set", "at": "A1", "values": [[None, "Title", "x"], [1, 2, 3]]}, {"op": "merge", "range": "A1:C1"})
    assert block(wb, "A1:C1") == [["Title", None, None]] and tab.merges == [[1, 1, 1, 3]] and "1 other" in res[1]
    run(wb, {"op": "insert_cols", "at": "B"})
    assert tab.merges == [[1, 1, 1, 4]]
    with pytest.raises(hoja.SheetError):
        run(wb, {"op": "merge", "range": "B1:B2"})
    run(wb, {"op": "unmerge", "range": "A1"})
    assert tab.merges == []


# -- summaries -----------------------------------------------------------------------------
def test_a_summary_follows_its_data(sales):
    run(sales, {"op": "pivot", "source": "Data!A1:D6", "rows": ["City"], "cols": [{"field": "Date", "by": "month"}], "values": [{"field": "Amount", "agg": "sum"}], "to": "By city"})
    assert block(sales, "A1:E5", "By city") == [["City", "2026-01", "2026-02", "2026-04", "Total"], ["Lugo", 10, 5, None, 15], ["Oviedo", None, None, 8, 8],
                                                ["Vigo", 30, 2, None, 32], ["Total", 40, 7, 8, 55]]
    run(sales, {"op": "add_tab", "name": "Note"}, {"op": "set", "tab": "Note", "at": "A1", "values": [["='By city'!E5"]]})
    run(sales, {"op": "set", "tab": "Data", "at": "A7", "values": [["Vigo", 100, "2026-04-11", "open"]]})
    assert block(sales, "A4:E5", "By city") == [["Vigo", 30, 2, 100, 132], ["Total", 40, 7, 108, 155]] and val(sales, "A1", "Note") == 155
    run(sales, {"op": "delete_rows", "tab": "Data", "at": 5})
    assert [r[0] for r in block(sales, "A1:A5", "By city")] == ["City", "Lugo", "Vigo", "Total", None]
    again = hoja.load_model(hoja.dump_model(sales))
    run(again, {"op": "set", "tab": "Data", "at": "B2", "values": [[11]]})
    assert val(again, "E2", "By city") == 16


def test_a_summary_with_several_values_and_a_condition(sales):
    run(sales, {"op": "pivot", "range": "A1:D6", "rows": ["State"], "values": [{"field": "Amount", "agg": "sum"}, {"field": "City", "agg": "distinct", "name": "Cities"}],
                "where": [{"column": "Amount", "is": ">2"}], "to": "S"})
    assert block(sales, "A1:C4", "S") == [["State", "Amount (sum)", "Cities (distinct)"], ["done", 35, 2], ["open", 18, 2], ["Total", 53, 3]]
    with pytest.raises(hoja.SheetError):
        run(sales, {"op": "pivot", "source": "Data!A1:D6", "rows": ["Nope"], "to": "T"})


# -- charts and files ----------------------------------------------------------------------
def test_a_chart_is_moved_resized_and_renamed_in_place(sales):
    run(sales, {"op": "chart", "type": "bar", "range": "A1:B6", "title": "Sales", "id": "c1"})
    run(sales, {"op": "chart", "id": "c1", "at": "G9", "w": 700, "title": "Amount", "y_title": "euros", "legend": False, "type": "line"})
    chart = hoja.tab_meta(sales, sales.tab("Data"))["charts"][0]
    assert (chart["at"], chart["w"], chart["h"], chart["title"], chart["y_title"], chart["legend"], chart["type"]) == ("G9", 700, 320, "Amount", "euros", False, "line")
    assert chart["series"][0]["values"] == [10, 30, 5, 8, 2]


def test_the_file_carries_it_all_and_brings_it_back(sales):
    import openpyxl
    run(sales, {"op": "set", "at": "F1", "values": [["=SORT(UNIQUE(A2:A6))"]]}, {"op": "set", "at": "H1", "values": [["=COUNTA(F1#)"]]},
        {"op": "validate", "range": "D2:D50", "values": ["open", "done"]}, {"op": "validate", "range": "B2:B50", "type": "number", "min": 0},
        {"op": "set", "at": "A9", "values": [["Wide"]]}, {"op": "merge", "range": "A9:C9"}, {"op": "filter", "range": "A1:D6", "column": "City", "values": ["Lugo"]},
        {"op": "pivot", "source": "Data!A1:D6", "rows": ["City"], "values": [{"field": "Amount"}], "to": "P"})
    data = hoja_xlsx.export_bytes(sales)
    book = openpyxl.load_workbook(io.BytesIO(data))
    ws = book["Data"]
    assert [str(m) for m in ws.merged_cells.ranges] == ["A9:C9"] and len(ws.data_validations.dataValidation) == 2 and book["P"]["B2"].value == 15
    back = hoja_xlsx.import_bytes(data)
    tab = back.tab("Data")
    assert block(back, "F1:F4") == [["Lugo"], ["Oviedo"], ["Vigo"], [None]] and val(back, "H1") == 3
    assert tab.merges == [[9, 1, 9, 3]] and sorted(r["type"] for r in tab.dv) == ["list", "number"]
    assert next(r for r in tab.dv if r["type"] == "list")["values"] == ["open", "done"]
