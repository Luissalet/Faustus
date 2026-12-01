"""Native Ollama: a clean EOF before `done: true` is an incomplete stream."""
import asyncio
import json

import pytest

from src import llm_core


class _Resp:
    status_code = 200
    headers = {}

    def __init__(self, lines):
        self._lines = lines

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return b""


class _Ctx:
    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return _Resp(self._lines)

    async def __aexit__(self, *a):
        return False


class _Client:
    def __init__(self, lines):
        self.lines = lines
        self.calls = 0

    def stream(self, method, url, **kw):
        self.calls += 1
        return _Ctx(self.lines)


def _run(monkeypatch, lines):
    client = _Client(lines)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda u: False)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "get_context_length", lambda u, m: 32768)
    monkeypatch.setattr(llm_core, "_ollama_model_caps", lambda *a: None)

    async def go():
        return [c async for c in llm_core.stream_llm(
            "https://ollama.com/api", "kimi-k2", [{"role": "user", "content": "hi"}])]
    return asyncio.run(go())


def _record(content, **extra):
    return json.dumps({"model": "kimi-k2", "message": {"role": "assistant", "content": content}, **extra})


def test_eof_before_done_record_is_incomplete(monkeypatch):
    chunks = _run(monkeypatch, [_record("Primera parte"), _record("segunda")[:20]])
    assert any("transport.incomplete_stream" in c for c in chunks), chunks
    assert not any(c.startswith("data: [DONE]") for c in chunks)


def test_done_record_still_completes(monkeypatch):
    chunks = _run(monkeypatch, [_record("Hola"), _record("", done=True, done_reason="stop")])
    assert not any("transport.incomplete_stream" in c for c in chunks), chunks
    assert any(c.startswith("data: [DONE]") for c in chunks)
