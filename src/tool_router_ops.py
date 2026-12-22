"""What the screens, the HTTP routes and the MCP tools do with the tool router.

Asking it about a request, knowing which model answers, and putting a model in
place or taking it away.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from src import tool_router

logger = logging.getLogger(__name__)

ROUTER_TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "tool_route",
        "description": "Which tools a request needs, from every connected app, in milliseconds and without a language model: the tools in order, "
                       "the app it is about, whether it only wants conversation and how sure the answer is. Qué herramientas hacen falta para una petición.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "The request, as a person would say it"},
            "before": {"type": "array", "items": {"type": "string"}, "description": "Earlier messages, latest last, for a request that leans on them"},
            "app": {"type": "string", "description": "The app in front: its name or id"},
            "item": {"type": "string", "description": "What is open or selected there"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "tool_router_status",
        "description": "The model that chooses the tools: which one is in use, how many tools it knows and how many solved requests it remembers. "
                       "Estado del modelo que elige herramientas.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "tool_router_use",
        "description": "Put a trained tool router in place, from a folder with model.onnx, tokenizer.json, encoder.json and router.json; "
                       "without a folder, take it away and choose by words again. Cambiar el modelo que elige herramientas.",
        "parameters": {"type": "object", "properties": {"folder": {"type": "string", "description": "Folder of the model; empty = none"}}}}},
]


class RouterError(ValueError):
    """Something the caller can put right; the text says what."""


def _index():
    if tool_router.get() is None:
        raise RouterError("The tool router is off or has no model.")
    from src.tool_index import get_tool_index
    index = get_tool_index()
    if index is None or index._router is None:
        raise RouterError("The tools are being read with this model. Try again in a moment.")
    return index


_reading: Optional[threading.Thread] = None
_reading_lock = threading.Lock()


def _read_new_tools(index: Any, wait_s: float = 2.0) -> bool:
    """Bring the index up to date with the connected apps, waiting a moment; what is left goes on in the background. Whether it is all read."""
    global _reading
    from src.tool_utils import get_mcp_manager
    manager = get_mcp_manager()
    if manager is None:
        return True
    with _reading_lock:
        if _reading is None or not _reading.is_alive():
            _reading = threading.Thread(target=index.index_mcp_tools, args=(manager, _disabled()), name="tool-router-reading", daemon=True)
            _reading.start()
        thread = _reading
    thread.join(wait_s)
    return not thread.is_alive()


def _procedure(owner: str, text: str) -> Optional[Dict[str, Any]]:
    try:
        from src.procedures import match
        found = match.find(owner, text)
    except Exception:  # noqa: BLE001 - a route without procedures is still a route
        logger.debug("procedures not asked", exc_info=True)
        return None
    if not found:
        return None
    best = found[0]
    return {"id": best.proc.get("id"), "name": best.proc.get("name"), "sure": bool(best.sure), "inputs": best.inputs}


def ask(text: str, *, owner: str = "", before: Sequence[str] = (), app: str = "", item: str = "", limit: int = 8) -> Dict[str, Any]:
    """The route of a request, with names a person can read."""
    said = str(text or "").strip()
    if not said:
        raise RouterError("There is no request to look at.")
    index = _index()
    complete = _read_new_tools(index)
    here = tool_router.Around(owner=owner or "", said=said, before=tuple(str(b) for b in before or ())[-2:], app=str(app or ""), item=str(item or ""))
    found = index.route(said, max(1, min(50, int(limit or 8))), around=here)
    if found is None:
        raise RouterError("The tool router is off or has no model.")
    known = index._router_tools
    return {"ok": True, "tools": [{"name": name, "title": tool_router.spoken_name(name), "app": known[name].app if name in known else "", "score": score}
                                  for name, score in found.tools],
            "app": found.app, "talk": found.talk, "sure": found.sure, "offered": found.offer(8), "ms": found.ms, "model": found.model, "complete": complete,
            "procedure": _procedure(owner, said)}


def _disabled() -> Dict[str, set]:
    try:
        from src.agent_loop import _load_mcp_disabled_map
        return _load_mcp_disabled_map()
    except Exception:  # noqa: BLE001
        return {}


def status() -> Dict[str, Any]:
    router = tool_router.get()
    out: Dict[str, Any] = {"ok": True, "enabled": tool_router.enabled(), "in_use": router is not None,
                           "model": router.model if router else None, "tools": 0, "remembered": 0}
    if router is not None:
        out["made"] = router.settings.get("made") or {}
        out["measured"] = router.settings.get("measured") or {}
        try:
            from src import tool_index, tool_router_memory
            index = tool_index._tool_index
            out["tools"] = len(index._router_tools) if index is not None else 0
            memory = tool_router_memory.get(router)
            out["remembered"] = memory.count() if memory is not None else 0
        except Exception:  # noqa: BLE001 - the counts are an extra
            logger.debug("router counts unavailable", exc_info=True)
    return out


def use(folder: str = "") -> Dict[str, Any]:
    """Put the model of a folder in use, or take away the one there is."""
    home = tool_router.home()
    if folder:
        source = Path(folder).expanduser()
        missing = [name for name in tool_router.FILES if not (source / name).is_file()]
        if missing:
            raise RouterError(f"{source} has no {', '.join(missing)}.")
        trial = tool_router.Router(source, threads=1)                      # it has to load and answer before it replaces anything
        vector = trial.encoder.encode(["busca una foto"])
        if vector.shape != (1, trial.encoder.get_sentence_embedding_dimension()):
            raise RouterError("The model does not return the vector its encoder.json declares.")
        home.parent.mkdir(parents=True, exist_ok=True)
        new = Path(tempfile.mkdtemp(prefix="tool_router.", dir=home.parent))
        for name in tool_router.FILES:
            shutil.copyfile(source / name, new / name)
        home.mkdir(exist_ok=True)
        if (source / tool_router.LESSONS).is_file():
            shutil.copyfile(source / tool_router.LESSONS, new / tool_router.LESSONS)
        for path in list(new.iterdir()):                                   # the memory of requests lives in the same folder and stays
            os.replace(path, home / path.name)
        shutil.rmtree(new, ignore_errors=True)
    else:
        for name in tool_router.FILES:
            (home / name).unlink(missing_ok=True)
    tool_router.reset()
    from src.tool_index import renew_soon
    renew_soon()
    return status()


def call(name: str, arguments: Mapping[str, Any], owner: str = "") -> Dict[str, Any]:
    """One of :data:`ROUTER_TOOL_SCHEMAS` by name."""
    args = dict(arguments or {})
    if name == "tool_route":
        return ask(str(args.get("text") or ""), owner=owner, before=args.get("before") or (), app=str(args.get("app") or ""),
                   item=str(args.get("item") or ""), limit=int(args.get("limit") or 8))
    if name == "tool_router_status":
        return status()
    if name == "tool_router_use":
        return use(str(args.get("folder") or ""))
    raise RouterError(f"No tool named {name}.")


def as_text(answer: Mapping[str, Any]) -> str:
    return json.dumps(answer, ensure_ascii=False, indent=1)
