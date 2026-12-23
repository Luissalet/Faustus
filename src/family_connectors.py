"""src/family_connectors.py: a connector for every family app that is installed.

A connector used to exist only when somebody added it by hand, so an app could
be installed, working and unknown to Faustus. The manifest is enough: every app
the Hub lists as installed, that was not folded into another one and that has
no connector yet, gets one from its `faustus-plugin.json`, the same way as an
app added from the Connectors screen.

Adopting is not starting. The connector is a row and the definitions its bridge
gives; the app stays stopped until a tool that needs it is called, and then the
Hub starts it.

What the user decided stays decided: a connector that is switched off is left
off, and one the user deleted is not added again (`connector_sidecar.declined`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, Dict, List, Mapping, Optional

from core.database import McpServer, SessionLocal
from src import connector_sidecar, connectors, mcp_family

logger = logging.getLogger(__name__)

HUB_ID = "hoardhub"


def display_name(preset_name: str) -> str:
    return str(preset_name or "").split("·")[0].strip()


def plan(servers: Mapping[str, str], entries: List[Dict[str, Any]], plugins: Mapping[str, Any],
         installed: Mapping[str, Dict[str, Any]], declined: List[str] = ()) -> List[Dict[str, Any]]:
    """What has to change so every installed app has its connector.

    `servers`: server id -> name, switched off ones included. `installed`: app
    id -> what the Hub says about it (`folder`, `app_url`). Steps are
    `{"do": "add"|"link"|"skip", "preset_id", ...}`; nothing is written here.
    """
    known = {e["preset_id"]: e["server_id"] for e in entries if e.get("server_id") in servers}
    linked = {sid: pid for pid, sid in known.items()}
    by_name: Dict[str, str] = {}
    for sid, pid in mcp_family.presets_for(
            {s: n for s, n in servers.items() if s not in linked}, {}, plugins).items():
        by_name.setdefault(pid, sid)
    absorbed = mcp_family.absorbed_from(plugins)
    # A card whose server row is gone: the user removed the server.
    declined = {*declined, *(e["preset_id"] for e in entries if e.get("server_id") not in servers)}
    steps = []
    for pid, plugin in sorted(plugins.items()):
        if pid == HUB_ID or pid in known:
            continue
        if pid in by_name:
            # Added as a plain MCP server: give it its card, leave its switch alone.
            steps.append({"do": "link", "preset_id": pid, "server_id": by_name[pid]})
            continue
        if pid in absorbed:
            continue
        app = next((installed[k] for k in (pid, (getattr(plugin, "family", None) or {}).get("canonical_id"))
                    if k and k in installed), None)
        if app is None:
            continue
        if pid in declined:
            steps.append({"do": "skip", "preset_id": pid, "why": "removed by the user"})
            continue
        preset = plugin.to_preset()
        values: Dict[str, str] = {}
        key = connectors._dir_placeholder(preset)
        if key and app.get("folder"):
            values[key] = str(app["folder"])
        if app.get("app_url"):
            values["APP_URL"] = str(app["app_url"])
        resolved = connectors.resolve_preset_values(preset, values, check_paths=False)
        if not resolved["ok"]:
            steps.append({"do": "skip", "preset_id": pid, "why": "; ".join(resolved["reasons"]), "name": display_name(plugin.name),
                          "needs": "folder" if key and key in (resolved.get("missing") or []) else "settings"})
            continue
        steps.append({"do": "add", "preset_id": pid, "name": display_name(plugin.name), "values": values,
                      "transport": preset.transport, "command": resolved["command"], "args": resolved["args"],
                      "env": resolved["env"], "app_url": resolved["app_url"], "ui_url": resolved["ui_url"]})
    return steps


def apply(steps: List[Dict[str, Any]], *, inherit_env: Optional[bool] = None) -> List[Dict[str, Any]]:
    """Write the steps to the server table and the connectors file. Returns
    the ones that changed something, each with its `server_id`."""
    from src.mcp_manager import new_server_inherits_env

    done = []
    db = SessionLocal()
    try:
        for step in steps:
            if step["do"] == "link":
                row = db.query(McpServer).filter(McpServer.id == step["server_id"]).first()
                preset = connectors.get_preset(step["preset_id"])
                if row is None or preset is None:
                    continue
                env = json.loads(row.env or "{}")
                url = next((str(v) for v in env.values() if str(v).startswith("http://127.0.0.1:")),
                           connectors.resolve_preset_values(preset, {}, check_paths=False).get("app_url")
                           or preset.app_url_default)
                connector_sidecar.create_connector(preset_id=step["preset_id"], server_id=row.id, owner=None,
                                                   values={}, app_url=url, ui_url=None)
                done.append(step)
            elif step["do"] == "add":
                row = McpServer(id=str(uuid.uuid4())[:8], name=step["name"], transport=step["transport"],
                                command=step["command"], args=json.dumps(step["args"]), env=json.dumps(step["env"]),
                                url=None, is_enabled=True,
                                inherit_env=new_server_inherits_env() if inherit_env is None else inherit_env)
                db.add(row)
                db.commit()
                connector_sidecar.create_connector(preset_id=step["preset_id"], server_id=row.id, owner=None,
                                                   values=step["values"], app_url=step["app_url"],
                                                   ui_url=step["ui_url"])
                done.append({**step, "server_id": row.id})
    finally:
        db.close()
    return done


async def installed_apps() -> Optional[Dict[str, Dict[str, Any]]]:
    """App id -> `{folder, app_url, name}` as the Hub lists them, or None when
    no Hub answers."""
    from src import hoard_hub, hub_link

    linked = hub_link.link()
    if not linked and not hoard_hub.hub_location()["configured"]:
        return None
    code, body, _ = await asyncio.to_thread(
        lambda: hoard_hub._call("GET", "/api/mcp/apps", timeout=20, **({"where": linked} if linked else {})))
    if code != 200 or not isinstance(body, dict) or not isinstance(body.get("apps"), list):
        return None
    return {str(a["id"]): a for a in body["apps"] if isinstance(a, dict) and a.get("id")}


async def adopt(manager: Any = None) -> Dict[str, Any]:
    """Give every installed family app its connector and connect the new ones
    (which reads their definitions and starts no app)."""
    from src import connector_discovery, plugins

    if not connector_discovery.app_discovery_enabled():
        return {"ok": False, "reason": "application discovery is switched off", "added": [], "linked": [], "skipped": []}
    installed = await installed_apps()
    if installed is None:
        return {"ok": False, "reason": "the Hoard Hub does not answer", "added": [], "linked": [], "skipped": []}
    db = SessionLocal()
    try:
        servers = {s.id: s.name for s in db.query(McpServer).all()}
    finally:
        db.close()
    steps = plan(servers, connector_sidecar.list_connectors(redact=True), plugins.load_plugins(), installed,
                 connector_sidecar.declined())
    done = apply(steps)
    added = [s for s in done if s["do"] == "add"]
    if added:
        logger.info("[connectors] connector added for %s", ", ".join(s["name"] for s in added))
    if manager is not None and added:
        db = SessionLocal()
        try:
            rows = db.query(McpServer).filter(McpServer.id.in_([s["server_id"] for s in added])).all()
            db.expunge_all()
        finally:
            db.close()
        for row in rows:
            manager.note_saved_tools(row.id, row.name)
        await asyncio.gather(*(manager._connect_at_startup(row) for row in rows), return_exceptions=True)
    return {"ok": True, "added": [{"preset_id": s["preset_id"], "server_id": s["server_id"], "name": s["name"]} for s in added],
            "linked": [s["preset_id"] for s in done if s["do"] == "link"],
            "skipped": [{k: s[k] for k in ("preset_id", "why", "name", "needs") if k in s} for s in steps if s["do"] == "skip"]}


def summary(manager: Any) -> Dict[str, Any]:
    """Per app: how many tools it adds to the catalogue, whether another app
    answers for it, and how its connector is."""
    from src import plugins

    loaded = plugins.load_plugins()
    book = manager.alias_book()
    offered = manager._offered()
    entries = {e["server_id"]: e for e in connector_sidecar.list_connectors(redact=True)}
    db = SessionLocal()
    try:
        rows = [(s.id, s.name, bool(s.is_enabled)) for s in db.query(McpServer).order_by(McpServer.name).all()]
    finally:
        db.close()
    names = {sid: name for sid, name, _ in rows}
    presets = mcp_family.presets_for(names, {s: e.get("preset_id") for s, e in entries.items()}, loaded)
    hosts = {sid: names.get(host, host) for sid, host in book.host_of.items()}
    absorbed = mcp_family.absorbed_from(loaded)
    apps = []
    for sid, name, enabled in rows:
        tools = [str(t.get("name")) for t in offered.get(sid, ())] if enabled else []
        shared = [t for t in tools if t in book.common and sid in book.common[t].servers.values()]
        hidden = book.hidden.get(sid, set())
        folded = [t for t in tools if t in hidden and t not in shared]
        status = manager.get_server_status(sid)
        live = status.get("status", "disconnected")
        if not enabled:
            state = "off"
        elif live in ("connected", "degraded"):
            state = "ready"
        elif live in ("connecting", "probing"):
            state = "connecting"
        elif tools:
            state = "on_demand"                      # listed from its kept definitions, connects on its first call
        else:
            state = "error"
        pid = presets.get(sid)
        host = hosts.get(sid)
        if host is None and pid in absorbed:
            plugin = loaded.get(absorbed[pid][0])
            host = display_name(plugin.name) if plugin is not None else None
        apps.append({
            "server_id": sid, "connector_id": (entries.get(sid) or {}).get("id"), "preset_id": pid,
            "name": display_name(name), "enabled": enabled, "state": state,
            "tools": len(tools) - len(folded) - len(shared), "shared_tools": len(shared),
            "aliased_tools": len(folded), "part_of": host,
            "error": str(status.get("error") or "")[:300] if state == "error" else "",
        })
    listed = manager.get_all_tools()
    connector_ids = set(names) | {mcp_family.FAMILY_SERVER}
    return {"apps": apps, "totals": {
        "tools": sum(1 for t in listed if t["server_id"] in connector_ids),
        "builtin": sum(1 for t in listed if t["server_id"] not in connector_ids),
        "aliases": len(book.target), "shared": len(book.common),
    }}
