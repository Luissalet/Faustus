"""Bring the connector registry of a data folder up to date, with a way back.

Works on the data and not on a running server: adds the connectors installed
family apps lack, gives a card to the ones added as plain MCP servers, removes
the servers named with `--remove`, and keeps tool definitions so closed apps are
listed from the first start. Switched off connectors are left as they are.
Running it again changes nothing that is already in place.

    python scripts/family_connectors.py --data-dir DATA                      what would change
    python scripts/family_connectors.py --data-dir DATA --write              do it (stop Faustus first)
    python scripts/family_connectors.py --data-dir DATA --undo BACKUP        put it back

`--apps FILE` is a JSON object, app id -> {"folder": ..., "app_url": ...}; without
it the Hub is asked. `--definitions FILE` is a JSON list of {"server_id" or
"preset_id", "tools": [...]}. `--remove ID=NAME` only removes the server when its
name is exactly NAME, so a wrong id never takes something else with it.

The backup (`DATA/connector_backups/<time>/`) holds the server table and the
connectors file, which may carry credentials: it is written for its owner only
and stays in the data folder.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAFE_MODE_LISTS = ("_safe_mode_quarantined", "disabled_tools")
SAFE_MODE_MAPS = ("_safe_mode_mcp_fail_counts", "extension_manifests")


def _private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, default=str)


def _rows(db):
    from sqlalchemy import text
    return [dict(r._mapping) for r in db.execute(text("SELECT * FROM mcp_servers"))]


def _backup(data_dir, db):
    folder = os.path.join(data_dir, "connector_backups", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(folder, mode=0o700)
    _private(os.path.join(folder, "mcp_servers.json"), _rows(db))
    for name in ("connectors.json", "settings.json"):
        source = os.path.join(data_dir, name)
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(folder, name))
            os.chmod(os.path.join(folder, name), 0o600)
    return folder


def _forget_in_settings(data_dir, gone):
    """Take removed ids out of the lists that remember failing servers."""
    path = os.path.join(data_dir, "settings.json")
    if not gone or not os.path.isfile(path):
        return False
    with open(path, encoding="utf-8") as fh:
        settings = json.load(fh)
    before = json.dumps(settings, sort_keys=True)
    for key in SAFE_MODE_LISTS:
        if isinstance(settings.get(key), list):
            settings[key] = [x for x in settings[key] if x not in gone]
    for key in SAFE_MODE_MAPS:
        if isinstance(settings.get(key), dict):
            settings[key] = {k: v for k, v in settings[key].items() if k not in gone}
    if json.dumps(settings, sort_keys=True) == before:
        return False
    from core.atomic_io import atomic_write_json
    atomic_write_json(path, settings, indent=2)
    return True


def undo(data_dir, folder, db):
    """Put back the server rows and the connectors file of a backup. Rows the
    user added after it stay."""
    from sqlalchemy import text

    with open(os.path.join(folder, "mcp_servers.json"), encoding="utf-8") as fh:
        saved = {r["id"]: r for r in json.load(fh)}
    with open(os.path.join(folder, "changes.json"), encoding="utf-8") as fh:
        changes = json.load(fh)
    now = {r["id"] for r in _rows(db)}
    for sid in changes["added"]:
        db.execute(text("DELETE FROM mcp_servers WHERE id = :id"), {"id": sid})
    for sid in changes["removed"]:
        if sid in saved and sid not in now:
            row = saved[sid]
            names = ", ".join(row)
            db.execute(text(f"INSERT INTO mcp_servers ({names}) VALUES ({', '.join(':' + k for k in row)})"), row)
    db.commit()
    with open(os.path.join(folder, "connectors.json"), encoding="utf-8") as fh:
        old = json.load(fh)
    from src import connector_sidecar
    with connector_sidecar._LOCK:
        data = connector_sidecar._load()
        ours = set(changes["added"]) | set(changes["linked"])
        known = {e.get("id") for e in data["connectors"]}
        data["connectors"] = [e for e in data["connectors"] if e.get("server_id") not in ours] + [
            e for e in old.get("connectors") or [] if e.get("id") not in known]
        connector_sidecar._save(data)
    for sid in changes["definitions"]:
        path = os.path.join(data_dir, "mcp_tools", f"{sid}.json")
        if os.path.isfile(path):
            os.remove(path)
    settings = os.path.join(folder, "settings.json")
    if changes.get("settings") and os.path.isfile(settings):
        with open(settings, encoding="utf-8") as fh:
            before = json.load(fh)
        path = os.path.join(data_dir, "settings.json")
        with open(path, encoding="utf-8") as fh:
            current = json.load(fh)
        for key in SAFE_MODE_LISTS + SAFE_MODE_MAPS:
            if key in before:
                current[key] = before[key]
        from core.atomic_io import atomic_write_json
        atomic_write_json(path, current, indent=2)
    print(f"put back: {len(changes['added'])} added taken out, {len(changes['removed'])} removed restored")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--apps")
    ap.add_argument("--definitions")
    ap.add_argument("--remove", action="append", default=[], metavar="ID=NAME")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--undo", metavar="BACKUP")
    args = ap.parse_args(argv)
    data_dir = os.path.abspath(args.data_dir)
    if not os.path.isfile(os.path.join(data_dir, "app.db")):
        print(f"no app.db in {data_dir}", file=sys.stderr)
        return 2
    # Every module reads its data folder at import.
    os.environ["ODYSSEUS_DATA_DIR"] = data_dir
    os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(data_dir, "app.db").replace("\\", "/")
    sys.path.insert(0, ROOT)
    from core.database import SessionLocal
    from src import connector_sidecar, family_connectors, mcp_saved_tools, plugins
    from src.mcp_tool_cache import compute_version_key

    db = SessionLocal()
    try:
        if args.undo:
            undo(data_dir, args.undo, db)
            return 0
        servers = {r["id"]: r["name"] for r in _rows(db)}
        removed = []
        for entry in args.remove:
            sid, _, name = entry.partition("=")
            if servers.get(sid) == name and name:
                removed.append(sid)
            elif sid in servers:
                print(f"not removed: {sid} is called {servers[sid]!r}, not {name!r}")
        if args.apps:
            with open(args.apps, encoding="utf-8") as fh:
                installed = json.load(fh)
        else:
            installed = asyncio.run(family_connectors.installed_apps()) or {}
        left = {sid: name for sid, name in servers.items() if sid not in removed}
        steps = family_connectors.plan(left, connector_sidecar.list_connectors(redact=True), plugins.load_plugins(),
                                       installed, connector_sidecar.declined())
        for sid in removed:
            print(f"remove  {servers[sid]}")
        for step in steps:
            print({"add": "add     ", "link": "card    ", "skip": "skip    "}[step["do"]] + (step.get("name") or step["preset_id"])
                  + (f" ({step['why']})" if step["do"] == "skip" else ""))
        definitions = []
        if args.definitions:
            with open(args.definitions, encoding="utf-8") as fh:
                definitions = json.load(fh)
        work = [s for s in steps if s["do"] != "skip"]
        if not args.write:
            print(f"{len(removed)} to remove, {len(work)} to add or give a card, {len(definitions)} definition lists; nothing written")
            return 0
        folder = _backup(data_dir, db)
        from sqlalchemy import text
        for sid in removed:
            db.execute(text("DELETE FROM mcp_servers WHERE id = :id"), {"id": sid})
        db.commit()
        for entry in connector_sidecar.list_connectors(redact=True):
            if entry.get("server_id") in removed:
                connector_sidecar.delete_connector(entry["id"])
        done = family_connectors.apply(work)
        by_preset = {e["preset_id"]: e["server_id"] for e in connector_sidecar.list_connectors(redact=True)}
        kept = []
        now = {r["id"] for r in _rows(db)}
        for row in definitions:
            sid = row.get("server_id") or by_preset.get(row.get("preset_id"))
            if sid in now and mcp_saved_tools.load(sid) is None and mcp_saved_tools.save(
                    sid, row["tools"], compute_version_key("kept", row["tools"])):
                kept.append(sid)
        changes = {"added": [s["server_id"] for s in done if s["do"] == "add"],
                   "linked": [s["server_id"] for s in done if s["do"] == "link"],
                   "removed": removed, "definitions": kept,
                   "settings": _forget_in_settings(data_dir, set(removed))}
        _private(os.path.join(folder, "changes.json"), changes)
        print(f"{len(changes['added'])} added, {len(changes['linked'])} given a card, {len(removed)} removed, "
              f"{len(kept)} definition lists kept")
        print(f"to put it back: --undo {folder}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
