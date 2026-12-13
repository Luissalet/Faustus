"""Compound browser reads through Reach, the native agent and MCP."""
import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.reach_routes import setup_reach_routes
from src.agent_tools.reach_tools import ReachBrowserTool
from src.constants import MAX_OUTPUT_CHARS
from src.reach.browser import BrowserRequest
from src.reach import page_extract as page

ARGS = dict(action="extract", url="https://news.example/list?token=private", selector="article h2", wait_for="#ready")


@pytest.fixture
def visit(monkeypatch):
    seen = []
    data = SimpleNamespace(events=seen, rows=["A", "B", "B"], status=200, error=None, marker="")

    def goto(url, **kw):
        seen.append(("goto", url))
        assert kw["wait_until"] == "domcontentloaded" and 0 < kw["timeout"] <= 25000
        return SimpleNamespace(status=data.status)

    def wait(script, *, arg, timeout):
        seen.append(("wait", arg))
        assert script == page._READ and 0 < timeout <= 25000
        if data.error:
            raise data.error
        return SimpleNamespace(json_value=lambda: dict(
            url="https://news.example/archive?token=private#state", title="News", rows=data.rows,
            pageText=data.marker, truncated=False))

    @contextmanager
    def opened(headless):
        assert headless
        tab = SimpleNamespace(goto=goto, wait_for_function=wait, close=lambda: seen.append("closed"))
        yield SimpleNamespace(new_page=lambda: tab)

    @contextmanager
    def lane(url, purpose):
        seen.append("lane")
        try:
            yield
        finally:
            seen.append("released")

    def browser(owner, profile):
        seen.append((owner, profile))
        return SimpleNamespace(browser_session=opened)

    monkeypatch.setattr(page.safety, "check_url", lambda *a: None)
    monkeypatch.setattr(page, "browser_for", browser)
    monkeypatch.setattr(page.browser_lanes, "read_lane", lane)
    monkeypatch.setattr("core.middleware.auth_disabled", lambda: True)
    monkeypatch.setattr("routes.reach_routes.effective_user", lambda r: "alice")
    app = FastAPI()
    app.include_router(setup_reach_routes())
    with TestClient(app) as client:
        data.post = lambda **changes: client.post("/api/reach/browser", json={**ARGS, **changes})
        yield data


def test_one_visit_then_only_changes_and_duplicate_positions(visit):
    original = visit.post().json()
    assert original["view"] == "full" and original["untrusted_content"]
    assert original["url"] == "https://news.example/archive" and "private" not in json.dumps(original)
    assert visit.events == ["lane", ("alice", "research"), ("goto", ARGS["url"]),
                            ("wait", {"selector": "article h2", "wait": "#ready"}), "closed", "released"]
    same = visit.post(since=original["revision"]).json()
    assert same["view"] == "unchanged" and not same["items"]
    visit.rows = ["B", "C", "A"]
    changes = visit.post(since=original["revision"]).json()
    assert changes["view"] == "changes" and changes["items"] == [{"position": 2, "text": "C"}]
    assert changes["removed"] == [3]
    assert changes["moved"] == [{"from": 2, "to": 1}, {"from": 1, "to": 3}]
    visit.rows = []
    empty = visit.post(since=changes["revision"]).json()
    assert empty["removed"] == [1, 2, 3] and empty["items"] == []


def test_reference_is_scoped_and_missing_reference_reads_in_full(visit):
    baseline = visit.post().json()["revision"]
    for change in ({"selector": "h2"}, {"wait_for": "main"}, {"profile": "other"},
                   {"url": "https://news.example/list?token=other"}, {"since": "0"*64}):
        result = visit.post(**{"since": baseline, **change}).json()
        assert result["view"] == "full" and len(result["items"]) == 3
    args = json.dumps({**ARGS, "since": baseline})
    for user, view in (("alice", "unchanged"), ("bob", "full")):
        reply = asyncio.run(ReachBrowserTool().execute(args, {"owner": user}))
        assert reply["exit_code"] == 0 and reply["untrusted_content"]
        assert json.loads(reply["output"])["view"] == view


def test_partial_results_never_become_a_change_baseline(visit):
    visit.rows = ['"\n' * 11000]
    result = visit.post().json()
    assert result["truncated"] and "revision" not in result and result["items"]
    assert len(json.dumps(result, ensure_ascii=False)) <= MAX_OUTPUT_CHARS


def test_errors_release_lane_and_do_not_reveal_query(visit):
    visit.error = TimeoutError(ARGS["url"])
    response = visit.post()
    assert response.status_code == 400 and "timed out" in response.text and "private" not in response.text
    assert visit.events[-2:] == ["closed", "released"]
    visit.error = None
    visit.status = 404
    assert visit.post().status_code == 400 and visit.events[-2:] == ["closed", "released"]
    visit.status = 200
    visit.marker = "please sign in to continue"
    assert "restricted page" in visit.post().text


def test_request_validation_and_profile_queue_prevent_unwanted_visit(visit, monkeypatch):
    for change in ({"action": "read"}, {"since": "bad"}, {"url": ""}, {"selector": ""}):
        assert visit.post(**change).status_code == 422
    cancel = SimpleNamespace(is_set=lambda: True)
    with pytest.raises(ValueError, match="cancelled"):
        page.browse_and_extract(BrowserRequest(**ARGS), _cancel=cancel)
    monkeypatch.setattr(page.safety, "check_url", lambda *a: "blocked")
    assert visit.post().status_code == 400 and not visit.events


@pytest.mark.asyncio
async def test_mcp_posts_one_compound_action(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp_servers import research_prune_server as server
    seen = []
    for key in ("FAUSTUS_TOKEN", "FAUSTUS_TOKEN_FILE", "FAUSTUS_INTERNAL_TOOL_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FAUSTUS_INTERNAL_API_URL", "http://local.test")

    def handle(request):
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"items": [{"position": 1, "text": "First"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    async with create_connected_server_and_client_session(server.server) as client:
        assert "browse_and_extract" in {tool.name for tool in (await client.list_tools()).tools}
        assert not seen
        result = await client.call_tool("browse_and_extract", {k: v for k, v in ARGS.items() if k != "action"})
        assert not result.isError and json.loads(result.content[0].text)["items"][0]["text"] == "First"
        assert seen == [("POST", "/api/reach/browser", ARGS)]
