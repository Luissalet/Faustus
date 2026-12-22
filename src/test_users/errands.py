"""The catalogue of errands: what a person would do in each app, and how to tell that it got done.

``errands.json`` is what ships. ``<data>/test_users/errands.json`` holds the edits, by app and errand id: an
errand with the same id replaces the shipped one, ``"off": true`` puts it aside, a new id adds one.
"""
from __future__ import annotations

import copy
import json
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.hoard_link.atomic import replace_with_retry

SHIPPED = Path(__file__).with_name("errands.json")
_MONTHS = {"es": "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split(),
           "en": "January February March April May June July August September October November December".split()}


class ErrandError(ValueError):
    """The errand is not complete or its check cannot be run; the message says why."""


def _read(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return data.get("apps") or {}


def edits_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "test_users" / "errands.json"


def catalogue(data_dir: str | Path | None = None, *, include_off: bool = False) -> Dict[str, Dict[str, Any]]:
    apps = _read(SHIPPED)
    for row in apps.values():
        for errand in row["errands"]:
            errand["origin"] = "shipped"
    if data_dir:
        for app, changes in _read(edits_path(data_dir)).items():
            row = apps.setdefault(app, {"sample": [], "errands": []})
            if "sample" in changes:
                row["sample"] = changes["sample"]
            for errand in changes.get("errands") or []:
                index = next((i for i, item in enumerate(row["errands"]) if item["id"] == errand["id"]), None)
                if index is None:
                    row["errands"].append({**errand, "origin": "own"})
                else:
                    row["errands"][index] = {**row["errands"][index], **errand, "origin": "edited"}
    for row in apps.values():
        row["errands"] = [errand for errand in row["errands"] if include_off or not errand.get("off")]
    return apps


def find(app: str, errand_id: str, data_dir: str | Path | None = None) -> Dict[str, Any]:
    row = catalogue(data_dir, include_off=True).get(app)
    errand = next((item for item in (row or {}).get("errands", []) if item["id"] == errand_id), None)
    if errand is None:
        raise ErrandError(f"No errand {app}/{errand_id}")
    return {**errand, "app": app, "sample": [*(row.get("sample") or []), *(errand.get("sample") or [])]}


def validate(errand: Dict[str, Any]) -> Dict[str, Any]:
    ident = str(errand.get("id") or "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", ident):
        raise ErrandError("The id takes lower-case letters, digits and dashes")
    known = {"id", "es", "en", "check", "solve", "clicks", "sample", "off"}
    clean = {key: value for key, value in errand.items() if key in known}
    if set(clean) - {"id", "off"} and not clean.get("off"):
        if not str(clean.get("es") or clean.get("en") or "").strip():
            raise ErrandError("Write the errand as you would say it to a person")
        check = clean.get("check")
        if not isinstance(check, dict) or not (check.get("answer") or check.get("screen") or check.get("tool") or check.get("path")):
            raise ErrandError("Say how to tell that it is done: an answer, a text on the screen, or a tool with what it must return")
        for pattern in [*(check.get("has") or []), check.get("answer") or "", check.get("screen") or ""]:
            try:
                re.compile(expand(pattern))
            except re.error as exc:
                raise ErrandError(f"«{pattern}» is not a valid pattern: {exc}") from exc
    return clean


def save(app: str, errand: Dict[str, Any], data_dir: str | Path) -> Dict[str, Any]:
    """Keep an edit. Returns the errand as it was, to undo."""
    clean = validate(errand)
    path = edits_path(data_dir)
    apps = _read(path)
    row = apps.setdefault(app, {})
    rows = row.setdefault("errands", [])
    before = next((item for item in rows if item["id"] == clean["id"]), None)
    if before is not None:
        rows.remove(before)
    if set(clean) == {"id", "off"} and before:
        clean = {**before, **clean}
    rows.append(clean)
    _write(path, apps)
    return {"app": app, "id": clean["id"], "before": before}


def forget(app: str, errand_id: str, data_dir: str | Path) -> Optional[Dict[str, Any]]:
    """Drop an edit: a shipped errand goes back to how it came, an own one disappears."""
    path = edits_path(data_dir)
    apps = _read(path)
    rows = (apps.get(app) or {}).get("errands") or []
    before = next((item for item in rows if item["id"] == errand_id), None)
    if before is not None:
        rows.remove(before)
        _write(path, apps)
    return before


def _write(path: Path, apps: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"apps": apps}, ensure_ascii=False, indent=1), encoding="utf-8")
    replace_with_retry(temp, path)


# -- dates and texts -----------------------------------------------------------------------------------------------

def _next(month_day: str, today: date) -> date:
    month, day = (int(part) for part in month_day.split("-"))
    found = date(today.year, month, day)
    return found if found > today else date(today.year + 1, month, day)


