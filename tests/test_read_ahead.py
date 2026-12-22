"""The last request of a chat, sent again while the person writes (src/read_ahead.py)."""
import asyncio
import json

import httpx
import pytest

from src import llm_core, read_ahead

URL = "http://10.0.0.5:8000/v1/chat/completions"
LONG = "a line of a long conversation. " * 1000


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    read_ahead.reset_for_tests()
    monkeypatch.setattr(llm_core, "is_sparks_url", lambda url: False)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda url: False)
    yield
    read_ahead.reset_for_tests()


def payload(text=LONG, tools=True, **more):
    out = {"model": "m", "stream": True, "stream_options": {"include_usage": True}, "max_tokens": 9000,
           "messages": [{"role": "system", "content": "Rules."}, {"role": "user", "content": text}], **more}
    if tools:
        out["tools"] = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
    return out


def server(monkeypatch, wait=None, status=200):
    """A model's server that keeps what it is sent."""
    got = []

    async def answer(request):
        got.append((json.loads(request.content), dict(request.headers)))
        if wait is not None:
            await wait.wait()
        return httpx.Response(status, json={"choices": [], "usage": {
            "prompt_tokens": 9000, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 12}}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    return got


def later(monkeypatch, seconds=read_ahead.FRESH_S + 1):
    now = read_ahead.time.monotonic
    monkeypatch.setattr(read_ahead.time, "monotonic", lambda: now() + seconds)


async def done():
    while read_ahead._tasks:
        await asyncio.gather(*list(read_ahead._tasks), return_exceptions=True)
        await asyncio.sleep(0)


def test_the_same_request_goes_again_with_room_for_one_token(monkeypatch):
    got = server(monkeypatch)
    sent = payload(chat_template_kwargs={"enable_thinking": True})

    async def run():
        read_ahead.remember("chat", URL, "m", {"Authorization": "Bearer x"}, sent)
        assert read_ahead.begin("chat") == "fresh"          # the server has just read it
        later(monkeypatch)
        assert read_ahead.begin("chat") == "reading"
        await done()
        assert read_ahead.begin("chat") == "fresh"          # and once is enough
    asyncio.run(run())
    (body, headers), = got
    assert body["messages"] == sent["messages"] and body["tools"] == sent["tools"]
    assert body["chat_template_kwargs"] == {"enable_thinking": True}     # it is part of the prompt
    assert body["max_tokens"] == 1 and body["stream"] is False and "stream_options" not in body
    assert headers["authorization"] == "Bearer x"
    assert sent["max_tokens"] == 9000 and sent["stream"] is True         # the turn's own request is not touched


def test_one_at_a_time_and_a_failure_leaves_no_mark(monkeypatch):
    async def run():
        gate = asyncio.Event()
        got = server(monkeypatch, wait=gate, status=500)
        for chat in ("one", "two"):
            read_ahead.remember(chat, URL, "m", {}, payload())
        later(monkeypatch)
        assert read_ahead.begin("one") == "reading"
        await asyncio.sleep(0.05)
        assert read_ahead.begin("two") == "busy"
        gate.set()
        await done()
        assert read_ahead.begin("two") == "reading"
        await done()
        assert len(got) == 2
    asyncio.run(run())


def test_what_is_kept(monkeypatch):
    read_ahead.remember("short", URL, "m", {}, payload("Hello."))
    assert "short" not in read_ahead._last                               # read in no time: not worth it
    read_ahead.remember("chat", URL, "m", {}, payload())
    read_ahead.remember("chat", URL, "m", {}, payload("Give it a title.", tools=False))
    assert read_ahead._last["chat"]["body"]["messages"][1]["content"] == LONG
    read_ahead.remember("chat", URL, "m", {}, payload("Everything was compacted."))
    assert "chat" not in read_ahead._last                                # the old one is no longer its beginning
    for n in range(read_ahead.KEEP_CHATS + 3):
        read_ahead.remember(f"c{n}", URL, "m", {}, payload())
    assert len(read_ahead._last) == read_ahead.KEEP_CHATS and "c0" not in read_ahead._last
    read_ahead.forget("c5")
    assert "c5" not in read_ahead._last


def test_off_keeps_nothing(monkeypatch):
    monkeypatch.setattr(read_ahead, "_enabled", lambda: False)
    read_ahead.remember("chat", URL, "m", {}, payload())
    assert not read_ahead._last and read_ahead.begin("chat") == "off"


def test_in_the_queue_nobody_waits_for_it(monkeypatch):
    got = server(monkeypatch)
    monkeypatch.setattr(llm_core, "is_sparks_url", lambda url: True)

    async def run():
        read_ahead.remember("chat", URL, "m", {}, payload())
        later(monkeypatch)
        assert read_ahead.begin("chat") == "reading"
        await done()
    asyncio.run(run())
    (_, headers), = got
    assert headers["x-hoard-class"] == "back" and headers["x-hoard-fresh"] == "1"


def test_only_a_server_of_ones_own_is_remembered(monkeypatch):
    kept = []
    monkeypatch.setattr(read_ahead, "remember", lambda session, url, *rest: kept.append(url))

    class Stop(Exception):
        pass

    def no_network(*args, **kwargs):
        raise Stop
    monkeypatch.setattr(llm_core, "_dump_stream_payload", no_network)
    monkeypatch.setattr(llm_core, "_apply_verified_engine_controls", lambda *a, **k: None)

    async def ask(url):
        try:
            async for _ in llm_core._stream_llm_inner(url, "m", [{"role": "user", "content": LONG}], session_id="chat"):
                pass
        except Stop:
            pass
    for url in ("https://api.openai.com/v1/chat/completions", URL):
        asyncio.run(ask(url))
    assert kept == [URL]
