"""Cold MCP catalogue comparisons use only the two supplied snapshots."""
import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.tool_footprint import compare_footprints


def tool(name, *, server="", description="", **schema):
    return {"name": name, "server": server, "description": description,
            "inputSchema": {"type": "object", **schema}}


def compare(before, after):
    return compare_footprints({"jsonrpc": "2.0", "id": 1, "result": {"tools": before}},
                              {"tools": after}, count=len)


def test_identical_size_changes_and_required_parameters_are_separate_from_text():
    left = [tool("report", required=["date"], properties={"date": {"type": "string"}}),
            tool("format", description="Export CSV"), tool("remove")]
    right = [tool("report", required=["city"], properties={"city": {"type": "string"}}),
             tool("format", description="Export PDF"), tool("create")]
    report = compare(left, right)
    assert report["before"] == report["after"]
    rows = {r["name"]: r for r in report["changes"]}
    assert rows["report"]["schema_changed"] and not rows["report"]["description_changed"]
    assert rows["report"]["required_added"] == ["city"] and rows["report"]["required_removed"] == ["date"]
    assert rows["format"]["description_changed"] and not rows["format"]["schema_changed"]
    assert rows["format"]["token_delta"] == rows["report"]["token_delta"] == 0
    assert rows["create"]["kind"] == "added" and rows["remove"]["kind"] == "removed"
    assert "Export PDF" not in json.dumps(report)


def test_object_order_is_irrelevant_lists_and_repetitions_are_preserved():
    a = tool("draw", properties={"x": {"enum": [1, 2]}, "y": {}})
    b = tool("draw", properties={"y": {}, "x": {"enum": [1, 2]}})
    c = tool("draw", properties={"y": {}, "x": {"enum": [2, 1]}})
    assert not compare([a], [b])["changes"]
    assert compare([a], [c])["changes"][0]["schema_changed"]
    assert not compare([a, c], [c, b])["changes"]
    report = compare([a, c], [c])
    assert report["repeated_names"] == [{"name": "draw", "before": 2, "after": 1}]
    assert report["before"]["count"] == 2 and report["after"]["count"] == 1
    assert "required_removed" not in report["changes"][0]  # no guessed pairing


def test_qualified_names_keep_sources_distinct_and_report_collision_changes():
    a, b = [tool("draw", server=s, description="π") for s in ("first", "second")]
    forward, reverse = compare([a], [b, a]), compare([a, b], [a])
    assert forward["before"]["description_bytes"] == 2
    assert forward["changes"][0]["name"] == "mcp__second__draw"
    assert forward["changes"][0]["token_delta"] == -reverse["changes"][0]["token_delta"]
    assert forward["collision_changes"][0]["after"] == reverse["collision_changes"][0]["before"]
    assert reverse["collision_changes"][0]["after"] == []


@pytest.mark.parametrize("bad", [None, {}, {"tools": [], "nextCursor": "page2"}, {"result": {"tools": [], "nextCursor": "page2"}},
                                 {"error": {}, "tools": []}, [None], [tool("")], [tool("x", required="id")],
                                 [{"name": "x", "inputSchema": []}], [tool("x")] * 2001])
def test_incomplete_or_invalid_snapshots_cannot_be_mistaken_for_removals(bad):
    with pytest.raises(ValueError):
        compare_footprints(bad, [tool("existing")], count=len)


def test_api_is_admin_only_and_mcp_agrees_without_loading_the_connected_catalogue(monkeypatch):
    import routes.tool_registry_routes as routes
    from mcp_servers import harness_server

    def forbidden(*args, **kwargs):
        pytest.fail("A saved snapshot must not load a live catalogue")

    def deny(request):
        raise HTTPException(403)

    monkeypatch.setattr(routes, "get_mcp_manager", forbidden)
    monkeypatch.setattr(routes, "snapshot", forbidden)
    monkeypatch.setattr(harness_server, "_load_builtin_catalogue", forbidden)
    monkeypatch.setattr(routes, "require_admin", deny)
    app = FastAPI()
    app.include_router(routes.setup_tool_registry_routes())
    client = TestClient(app)
    path = "/api/tools/footprint/compare"
    pair = {"before": [tool("a")], "after": []}
    assert client.post(path, json=pair).status_code == 403
    monkeypatch.setattr(routes, "require_admin", lambda request: None)
    response = client.post(path, json=pair)
    assert response.status_code == 200 and response.json() == harness_server._tool_footprint({"compare": pair})
    assert client.post(path, json={"after": []}).status_code == 422
    assert "error" in harness_server._tool_footprint({"compare": {}})
    assert "error" in harness_server._tool_footprint({"compare": pair, "tools": []})
