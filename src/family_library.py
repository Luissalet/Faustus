"""The active sphere's reading room, shared by Studio and the memory MCP server."""
from __future__ import annotations

import hashlib
import json
from urllib.parse import quote, urlencode

from src import family_memory


def search(query: str) -> dict:
    response = family_memory.search({"query": query, "mode": "passages"})
    if response.get("exit_code"):
        return {"ok": False, "error": response["error_class"], "detail": response["error"]}
    return {"ok": True, "sources": response["family_sources"], "scope": response["scope"]}


def save_passage(uri: str, locator: str, title: str, excerpt: str, ctx: dict | None = None) -> dict:
    """Save an exact quotation in its scope. A lost reply can be retried with the same key."""
    from src.brain.mopple_shadow import mopple_call

    address, place = family_memory._checked(uri, locator)
    if not address or not title.strip() or not excerpt.strip():
        return {"ok": False, "error": "missing_passage"}
    scope, _ = family_memory.scope_for(ctx)
    source = address + ("#" + quote(place, safe="") if place else "")
    content = json.dumps([scope, source, title, excerpt], ensure_ascii=False, sort_keys=True)
    key = hashlib.sha256(content.encode("utf-8")).hexdigest()
    target = f"hoard://mopple/clipping/{key}"
    item = {"uri": target, "kind": "clipping", "title": title, "text": excerpt + "\n\n" + source,
            "source": source, "by_app": "faustus", "scope": scope, "meta": {"origin": address, "locator": place}}
    answer = mopple_call("mopple_remember", {"item": item, "idempotency_key": "faustus-clipping-" + key}, 6)
    data = answer.get("data") or {}
    record = data.get("item") if isinstance(data, dict) and data.get("ok") is not False else None
    if not answer.get("ok") or not isinstance(record, dict) or record.get("uri") != target:
        return {"ok": False, "error": "save_unconfirmed"}
    return {"ok": True, "uri": record["uri"], "source": source}


def related(uri: str) -> dict:
    """Read the first ring of explicit family links using the configured Hub connection."""
    address, _ = family_memory._checked(uri, None)
    if not address:
        return {"ok": False, "error": "bad_uri"}
    status, graph = family_memory.hub_call("GET", "/api/refs?" + urlencode({"uri": address, "depth": 1}), None, 5)
    if status != 200 or not isinstance(graph, dict) or graph.get("ok") is False or not isinstance(graph.get("nodes"), list):
        return {"ok": False, "error": "hub_unavailable"}
    sources = []
    for node in graph["nodes"]:
        if not isinstance(node, dict):
            continue
        target, place = family_memory._checked(node.get("uri"), None)
        if target and target != address:
            row = family_memory.normalize_hit({"uri": target, "title": node.get("label"), "locator": place}, {})
            sources.append(family_memory.source_of(row))
    return {"ok": True, "sources": sources}


def lookup(action: str, arguments: dict) -> dict:
    if action == "search":
        return search(arguments.get("query", ""))
    if action == "related":
        return related(arguments.get("uri", ""))
    if action == "resolve":
        return family_memory.resolve(arguments.get("uri"), arguments.get("locator"))[1]
    return {"ok": False, "error": "unknown_action"}

