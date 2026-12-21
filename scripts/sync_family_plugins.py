"""Bring plugins/<id>/plugin.json in line with the manifests the family apps carry.

Each app owns its manifest: `faustus-plugin.json` at its root, and one
`compatibility/<id>/faustus-plugin.json` per app it absorbed (an old id that
keeps working through the owner). This script copies them into Faustus's
`plugins/` folder so the shipped presets are the apps' own words.

A root manifest is copied byte for byte (the Hub's repository panel compares
the two and reports any drift). A compatibility manifest is copied without the
defaults that point at its own folder (`{COMPAT_DIR}/...`): inside Faustus that
folder is not the owner's, so the owner's folder stays a value the person sets
when connecting, never a guess.

Usage:
    python scripts/sync_family_plugins.py --apps-dir <folder with the app repos> [--write] [--prune]

An app whose bridge cannot list its tools while the app is closed also carries
`plugins/<id>/tools.json`: the definitions Faustus shows until that connector
answers for the first time. `--definitions <data dir>` refreshes the ones that
exist from what this Faustus keeps (`<data dir>/mcp_tools`); `--add-definitions
<id>` adds one.

Without --write it only reports what would change. --prune also removes
plugins/<id> folders that no app declares any more (none by default).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGINS = os.path.join(ROOT, "plugins")

#: Keys Faustus adds to an app's manifest when the app does not declare them
#: (yet). Keep this short and ask the app to declare the key instead: every
#: entry here is a difference the Hub's repository panel reports as drift.
FAUSTUS_ADDITIONS = {
    # Silver's data (Pokémon names, moves) is English first; the search
    # language hint reads this (src/plugins.py, data_language).
    "silver": {"data_language": ["en", "es"]},
}


def _read(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw, json.loads(raw.decode("utf-8"))


def _compat_copy(data):
    data = dict(data)
    defaults = {k: v for k, v in (data.get("defaults") or {}).items()
                if not (isinstance(v, str) and "{COMPAT_DIR}" in v)}
    data["defaults"] = defaults
    data["placeholders"] = [p for p in data.get("placeholders") or [] if p != "COMPAT_DIR"]
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), data


def sources(apps_dir):
    found = {}
    for folder in sorted(os.listdir(apps_dir)):
        base = os.path.join(apps_dir, folder)
        candidates = [(os.path.join(base, "faustus-plugin.json"), False)]
        compat = os.path.join(base, "compatibility")
        if os.path.isdir(compat):
            candidates += [(os.path.join(compat, c, "faustus-plugin.json"), True) for c in sorted(os.listdir(compat))]
        for path, is_compat in candidates:
            if not os.path.isfile(path):
                continue
            raw, data = _read(path)
            if is_compat:
                raw, data = _compat_copy(data)
            missing = {k: v for k, v in FAUSTUS_ADDITIONS.get(data.get("id"), {}).items() if k not in data}
            if missing:
                data = {**data, **missing}
                raw = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            pid = data.get("id")
            if not isinstance(pid, str) or not pid:
                print(f"skip (no id): {path}", file=sys.stderr)
                continue
            if pid in found:
                print(f"duplicate id {pid}: {path} and {found[pid][0]}", file=sys.stderr)
                continue
            found[pid] = (path, raw, data)
    return found


def definitions(data_dir, extra, write):
    """Bring plugins/<id>/tools.json in line with the definitions kept in a data folder."""
    with open(os.path.join(data_dir, "connectors.json"), encoding="utf-8") as fh:
        rows = json.load(fh).get("connectors") or []
    done = []
    for row in rows:
        pid = str(row.get("preset_id") or "")
        target = os.path.join(PLUGINS, pid, "tools.json")
        kept = os.path.join(data_dir, "mcp_tools", f"{row.get('server_id')}.json")
        if not pid or not os.path.isfile(kept) or not (pid in extra or os.path.isfile(target)):
            continue
        with open(kept, encoding="utf-8") as fh:
            tools = json.load(fh).get("tools") or []
        keys = ("name", "description", "input_schema", "annotations", "x-timeout-s", "x-common")
        lines = [json.dumps({k: t[k] for k in keys if t.get(k) is not None}, ensure_ascii=False, separators=(",", ":"))
                 for t in sorted(tools, key=lambda t: t["name"])]
        text = "[\n" + ",\n".join(lines) + "\n]\n"
        if os.path.isfile(target):
            with open(target, encoding="utf-8") as fh:
                if fh.read() == text:
                    continue
        done.append(pid)
        if write and tools:
            with open(target, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
    return done


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apps-dir", required=True)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--definitions", metavar="DATA_DIR")
    ap.add_argument("--add-definitions", metavar="ID", action="append", default=[])
    args = ap.parse_args(argv)
    if args.definitions:
        refreshed = definitions(args.definitions, set(args.add_definitions), args.write)
        print(f"definitions refreshed: {refreshed}")
    found = sources(args.apps_dir)
    shipped = {d for d in os.listdir(PLUGINS) if os.path.isfile(os.path.join(PLUGINS, d, "plugin.json"))}
    added = sorted(set(found) - shipped)
    orphan = sorted(shipped - set(found))
    changed = []
    for pid in sorted(set(found) & shipped):
        _raw, current = _read(os.path.join(PLUGINS, pid, "plugin.json"))
        if current != found[pid][2]:
            changed.append(pid)
    print(f"declared by the apps: {len(found)}; shipped: {len(shipped)}")
    print(f"new: {added}")
    print(f"changed: {changed}")
    print(f"no app declares: {orphan}")
    if args.write:
        for pid in added + changed:
            os.makedirs(os.path.join(PLUGINS, pid), exist_ok=True)
            with open(os.path.join(PLUGINS, pid, "plugin.json"), "wb") as fh:
                fh.write(found[pid][1])
        if args.prune:
            for pid in orphan:
                shutil.rmtree(os.path.join(PLUGINS, pid))
        print("written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
