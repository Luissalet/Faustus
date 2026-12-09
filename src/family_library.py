"""The active sphere's reading room, shared by Studio and the memory MCP server."""
from __future__ import annotations

from src import family_memory


def search(query: str) -> dict:
    response = family_memory.search({"query": query, "mode": "passages"})
    if response.get("exit_code"):
        return {"ok": False, "error": response["error_class"], "detail": response["error"]}
    return {"ok": True, "sources": response["family_sources"], "scope": response["scope"]}


def lookup(action: str, arguments: dict) -> dict:
    if action == "search":
        return search(arguments.get("query", ""))
    if action == "resolve":
        return family_memory.resolve(arguments.get("uri"), arguments.get("locator"))[1]
    return {"ok": False, "error": "unknown_action"}

