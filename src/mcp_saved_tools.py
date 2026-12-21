"""src/mcp_saved_tools.py: the definitions a connector had when it last answered.

`src/mcp_tool_cache.py` lives as long as the process. Without a copy on disk,
an app whose bridge could not be reached at start-up (the PC asleep, the link
still coming up) had no tools at all: searches did not find it and the model
said it did not exist. The definitions of every connector the user configured
are kept here, one file per server, so its tools stay in the catalogue and the
first call connects it.

Only definitions: names, descriptions, parameters and annotations. No command,
no address, no environment.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional

from core.atomic_io import atomic_write_json
from src.constants import BASE_DIR, DATA_DIR as _DEFAULT_DATA_DIR

logger = logging.getLogger(__name__)

DATA_DIR = _DEFAULT_DATA_DIR
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_KEYS = ("name", "description", "input_schema", "annotations", "x-timeout-s", "x-common")
#: server id -> version key of the file this process wrote or read last
_written: Dict[str, str] = {}


def _folder() -> str:
    return os.path.join(DATA_DIR, "mcp_tools")


def _path(server_id: str) -> Optional[str]:
    return os.path.join(_folder(), f"{server_id}.json") if _SAFE_ID.fullmatch(str(server_id or "")) else None


def _plain(tool: Dict[str, Any]) -> Dict[str, Any]:
    row = {k: tool[k] for k in _KEYS if tool.get(k) is not None}
    ann = row.get("annotations")
    if ann is not None and not isinstance(ann, dict):
        dump = getattr(ann, "model_dump", None)
        row["annotations"] = dump(exclude_none=True) if callable(dump) else {
            k: getattr(ann, k) for k in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
            if getattr(ann, k, None) is not None}
    return row


def save(server_id: str, tools: List[Dict[str, Any]], version_key: str) -> bool:
    """Keep `tools` for `server_id`. An empty list is not kept: an app that is
    switched off may answer with none, and what it offers has not changed."""
    path = _path(server_id)
    if path is None or not tools or _written.get(server_id) == version_key:
        return False
    try:
        os.makedirs(_folder(), exist_ok=True)
        atomic_write_json(path, {"version_key": version_key, "saved_at": time.time(),
                                 "tools": [_plain(t) for t in tools]}, indent=None)
    except Exception as exc:  # noqa: BLE001 - the catalogue works without the copy
        logger.warning("could not keep the tool definitions of %s: %s", server_id, exc)
        return False
    _written[server_id] = version_key
    return True


def load(server_id: str) -> Optional[Dict[str, Any]]:
    """`{"version_key", "saved_at", "tools"}`, or None when nothing is kept."""
    path = _path(server_id)
    if path is None or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.warning("could not read the kept tool definitions of %s: %s", server_id, exc)
        return None
    tools = [t for t in (raw.get("tools") if isinstance(raw, dict) else None) or []
             if isinstance(t, dict) and t.get("name")]
    if not tools:
        return None
    for tool in tools:
        tool.setdefault("description", "")
        tool.setdefault("input_schema", {})
        tool.setdefault("annotations", None)
        tool.setdefault("x-timeout-s", None)
    _written[server_id] = str(raw.get("version_key") or "")
    return {"version_key": str(raw.get("version_key") or ""), "saved_at": raw.get("saved_at"),
            "app_version": raw.get("app_version"), "tools": tools}


def shipped(preset_id: str) -> Optional[List[Dict[str, Any]]]:
    """The definitions that come with Faustus for an app whose bridge cannot
    list its tools while the app is closed (`plugins/<id>/tools.json`). They
    stand in until its connector answers once."""
    if not _SAFE_ID.fullmatch(str(preset_id or "")):
        return None
    path = os.path.join(BASE_DIR, "plugins", preset_id, "tools.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.warning("could not read %s: %s", path, exc)
        return None
    return [{"description": "", "input_schema": {}, "annotations": None, "x-timeout-s": None, **r}
            for r in rows if isinstance(r, dict) and r.get("name")] or None


def stamp(server_id: str, app_version: Any) -> None:
    """Note which version of the app the kept definitions come from (the Hub
    names it), so a start with the app closed knows whether they still hold."""
    path = _path(server_id)
    if path is None or not app_version or not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if raw.get("app_version") != app_version:
            atomic_write_json(path, {**raw, "app_version": app_version}, indent=None)
    except (OSError, ValueError, AttributeError) as exc:
        logger.debug("could not note the app version of %s: %s", server_id, exc)


def forget(server_id: str) -> None:
    _written.pop(server_id, None)
    path = _path(server_id)
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError as exc:
        logger.debug("could not remove the kept tool definitions of %s: %s", server_id, exc)
