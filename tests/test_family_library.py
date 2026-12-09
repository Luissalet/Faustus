"""Family library operations through Studio's relay and the memory MCP server."""
import asyncio
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from mcp_servers import memory_server
from routes import hoard_hub_routes
from src import family_memory


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(hoard_hub_routes, "require_admin", lambda request: None)
    app = FastAPI()
    app.include_router(hoard_hub_routes.setup_hoard_hub_routes())
    return TestClient(app)


def mcp(tool, **arguments):
    return json.loads(asyncio.run(memory_server.call_tool(tool, arguments))[0].text)


def test_search_passages_and_resolve_from_library_and_mcp(client, monkeypatch):
    uri = "hoard://atlas/file/amber"
    def recall(arguments, timeout):
        assert arguments["scope"]["sphere"] == "work" and arguments["granularity"] == "passage"
        return {"ok": True, "data": {"hits": [{"uri": uri, "title": "Amber", "locator": "page:3"}]}}
    monkeypatch.setattr(family_memory, "recall_call", recall)
    monkeypatch.setattr(family_memory, "_active_sphere", lambda: "work")
    monkeypatch.setattr(family_memory, "app_names", lambda: {})
    api = client.get("/api/family/library/search", params={"q": "amber"}).json()
    assert api == mcp("family_library", action="search", query="amber")
    assert api["sources"][0]["locator"] == "page:3"
    def resolve(method, path, body, timeout):
        assert method == "GET" and "locator=page%3A3" in path
        return 200, {"ok": True, "uri": uri, "exact": True}
    monkeypatch.setattr(family_memory, "hub_call", resolve)
    assert mcp("family_library", action="resolve", uri=api["sources"][0]["url"])["exact"]



def test_save_confirms_the_same_scoped_passage_on_retry(client, monkeypatch):
    from src.brain import mopple_shadow
    monkeypatch.setattr(family_memory, "_active_sphere", lambda: "work")
    calls = []
    def remember(tool, args, timeout):
        assert tool == "mopple_remember"
        calls.append(args)
        return {"ok": True, "data": {"ok": True, "item": {"uri": args["item"]["uri"]}}}
    monkeypatch.setattr(mopple_shadow, "mopple_call", remember)
    passage = {"uri": "hoard://atlas/file/amber", "locator": "page:3", "title": "Amber", "excerpt": "Amber example"}
    saved = client.post("/api/family/library/passages", json=passage).json()
    assert saved["ok"] and saved["source"].endswith("#page%3A3")
    assert mcp("family_save_passage", **passage) == saved
    assert calls[0] == calls[1] and calls[0]["item"]["scope"]["sphere"] == "work"
    assert saved["source"] in calls[0]["item"]["text"]
    monkeypatch.setattr(mopple_shadow, "mopple_call", lambda *args: {"ok": True, "data": {}})
    assert not mcp("family_save_passage", **passage)["ok"]
