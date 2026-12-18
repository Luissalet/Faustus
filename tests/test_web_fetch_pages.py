"""Clipped views are recoverable from the same web tool without repeating a fetch."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from src import web_fetch_pages as pages
from src.agent_tools import TOOL_HANDLERS, web_tools
from src.constants import MAX_OUTPUT_CHARS as CAP
from src.tool_schemas import function_call_to_tool_block

URL = "https://example.invalid/report"
CTX = {"owner": "reader", "session_id": "one", "project_id": "work"}


@pytest.fixture
def source(monkeypatch):
    pages.forget()
    state = SimpleNamespace(body="á🙂\n" * CAP + "END", shot="", hits=0, looks=0, extra={})

    def fetch(url, **kwargs):
        state.hits += 1
        return dict(content=state.body, title="Report", **state.extra)

    async def look(*args, **kwargs):
        state.looks += 1
        return SimpleNamespace(has_text=bool(state.shot), marker=lambda: "From capture",
                               text=state.shot, as_dict=lambda: {}), ""

    monkeypatch.setattr("src.search.content.fetch_webpage_content", fetch)
    monkeypatch.setattr(web_tools, "_look_at", look)
    monkeypatch.setattr(web_tools, "_look_setting", lambda: False)
    yield state
    pages.forget()


def call(ctx=CTX, url=URL, **args):
    block = function_call_to_tool_block("web_fetch", json.dumps(dict(args, url=url)))
    return asyncio.run(TOOL_HANDLERS[block.tool_type](block.content, ctx))


def test_native_dispatch_uses_the_project_of_the_current_turn(source, monkeypatch):
    from src import tool_execution

    def dispatch(project, **args):
        opts = {"harness_options": {"project_id": project}}
        monkeypatch.setattr(tool_execution, "get_active_turn_options", lambda: opts)
        block = function_call_to_tool_block("web_fetch", json.dumps(dict(args, url=URL)))
        return asyncio.run(tool_execution._direct_fallback(
            block.tool_type, block.content, session_id=CTX["session_id"], owner=CTX["owner"]))

    first = dispatch("current")
    assert dispatch("other", page_id=first["page_id"])["exit_code"] == 1
    result = dispatch("current", page_id=first["page_id"], query="END")
    assert result["found"] and source.hits == source.looks == 1


def test_original_unicode_text_survives_all_windows_and_another_fetch(source):
    original = source.body
    first = call()
    assert first["truncated"] and first["output_truncated"] and not first["download_truncated"]
    assert first["kept_bytes"] == len(first["output"].encode()) > len(first["output"])
    key = first["page_id"]
    assert key in first["output"] and first["output"].endswith(original[:first["next_offset"]])
    source.body = "other" * CAP
    assert call()["page_id"] != key
    recovered = ""
    while True:
        result = call(page_id=key, offset=len(recovered))
        assert result["untrusted_content"] and result["web_sources"][0]["url"] == URL
        assert len(result["output"]) <= CAP and result["end"] > result["offset"]
        recovered += result["output"].split("\n", 1)[1]
        if "next_offset" not in result:
            break
        assert len(recovered) == result["next_offset"]
    assert recovered == original and source.hits == source.looks == 2


def test_capture_reservation_cannot_silently_hide_a_tail(source):
    source.body = "a" * (CAP - 120) + "İ.[marked]+"
    source.shot = "picture" * 100
    out = call()
    assert out["body_truncated"] and not out["capture_truncated"] and out["truncated"]
    assert "marked" not in out["output"] and source.shot in out["output"]
    assert "page text omitted" in out["output"] and len(out["output"]) <= CAP
    hit = call(page_id=out["page_id"], query=".[MARKED]+")
    assert hit["match_offset"] == source.body.index(".[") and ".[marked]+" in hit["output"]
    assert not call(page_id=out["page_id"], query="^.*$")["found"]
    assert source.hits == source.looks == 1


def test_capture_alone_can_be_clipped_and_read_again(source):
    source.body = ""
    source.shot = "a" * CAP + "Last pixel"
    out = call()
    assert not out["body_truncated"] and out["capture_truncated"]
    tail = call(page_id=out["page_id"], offset=out["next_offset"])
    assert "Last pixel" in tail["output"] and "Screenshot interpretation" in tail["output"]
    assert tail["from_capture"] and tail["capture_start"] == 0
    assert source.looks == 1


def test_recovering_the_last_window_does_not_claim_a_complete_download(source):
    source.extra = dict(truncated=True, fetched_bytes=42000, total_bytes=50000)
    out = call()
    assert out["download_truncated"] and out["kept_bytes"] == 42000
    assert out["output"].startswith("[partial content:")
    last = call(page_id=out["page_id"], offset=len(source.body) - 3)
    assert last["truncated"] and not last["output_truncated"] and "Partial download" in last["output"]
    assert last["output"].endswith("END") and source.hits == 1
    miss = call(page_id=out["page_id"], query="missing")
    assert miss["truncated"] and not miss["found"] and not miss["output_truncated"]
    assert miss["kept_bytes"] == last["kept_bytes"] == 42000
    assert last["output_bytes"] == len(last["output"].encode())


def test_exact_preview_boundary_and_first_omitted_character(source):
    source.body = "x" * (CAP - len(f"# Report\nSource: {URL}\n\n"))
    exact = call()
    assert len(exact["output"]) == CAP and not exact["truncated"] and "page_id" not in exact
    source.body += "ñ"
    first = call()
    tail = call(page_id=first["page_id"], offset=first["next_offset"])
    assert tail["output"].split("\n", 1)[1] == source.body[first["next_offset"]:]
    assert source.hits == 2


@pytest.mark.parametrize("args", [{"offset": 1}, {"query": "news"}, {"page_id": None}])
def test_missing_id_does_not_trigger_a_fetch(source, args):
    assert call(**args)["exit_code"] == 1 and source.hits == 0


@pytest.mark.parametrize("change", [{"owner": "another"}, {"session_id": "two"}, {"project_id": "two"},
                                    {"session_id": ""}, {"disabled_tools": {"web_fetch"}},
                                    {"tool_policy": SimpleNamespace(blocks=lambda name: name == "web_fetch")}])
def test_access_is_scoped_and_never_retries_the_network(source, change):
    first = call()
    out = call(ctx=dict(CTX, **change), page_id=first["page_id"])
    assert out["exit_code"] == 1 and "output" not in out and source.hits == 1


@pytest.mark.parametrize("args", [{"offset": -1}, {"offset": 999999}, {"offset": True},
                                  {"query": ["x"]}, {"query": "x" * 513}, {"url": URL + "2"}])
def test_invalid_read_stays_local(source, args):
    first = call()
    assert call(page_id=first["page_id"], **args)["exit_code"] == 1 and source.hits == 1


@pytest.mark.parametrize("all_sessions", [True, False])
def test_delete_invalidates_ready_and_pending_fetches_even_when_id_is_reused(source, all_sessions):
    old = call()["page_id"]
    pending = pages.session(CTX)
    other = dict(CTX, session_id="other")
    second = call(ctx=other)["page_id"]
    pages.forget(None if all_sessions else CTX["session_id"])
    new = call()["page_id"]
    assert "page_id" not in pages.preview(pending, URL, "", source.body)
    assert call(page_id=old)["exit_code"] == 1 and call(page_id=new)["exit_code"] == 0
    assert call(ctx=other, page_id=second)["exit_code"] == int(all_sessions)
    assert source.hits == 3


def test_eviction_expiry_and_missing_session_make_no_false_promises(source, monkeypatch):
    monkeypatch.setattr(pages, "_MAX_BYTES", sys.getsizeof(source.body) + sys.getsizeof(URL))
    first = call()["page_id"]
    last = call()["page_id"]
    assert call(page_id=first)["exit_code"] == 1
    assert call(page_id=last)["exit_code"] == 0
    monkeypatch.setattr(pages, "_LIFETIME", 0)
    expired = call()["page_id"]
    assert call(page_id=expired)["exit_code"] == 1
    for ctx in ({}, CTX):
        source.body += "!"
        out = call(ctx=ctx)
        assert out["truncated"] and "page_id" not in out and "not retained" in out["output"]
    assert source.hits == 5


def test_browser_fallback_has_the_same_local_continuation(source, monkeypatch):
    source.extra = {"read_status": "blocked", "error": "blocked"}
    calls = []

    async def browser(name, args):
        calls.append(name)
        return {"stdout": source.body, "exit_code": 0}

    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: SimpleNamespace(call_tool=browser))
    out = call()
    assert out["read_with"] == "integrated_browser" and out["output_truncated"]
    assert call(page_id=out["page_id"], query="END")["found"]
    denied = call(ctx=dict(CTX, disabled_tools={"builtin_browser"}), page_id=out["page_id"])
    assert denied["exit_code"] == 1 and len(calls) == source.hits == 1
