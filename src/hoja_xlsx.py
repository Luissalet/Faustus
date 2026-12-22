"""src/hoja_xlsx.py -- Hoja <-> .xlsx. The workbook is written with XlsxWriter (BSD) so every formula carries its computed value
(readers that do not recalculate, such as pandas or a preview, still see numbers) and read with openpyxl (MIT).

Written: values, formulas (English names; newer functions get their ``_xlfn.`` prefix), bold / italic / colour / fill /
alignment / wrap / border / number formats, column widths, row heights, hidden rows, frozen panes, the filter range,
conditional formats, accepted values, merged cells and charts; formulas that fill several cells are written as such. Read:
values, formulas, the same styles, widths, heights, frozen panes, merged cells, accepted values and the filter's lists. Not
read: charts, comments, images (they are left out, never an error).
"""
from __future__ import annotations

import datetime as _dt
import io
import re
from typing import Any, Dict, List, Optional, Tuple

from src import hoja
from src import hoja_format as F
from src import hoja_formula as H


def _sheet_ref(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def _abs(ref: str, tabname: str) -> str:
    sheet, body = hoja._split_sheet(ref)
    pr = H.parse_range(body)
    if not pr:
        return "=" + _sheet_ref(sheet or tabname) + "!A1"
    r0, c0, r1, c1 = pr
    a = f"${H.col_letters(c0)}${r0}"
    return "=" + _sheet_ref(sheet or tabname) + "!" + (a if (r0, c0) == (r1, c1) else f"{a}:${H.col_letters(c1)}${r1}")


def _file_formula(cell: hoja.Cell) -> str:
    """The formula as a file spells it: ``D1#`` is ``ANCHORARRAY(D1)`` there."""
    def spell(node):
        if node[0] == "call":
            return ("call", "ANCHORARRAY ", [spell(a) for a in node[2]]) if node[1] == "ANCHORARRAY" else ("call", node[1], [spell(a) for a in node[2]])
        if node[0] == "bin":
            return ("bin", node[1], spell(node[2]), spell(node[3]))
        if node[0] == "un":
            return ("un", node[1], spell(node[2]))
        return ("pct", spell(node[1])) if node[0] == "pct" else node
    return ("=" + H.unparse(spell(cell.ast))).replace("ANCHORARRAY (", "ANCHORARRAY(") if "#" in cell.raw else cell.raw


def _validation(rule: Dict[str, Any], tabname: str) -> Optional[Dict[str, Any]]:
    kind = rule["type"]
    out: Dict[str, Any] = {"validate": {"list": "list", "number": "decimal", "integer": "integer", "date": "date", "text": "length", "formula": "custom"}[kind],
                           "error_type": "stop" if rule.get("strict", True) else "information"}
    if rule.get("message"):
        out["error_message"] = str(rule["message"])[:255]
    if kind == "list":
        if rule.get("source"):
            out["source"] = _abs(rule["source"], tabname)
            return out
        out["source"] = [v if isinstance(v, str) else hoja.to_text(v) for v in rule.get("values") or []]
        return out if out["source"] and len(",".join(out["source"])) <= 255 and not any("," in v for v in out["source"]) else None
    if kind == "formula":
        return {**out, "value": rule["formula"]}
    lo, hi = rule.get("min"), rule.get("max")
    spell = (lambda n: "=" + F.general(n)) if kind == "date" else (lambda n: int(n) if kind in ("integer", "text") else n)
    if lo is not None and hi is not None:
        return {**out, "criteria": "between", "minimum": spell(lo), "maximum": spell(hi)}
    if hi is not None:
        return {**out, "criteria": "<=", "value": spell(hi)}
    return {**out, "criteria": ">=", "value": spell(lo if lo is not None else 0 if kind in ("date", "text") else -1_000_000_000)}


def export_bytes(wb: hoja.Workbook, meta: Optional[Dict[str, Any]] = None) -> bytes:
    import xlsxwriter
    buf = io.BytesIO()
    book = xlsxwriter.Workbook(buf, {"in_memory": True, "strings_to_numbers": False, "strings_to_formulas": False,
                                     "strings_to_urls": False, "nan_inf_to_errors": True, "use_future_functions": True})
    if meta:
        book.set_properties({"title": str(meta.get("title") or ""), "comments": "Made with Faustus Hoja"})
    fmts: Dict[Tuple[int, str], Any] = {}

    def fmt(sid: int, nf_extra: str = ""):
        key = (sid, nf_extra)
        if key in fmts:
            return fmts[key]
        st = hoja.style_of(wb, sid)
        props: Dict[str, Any] = {}
        if st.get("b"):
            props["bold"] = True
        if st.get("i"):
            props["italic"] = True
        if st.get("c"):
            props["font_color"] = st["c"]
        if st.get("bg"):
            props["bg_color"] = st["bg"]
        if st.get("al"):
            props["align"] = {"l": "left", "c": "center", "r": "right"}[st["al"]]
        if st.get("wrap"):
            props["text_wrap"] = True
        if st.get("bd"):
            props["border"] = 1
        nf = st.get("nf") or nf_extra
        if nf and nf != "General":
            props["num_format"] = nf
        fmts[key] = book.add_format(props) if props else None
        return fmts[key]

    for tab in wb.tabs:
        ws = book.add_worksheet(tab.name[:31])
        for c, w in tab.cols.items():
            ws.set_column(c - 1, c - 1, max(2.0, (w - 5) / 7.0))
        for r, h in tab.rows.items():
            ws.set_row(r - 1, h * 0.75, None, {"hidden": r in tab.hidden})
        for r in tab.hidden:
            if r not in tab.rows:
                ws.set_row(r - 1, None, None, {"hidden": True})
        if tab.freeze["rows"] or tab.freeze["cols"]:
            ws.freeze_panes(tab.freeze["rows"], tab.freeze["cols"])
        for r0, c0, r1, c1 in tab.merges:
            first = tab.cells.get((r0, c0))
            ws.merge_range(r0 - 1, c0 - 1, r1 - 1, c1 - 1, "", fmt(first.sid if first is not None else 0) or book.add_format())
        filled = {}
        for (r, c), (rows, cols) in tab.spans.items():
            cell = tab.cells[(r, c)]
            v = cell.v.code if isinstance(cell.v, H.Err) else cell.v
            ws.write_dynamic_array_formula(r - 1, c - 1, r + rows - 2, c + cols - 2, _file_formula(cell), fmt(cell.sid), v)
            filled.update({k: tab.at(*k) for k in ((i, j) for i in range(r, r + rows) for j in range(c, c + cols)) if k != (r, c)})
        for (r, c), cell in filled.items():
            v = cell.v.code if isinstance(cell.v, H.Err) else cell.v
            if v is None:
                ws.write_blank(r - 1, c - 1, None, fmt(cell.sid))
            elif isinstance(v, bool):
                ws.write_boolean(r - 1, c - 1, v, fmt(cell.sid))
            elif isinstance(v, (int, float)):
                ws.write_number(r - 1, c - 1, v, fmt(cell.sid))
            else:
                ws.write_string(r - 1, c - 1, str(v), fmt(cell.sid))
        for rule in tab.dv:
            opt = _validation(rule, tab.name)
            if opt:
                r0, c0, r1, c1 = rule["rg"]
                ws.data_validation(r0 - 1, c0 - 1, r1 - 1, c1 - 1, opt)
        for (r, c) in sorted(tab.cells):
            cell = tab.cells[(r, c)]
            if (r, c) in filled or (r, c) in tab.spans:
                continue
            extra = hoja.cell_format(wb, cell) if not hoja.style_of(wb, cell.sid).get("nf") else ""
            f = fmt(cell.sid, extra)
            if cell.ast is not None:
                v = cell.v
                val = v.code if isinstance(v, H.Err) else (v if v is not None else 0)
                if H.works_on_many(cell.ast):
                    ws.write_dynamic_array_formula(r - 1, c - 1, r - 1, c - 1, _file_formula(cell), f, val)
                else:
                    ws.write_formula(r - 1, c - 1, _file_formula(cell), f, val)
            elif cell.raw is None:
                ws.write_blank(r - 1, c - 1, None, f)
            elif isinstance(cell.raw, bool):
                ws.write_boolean(r - 1, c - 1, cell.raw, f)
            elif isinstance(cell.raw, (int, float)):
                ws.write_number(r - 1, c - 1, cell.raw, f)
            else:
                ws.write_string(r - 1, c - 1, str(cell.raw), f)
        if tab.filter and tab.filter.get("rg"):
            r0, c0, r1, c1 = tab.filter["rg"]
            ws.autofilter(r0 - 1, c0 - 1, r1 - 1, c1 - 1)
            for cond in hoja._filters(tab.filter):
                if cond.get("values") is not None and c0 <= cond["col"] <= c1:
                    shown = sorted({hoja._display_text(wb, tab, r, cond["col"]) or "blanks" for r in range(r0 + 1, min(r1, max(tab.max_r, r0)) + 1)
                                    if (x := tab.at(r, cond["col"])) is not None and hoja.filter_key(x.v) in {hoja.filter_key(v) for v in cond["values"]}})
                    ws.filter_column_list(cond["col"] - 1, shown or ["blanks"])
        for rule in tab.cf:
            r0, c0, r1, c1 = rule["rg"]
            k = rule["rule"]
            props = {k2: v for k2, v in (("bg_color", rule.get("bg")), ("font_color", rule.get("c")), ("bold", bool(rule.get("b")) or None)) if v}
            f = book.add_format(props) if props else None
            opt: Dict[str, Any] = {}
            crit = {"gt": ">", "lt": "<", "gte": ">=", "lte": "<=", "eq": "==", "neq": "!="}
            if k in crit:
                opt = {"type": "cell", "criteria": crit[k], "value": rule.get("value"), "format": f}
            elif k == "between":
                opt = {"type": "cell", "criteria": "between", "minimum": rule.get("value"), "maximum": rule.get("value2"), "format": f}
            elif k == "contains":
                opt = {"type": "text", "criteria": "containing", "value": str(rule.get("value", "")), "format": f}
            elif k in ("blank", "notblank"):
                opt = {"type": "blanks" if k == "blank" else "no_blanks", "format": f}
            elif k in ("top", "bottom"):
                opt = {"type": k, "value": int(rule.get("value") or 1), "format": f}
            elif k == "duplicate":
                opt = {"type": "duplicate", "format": f}
            elif k == "scale":
                cols = rule.get("scale") or ["#f8696b", "#63be7b"]
                opt = ({"type": "3_color_scale", "min_color": cols[0], "mid_color": cols[1], "max_color": cols[2]} if len(cols) == 3
                       else {"type": "2_color_scale", "min_color": cols[0], "max_color": cols[1]})
            elif k == "formula":
                opt = {"type": "formula", "criteria": str(rule.get("value")), "format": f}
            if opt:
                try:
                    ws.conditional_format(r0 - 1, c0 - 1, min(r1, max(tab.max_r, r0)) - 1, min(c1, max(tab.max_c, c0)) - 1, opt)
                except Exception:  # noqa: BLE001
                    pass
        for chart in tab.charts:
            kind = {"bar": "column", "line": "line", "pie": "pie", "scatter": "scatter", "area": "area"}[chart["type"]]
            ch = book.add_chart({"type": kind})
            src_name = chart.get("tab") or tab.name
            for s in chart.get("series", []):
                spec = {"name": s.get("name"), "values": _abs(s["ref"], src_name)}
                if chart.get("x"):
                    spec["categories"] = _abs(chart["x"], src_name)
                ch.add_series(spec)
            if chart.get("title"):
                ch.set_title({"name": chart["title"]})
            for title, setter in ((chart.get("x_title"), ch.set_x_axis), (chart.get("y_title"), ch.set_y_axis)):
                if title and kind != "pie":
                    setter({"name": title})
            if not chart.get("legend", True):
                ch.set_legend({"none": True})
            ch.set_size({"width": int(chart.get("w", 520)), "height": int(chart.get("h", 320))})
            a = H.parse_addr(chart.get("at") or "A1") or (1, 1)
            ws.insert_chart(a[0] - 1, a[1] - 1, ch)
    book.close()
    return buf.getvalue()


def _rgb(color: Any) -> Optional[str]:
    try:
        if color is None or getattr(color, "type", "rgb") != "rgb":
            return None
        v = str(color.rgb)
        if re.fullmatch(r"[0-9A-Fa-f]{8}", v):
            v = v[2:]
        return "#" + v.lower() if re.fullmatch(r"[0-9A-Fa-f]{6}", v) else None
    except Exception:  # noqa: BLE001
        return None


def _read_validation(dv: Any) -> List[Dict[str, Any]]:
    """The rules of one validation of the file, one per range; [] for the kinds Hoja has no equal for."""
    kind = {"list": "list", "decimal": "number", "whole": "integer", "date": "date", "textLength": "text", "custom": "formula"}.get(str(dv.type))
    if kind is None:
        return []
    rule: Dict[str, Any] = {"type": kind, "strict": (dv.errorStyle or "stop") == "stop" and dv.showErrorMessage is not False}
    if dv.error:
        rule["message"] = str(dv.error)[:200]
    first, second = str(dv.formula1 or ""), str(dv.formula2 or "")
    if kind == "list":
        if first.startswith('"'):
            rule["values"] = [v.strip() for v in first.strip('"').split(",") if v.strip()]
        else:
            sheet, body = hoja._split_sheet(first.lstrip("="))
            pr = H.parse_range(body)
            if not pr:
                return []
            rule["source"] = (H._sheet_text(sheet) + "!" if sheet else "") + H.range_text(*pr)
    elif kind == "formula":
        try:
            rule["formula"] = H.canonical(re.sub(r"_xlfn\.|_xlws\.", "", first))
        except H.FormulaSyntax:
            return []
    else:
        try:
            lo, hi = float(first) if first else None, float(second) if second else None
        except ValueError:
            return []
        op, step = dv.operator or "between", 1 if kind in ("integer", "text") else 0
        given = {"between": (lo, hi), "greaterThanOrEqual": (lo, None), "greaterThan": (None if lo is None else lo + step, None),
                 "lessThanOrEqual": (None, lo), "lessThan": (None, None if lo is None else lo - step), "equal": (lo, lo)}.get(op)
        if given is None:
            return []
        rule.update({k: int(v) if v.is_integer() else v for k, v in zip(("min", "max"), given) if v is not None and abs(v) < 1e9})
    out = []
    for area in str(dv.sqref).split():
        pr = H.parse_range(area)
        if pr:
            out.append({"id": hoja.new_id()[:8], "range": H.range_text(*pr), "rg": list(pr), **rule})
    return out


def import_bytes(data: bytes) -> hoja.Workbook:
    import openpyxl
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    except Exception as exc:  # noqa: BLE001
        raise hoja.SheetError("bad_args", f"that is not a readable .xlsx file ({type(exc).__name__})") from None
    wb = hoja.Workbook()
    budget = hoja.MAX_CELLS
    for ws in book.worksheets[: hoja.MAX_TABS]:
        tab = wb.new_tab(hoja._unique_name(wb, ws.title))
        filled: set = set()          # what a formula of several cells left written in the others: it comes back by itself
        for row in ws.iter_rows():
            for cell in row:
                if (cell.row, cell.column) in filled:
                    continue
                if cell.value is None and not (cell.has_style and cell.fill is not None and cell.fill.fill_type):
                    continue
                if budget <= 0:
                    break
                v = cell.value
                nf = cell.number_format if cell.number_format and cell.number_format != "General" else None
                if isinstance(v, _dt.datetime):
                    v = F.serial_from_datetime(v)
                    nf = nf or "yyyy-mm-dd hh:mm"
                    v = int(v) if float(v).is_integer() else v
                elif isinstance(v, _dt.date):
                    v = F.serial_from_date(v)
                    nf = nf or "yyyy-mm-dd"
                elif isinstance(v, _dt.time):
                    v = (v.hour * 3600 + v.minute * 60 + v.second) / 86400.0
                    nf = nf or "hh:mm:ss"
                style: Dict[str, Any] = {}
                if cell.font is not None:
                    if cell.font.b:
                        style["b"] = 1
                    if cell.font.i:
                        style["i"] = 1
                    col = _rgb(cell.font.color)
                    if col and col not in ("#000000",):
                        style["c"] = col
                if cell.fill is not None and cell.fill.fill_type == "solid":
                    bg = _rgb(cell.fill.fgColor)
                    if bg and bg != "#000000":
                        style["bg"] = bg
                if cell.alignment is not None:
                    if cell.alignment.horizontal in ("left", "center", "right"):
                        style["al"] = cell.alignment.horizontal[0]
                    if cell.alignment.wrap_text:
                        style["wrap"] = 1
                if nf:
                    style["nf"] = nf
                sid = wb.style_id(style) if style else 0
                if not isinstance(v, (str, int, float, bool, type(None))) and hasattr(v, "text"):
                    area = H.parse_range(str(getattr(v, "ref", "") or ""))
                    if area and (area[2] - area[0] + 1) * (area[3] - area[1] + 1) <= H.MAX_SPILL:
                        filled |= {(r, c) for r in range(area[0], area[2] + 1) for c in range(area[1], area[3] + 1)} - {(cell.row, cell.column)}
                    v = v.text if str(v.text).startswith("=") else "=" + str(v.text)       # array / dynamic formulas
                elif not isinstance(v, (str, int, float, bool, type(None))):
                    v = str(v)
                if isinstance(v, str) and v.startswith("="):
                    v = re.sub(r"_xlfn\.|_xlws\.", "", v)
                    try:
                        c = hoja.make_cell(wb, tab, cell.row, cell.column, v, parse=False, sid=sid)
                    except hoja.SheetError:
                        c = hoja.Cell("'" + v, sid)
                        c.raw = c.v = v
                elif v is None:
                    c = hoja.Cell(None, sid)
                else:
                    if isinstance(v, str) and v.startswith("'"):
                        v = "'" + v
                    c = hoja.Cell(v, sid)
                hoja.put(wb, tab, cell.row, cell.column, c)
                budget -= 1
        for letter, dim in ws.column_dimensions.items():
            if dim.width and not dim.hidden:
                lo, hi = (dim.min or H.col_number(letter)), (dim.max or H.col_number(letter))
                for c in range(lo, min(hi, lo + 200) + 1):
                    tab.cols[c] = int(dim.width * 7 + 5)
        for r, dim in ws.row_dimensions.items():
            if dim.height:
                tab.rows[int(r)] = int(dim.height / 0.75)
            if dim.hidden:
                tab.hidden.add(int(r))
        tab.merges = [[m.min_row, m.min_col, m.max_row, m.max_col] for m in ws.merged_cells.ranges]
        for dv in getattr(ws.data_validations, "dataValidation", None) or []:
            tab.dv += _read_validation(dv)
        flt = ws.auto_filter
        rg = H.parse_range(str(flt.ref)) if flt is not None and flt.ref else None
        if rg:
            by = [{"col": rg[1] + int(fc.colId), "values": [str(x) for x in fc.filters.filter] + ([""] if fc.filters.blank else []), "where": None}
                  for fc in flt.filterColumn if fc.filters is not None]
            tab.filter = hoja._filter_of(rg, by) if by else None
        fp = ws.freeze_panes
        if fp:
            rc = H.parse_addr(str(fp))
            if rc:
                tab.freeze = {"rows": rc[0] - 1, "cols": rc[1] - 1}
        hoja.fix_bounds(tab)
        tab.recompute_bounds()
    if not wb.tabs:
        wb.new_tab("Sheet1")
    wb.reindex_names()
    wb.rebuild_graph()
    hoja.recalc(wb, everything=True)
    for tab in wb.tabs:
        if tab.filter:
            hoja.apply_filter(tab)
    return wb
