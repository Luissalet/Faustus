"""Deterministic, read-only measurements of workspace text."""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import regex

from src.worker_app_scope import check_argument_keys

_MAX_BYTES = 4 * 1024 * 1024
_REGEX_SECONDS = 0.5
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MARKS = ".sFExX"
_PROGRESS = re.compile(r"(?:\S+\.py[ \t]+)?([.sFExX]+)(?:[ \t]+\[\s*\d{1,3}%\])?")
_SUMMARY = re.compile(
    r"(?:no tests ran|\d+ (?:passed|failed|skipped|errors?|deselected|xfailed|xpassed|warnings?)"
    r"(?:, [^=]+)?) in \d+(?:\.\d+)?s(?: \([^=]+\))?"
)


def _read_text(raw_path: str) -> str:
    from src.tool_execution import _resolve_tool_path

    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError('Use a local file in "path" or "path_b". / Indica un fichero local en "path" o "path_b".')
    path = Path(_resolve_tool_path(raw_path))
    try:
        if not path.is_file():
            raise ValueError("Use an existing regular file. / Indica un fichero ordinario que exista.")
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError("Could not read the file. / No se pudo leer el fichero.") from exc
    if len(data) > _MAX_BYTES:
        raise ValueError("Use a text file up to 4 MiB. / Usa un fichero de texto de hasta 4 MiB.")
    if b"\0" in data:
        raise ValueError("Expected UTF-8 text. / Se esperaba texto en UTF-8.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Expected UTF-8 text. / Se esperaba texto en UTF-8.") from exc


def _pattern(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 512:
        raise ValueError("Use a pattern of 1 to 512 characters. / Usa un patrón de 1 a 512 caracteres.")
    try:
        return regex.compile(value)
    except (regex.error, RecursionError) as exc:
        raise ValueError("Invalid regular expression. / Expresión regular no válida.") from exc


def _matches(pattern, text, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return pattern.finditer(text, timeout=remaining)


def _page(rows, offset, limit):
    end = offset + limit
    return {"items": rows[offset:end], "next_offset": end if end < len(rows) else None}


def _count(text, fields, offset, limit):
    lines = text.splitlines()
    result = {"line_count": len(lines)}
    if "character" in fields:
        char = fields["character"]
        if not isinstance(char, str) or len(char) != 1 or char.splitlines() != [char]:
            raise ValueError('Use one non-newline character in "character". / Indica un carácter distinto del salto de línea en "character".')
        counts = (line.count(char) for line in lines)
    elif "pattern" in fields:
        pattern = _pattern(fields["pattern"])
        deadline = time.monotonic() + _REGEX_SECONDS
        counts = (sum(1 for _ in _matches(pattern, line, deadline)) for line in lines)
    else:
        return result
    rows, total = [], 0
    end = offset + limit
    for index, count in enumerate(counts):
        total += count
        if offset <= index < end:
            rows.append({"line": index + 1, "count": count})
    return {**result, "total": total, "lines": rows, "next_offset": end if end < len(lines) else None}


def _pytest(text, offset, limit):
    lines = text.splitlines()
    totals = dict.fromkeys(_MARKS, 0)
    rows, summary, progress_lines = [], None, 0
    end = offset + limit
    for number, raw in enumerate(lines, 1):
        line = _ANSI.sub("", raw).strip()
        if match := _PROGRESS.fullmatch(line):
            marks = match[1]
            counts = {mark: marks.count(mark) for mark in _MARKS}
            for mark, count in counts.items():
                totals[mark] += count
            if offset <= progress_lines < end:
                rows.append({"line": number, "counts": counts})
            progress_lines += 1
        elif _SUMMARY.fullmatch(line.strip("= ")):
            summary = {"line": number, "text": line}
    return {"line_count": len(lines), "counts": totals, "progress_lines": progress_lines,
            "lines": rows, "next_offset": end if end < progress_lines else None, "summary": summary}


def _identifiers(text, pattern):
    if pattern is None:
        values = (line.strip() for line in text.splitlines())
    else:
        if pattern.groups > 1:
            raise ValueError("Use at most one capture group per pattern. / Usa como máximo un grupo de captura por patrón.")
        values = (match[pattern.groups] for match in _matches(pattern, text, time.monotonic() + _REGEX_SECONDS))
    return {value for value in values if value}


def _difference(text_a, text_b, fields, offset, limit):
    patterns = [_pattern(fields[key]) if key in fields else None for key in ("pattern", "pattern_b")]
    a, b = (_identifiers(text, pattern) for text, pattern in zip((text_a, text_b), patterns))
    result = {"a_count": len(a), "b_count": len(b)}
    for label, values in (("only_a", a - b), ("only_b", b - a), ("both", a & b)):
        result[label] = {"count": len(values), **_page(sorted(values), offset, limit)}
    return result


def _inspect(fields):
    if not isinstance(fields, dict):
        raise ValueError("Expected tool arguments. / Se esperaban argumentos.")
    action = fields.get("action")
    if action not in ("count", "pytest", "diff"):
        raise ValueError('Set "action" to "count", "pytest" or "diff". / Usa "count", "pytest" o "diff" en "action".')
    required, optional = {"action", "path"}, {"offset", "limit"}
    if action == "count":
        optional.update(("character", "pattern"))
        if "character" in fields and "pattern" in fields:
            raise ValueError('Use either "character" or "pattern". / Usa "character" o "pattern".')
    elif action == "diff":
        required.add("path_b")
        optional.update(("pattern", "pattern_b"))
    check_argument_keys(fields, required, optional)
    offset, limit = fields.get("offset", 0), fields.get("limit", 100)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("Use offset >= 0 and limit between 1 and 200 (integers). "
                         "/ Usa offset >= 0 y limit entre 1 y 200 (enteros).")
    text = _read_text(fields["path"])
    if action == "diff":
        return _difference(text, _read_text(fields["path_b"]), fields, offset, limit)
    if action == "pytest":
        return _pytest(text, offset, limit)
    return _count(text, fields, offset, limit)


async def inspect_text(content: str, ctx: dict) -> dict:
    try:
        fields = json.loads(content) if isinstance(content, str) else content
        result = await asyncio.to_thread(_inspect, fields)
    except TimeoutError:
        return {"error": "The pattern took too long. / El patrón ha tardado demasiado.", "exit_code": 1}
    except ValueError as exc:
        error = str(exc) if not isinstance(exc, json.JSONDecodeError) else "Invalid JSON. / JSON no válido."
        return {"error": error, "exit_code": 1}
    return {"output": json.dumps(result, ensure_ascii=False), "exit_code": 0}
