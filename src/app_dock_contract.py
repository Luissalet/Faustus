"""App Dock schemas and argument formatting shared by chat and the stdio client."""
from __future__ import annotations

import json
import unicodedata
from typing import Any, Dict

APP_DOCK_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "app_open",
            "description": "Open one of the family's Hoard apps in a tab of the side panel next to this chat (starts it through the Hoard Hub when it is down). The person can use it by hand while you see and act on the same live page with app_view and app_act. Use for 'ábreme Links al lado', 'abre Darwin y mira qué hay', 'open the shipment tracker beside the chat'. Give the app's id or name. Abrir una app al lado del chat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "App id or name, e.g. links, darwin, vitruvius"},
                    "project": {"type": "string", "description": "Vitruvius project ID. Opens its live Canvas in this chat."}
                },
                "required": ["app"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "app_view",
            "description": "Use scope=catalog to find available apps without opening them, even with no app docked. For a docked app, see the person's selection, an outline with a ref per control and the app's own tools. Call it before app_act and after the screen changes. scope=page outlines the whole page. Screen and page need a window showing this chat. Buscar aplicaciones o ver la app abierta al lado.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["screen", "page", "catalog"], "description": "screen (default) for the visible part, page for the whole page, catalog to find apps without opening or starting them"},
                    "query": {"type": "string", "description": "For catalog, words in the app name, id or purpose"},
                    "running_only": {"type": "boolean", "description": "For catalog, only apps reported as running. Check stale before relying on state."}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "app_act",
            "description": "Act in the app docked beside the chat with a visible, named cursor. action: click, fill, select, navigate, scroll, highlight (points something out to the person, changes nothing), wait, or the name of one of the app's own tools (then args). target: a ref from app_view or visible text/label; value: text to type, option to choose, note to show, 'down'/'up'/'top'/'bottom' to scroll, or a hash/path to navigate to; args: {submit:true} for fill, or the app tool's arguments. Prefer the app's own MCP tools for data work. Actuar en la app abierta al lado.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "click, fill, select, navigate, scroll, highlight, wait, or an app tool name"},
                    "target": {"type": "string", "description": "ref from app_view, or the visible text / label / placeholder of the element"},
                    "value": {"type": "string", "description": "Text to type, option to choose, note to show, scroll direction or location to go to"},
                    "args": {"type": "object", "description": "Extra arguments (fill: submit) or the arguments of an app tool"}
                },
                "required": ["action"]
            }
        }
    },
]


def filter_catalog(listing: dict, query: str = "", running_only: bool = False) -> dict:
    """Keep availability and freshness even for an empty match. Never change the Hub's cached rows."""
    def fold(text: str) -> str:
        return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if c.isalnum())

    terms = [fold(term) for term in query.split()]
    rows = []
    for app in listing.get("apps", []):
        if running_only and app.get("state") != "running":
            continue
        fields = [fold(str(app.get(k) or "")) for k in ("name", "id", "purpose")]
        if all(any(term in value for value in fields) for term in terms):
            rows.append(app)
    return {**listing, "apps": rows}


_GENERIC = {
    "click": "app_click", "fill": "app_fill", "select": "app_select", "navigate": "app_navigate",
    "scroll": "app_scroll", "highlight": "app_highlight", "wait": "app_wait", "read": "app_read",
}
_SCROLL_BY = {"down", "up", "top", "bottom"}


def _own_tools(snap: dict) -> list[dict]:
    return [tool for tool in snap.get("tools") or [] if tool.get("name") not in _GENERIC.values()]


def _page_args(action: str, a: Dict[str, Any]) -> Dict[str, Any]:
    """Arguments for the bridge's generic tool from the flat `target` / `value` the model gives."""
    target = a.get("target")
    value = a.get("value")
    out: Dict[str, Any] = {}
    t = "" if target is None else str(target)
    if action in ("click", "highlight"):
        if t:
            out.update(ref=t, text=t)
        if action == "highlight" and value:
            out["note"] = str(value)
    elif action == "fill":
        if t:
            out.update(ref=t, label=t)
        if value is not None:
            out["value"] = str(value)
    elif action == "select":
        if t:
            out.update(ref=t, label=t)
        if value is not None:
            out["option"] = str(value)
    elif action == "navigate":
        out["to"] = t or str(value or "")
    elif action == "scroll":
        if str(value or "").lower() in _SCROLL_BY:
            out["by"] = str(value).lower()
        elif t.lower() in _SCROLL_BY:
            out["by"] = t.lower()
        if t and "by" not in out:
            out.update(ref=t, text=t)
    elif action == "wait":
        if value is not None and str(value).isdigit():
            out["ms"] = int(value)
        elif t or value:
            out["text"] = t or str(value)
    elif action == "read":
        if t in ("screen", "page"):
            out["scope"] = t
    extra = a.get("args")
    if isinstance(extra, dict):
        out.update(extra)
    return out


def _render_view(snap: Dict[str, Any], outline: Any, note: str = "") -> str:
    ctx = snap.get("context") or {}
    lines = [f"App docked: {snap.get('name')} ({snap.get('app_id')})"]
    for key in ("title", "view", "url", "selection", "summary"):
        if ctx.get(key):
            lines.append(f"{key}: {ctx[key]}")
    if isinstance(ctx.get("focus"), dict) and ctx["focus"]:
        lines.append("focus: " + json.dumps(ctx["focus"], ensure_ascii=False))
    text = outline if isinstance(outline, str) else (outline.get("text") or outline.get("outline") or json.dumps(outline, ensure_ascii=False)) if isinstance(outline, dict) else ""
    if text:
        lines += ["", "Screen:", str(text)]
    if note:
        lines += ["", note]
    own = _own_tools(snap)
    if own:
        lines += ["", "The app's own tools (app_act action=<name>, args={...}):"]
        lines += [f"- {t['name']}: {t.get('description', '')[:120]}" for t in own[:40]]
    return "\n".join(lines)