def expand(value: Any, *, today: Optional[date] = None, lang: str = "es", instance: Any = None) -> Any:
    """Fill the dates in: {next:MM-DD} and {day:+N} as ISO, {say:…} as a person says them."""
    now = today or date.today()
    if isinstance(value, dict):
        return {key: expand(item, today=now, lang=lang, instance=instance) for key, item in value.items()}
    if isinstance(value, list):
        return [expand(item, today=now, lang=lang, instance=instance) for item in value]
    if not isinstance(value, str):
        return value

    def fill(match: re.Match) -> str:
        kind, arg = match[1], match[2]
        if kind == "first":
            tool, key = arg.split(":")
            return str(_first(instance.call(tool), key) or "") if instance else ""
        when = now + timedelta(days=int(arg)) if arg[0] in "+-" else _next(arg, now)
        if kind != "say":
            return when.isoformat()
        month = _MONTHS[lang][when.month - 1]
        year = "" if when.year == now.year else (f" de {when.year}" if lang == "es" else f" {when.year}")
        return (f"{when.day} de {month}" if lang == "es" else f"{when.day} {month}") + year

    return re.sub(r"\{(next|day|say|first):([^}]+)\}", fill, value)


def _first(node: Any, key: str) -> Any:
    if isinstance(node, dict):
        if node.get(key) not in (None, "") and not isinstance(node[key], (dict, list)):
            return node[key]
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            found = _first(item, key) if isinstance(item, (dict, list)) else None
            if found:
                return found
    return None


# -- did it get done? ----------------------------------------------------------------------------------------------

def plain(text: Any) -> str:
    folded = unicodedata.normalize("NFD", str(text)).lower()
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Mn")


def _scalars(node: Any, depth: int = 0) -> List[str]:
    if isinstance(node, dict):
        return [text for value in node.values() for text in _scalars(value, depth + 1)] if depth < 4 else []
    if isinstance(node, list):
        return [text for value in node for text in _scalars(value, depth + 1)] if depth < 4 else []
    return [] if node is None else [plain(node)]


def _match(node: Any, patterns: List[str]) -> Optional[Dict[str, Any]]:
    """The smallest record whose values contain every pattern."""
    if isinstance(node, (dict, list)):
        for value in (node.values() if isinstance(node, dict) else node):
            found = _match(value, patterns)
            if found:
                return found
    if isinstance(node, dict):
        texts = _scalars(node)
        if all(any(re.search(pattern, text) for text in texts) for pattern in patterns):
            return node
    return None


def done(check: Dict[str, Any], *, instance: Any = None, screen: str = "", answer: str = "") -> bool:
    check = expand(check)
    if check.get("answer"):
        return bool(re.search(plain(check["answer"]), plain(answer)))
    if check.get("screen"):
        return bool(re.search(plain(check["screen"]), plain(screen)))
    patterns = [plain(pattern) for pattern in check.get("has") or []]
    try:
        if check.get("path"):
            status, data = instance.request("GET", check["path"], token=True)
            data = data if status == 200 else None
        else:
            data = instance.call(check["tool"], check.get("args") or {})
    except Exception:  # noqa: BLE001 - «it does not exist yet» is how several apps say no
        data = None
    if data is not None and patterns and _match(_without_echo(data, check.get("args") or {}), patterns):
        return True
    return bool(check.get("or")) and done(check["or"], instance=instance, screen=screen, answer=answer)


def _without_echo(data: Any, asked: Dict[str, Any]) -> Any:
    """Answers that repeat the question (``{"query": "taladro", "items": []}``) must not count as a hit."""
    if isinstance(data, list):
        return [_without_echo(value, asked) for value in data]
    if not isinstance(data, dict):
        return data
    said = [value for value in asked.values() if isinstance(value, str)]
    return {key: _without_echo(value, asked) for key, value in data.items()
            if not (key in asked and value == asked[key]) and not (key in ("query", "q", "search", "text", "filter") and value in said)}


def prepare(errand: Dict[str, Any], instance: Any) -> List[str]:
    """Put the sample data in. Returns what could not be put in."""
    failed = []
    for step in errand.get("sample") or []:
        try:
            args = expand(copy.deepcopy(step.get("args") or {}), instance=instance)
            if step.get("post"):
                status, answer = instance.request("POST", step["post"], args, token=True)
                if status is None or status >= 400:
                    raise ErrandError(f"HTTP {status} {str(answer)[:200]}")
            else:
                instance.call(step["tool"], args)
        except Exception as exc:  # noqa: BLE001 - the errand may still be possible
            failed.append(f"{step.get('tool') or step.get('post')}: {exc}"[:300])
    return failed


def text(errand: Dict[str, Any], lang: str = "es") -> str:
    return expand(errand.get(lang) or errand.get("es") or errand.get("en") or "", lang=lang)
