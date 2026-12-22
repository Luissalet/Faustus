"""The copilot's tools for pausing a turn and for the messages that wait for it."""
import asyncio
import json

import httpx
import pytest

from mcp_servers import hoard_copilot_server as srv


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body, request.headers.get("X-Odysseus-Run-Id")))
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(srv.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(answer), timeout=kw.get("timeout")))
    monkeypatch.setenv("FAUSTUS_URL", "http://faustus.test")
    monkeypatch.delenv("FAUSTUS_TOKEN_FILE", raising=False)
    return calls


def _call(name, **arguments):
    return json.loads(asyncio.run(srv.call_tool(name, arguments))[0].text)


def test_pause_names_the_exact_turn(sent):
    assert _call("hoard_turn_pause", session_id="a/b", run_id="r1") == {"ok": True}
    method, path, body, run = sent[0]
    assert (method, path, body, run) == ("POST", "/api/chat/pause/a/b", {}, "r1")


def test_a_message_waits_unless_it_is_told_to_steer(sent):
    _call("hoard_message_queue", session_id="s", text="and then the tests")
    _call("hoard_message_queue", session_id="s", text="now", mode="steer", run_id="r2")
    assert sent == [
        ("POST", "/api/chat/steer/s", {"text": "and then the tests", "mode": "queue"}, None),
        ("POST", "/api/chat/steer/s", {"text": "now", "mode": "steer"}, "r2"),
    ]


def test_receipts_are_read_and_taken_back(sent):
    _call("hoard_message_receipts", session_id="s")
    _call("hoard_message_take_back", receipt_id="abc")
    assert [(m, p) for m, p, _b, _r in sent] == [
        ("GET", "/api/chat/steer/s/receipts"), ("DELETE", "/api/chat/steer/receipt/abc")]
