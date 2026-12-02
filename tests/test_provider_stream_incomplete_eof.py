"""Provider streams require their explicit completion event to succeed."""

import json

import pytest

from tests.test_llm_core_streaming_retries import _drive, _events, _Resp, _StreamCtx


ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
SUBSCRIPTION_URL = "https://chatgpt.com/backend-api/codex/responses"
DONE = "data: [DONE]\n\n"
TEXT = "The answer is still streaming."


def _feed(monkeypatch, url, events):
    lines = ["data: " + json.dumps(event) for event in events]
    client, chunks = _drive(monkeypatch, [_StreamCtx(resp=_Resp(lines=lines))], url=url)
    assert client.calls == 1
    return chunks


def _assert_incomplete(chunks, *, partial):
    assert DONE not in chunks
    assert chunks[-1].startswith("event: error\n")
    expected = {
        "error": "The model stream ended before its completion signal",
        "status": 502,
        "error_class": "transport.incomplete_stream",
        "attempts": 1,
        "retryable": False,
        "fallback_eligible": False,
    }
    if partial:
        expected["partial"] = True
    assert _events(chunks[-1:]) == [expected]


@pytest.mark.parametrize("url, text_delta, completion", [
    pytest.param(
        ANTHROPIC_URL,
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": TEXT}},
        {"type": "message_stop"},
        id="anthropic",
    ),
    pytest.param(
        SUBSCRIPTION_URL,
        {"type": "response.output_text.delta", "delta": TEXT},
        {"type": "response.completed", "response": {"status": "completed"}},
        id="subscription",
    ),
])
@pytest.mark.parametrize("state", ["empty", "partial", "complete"])
def test_provider_requires_completion_signal(monkeypatch, url, text_delta, completion, state):
    events = [] if state == "empty" else [text_delta]
    if state == "complete":
        events.append(completion)
    chunks = _feed(monkeypatch, url, events)
    if events:
        assert _events(chunks[:1]) == [{"delta": TEXT}]
    if state == "complete":
        assert _events(chunks) == [{"delta": TEXT}]
        assert chunks[-1] == DONE
        assert chunks.count(DONE) == 1
    else:
        _assert_incomplete(chunks, partial=bool(events))


def test_anthropic_eof_marks_streamed_thinking_as_partial(monkeypatch):
    chunks = _feed(monkeypatch, ANTHROPIC_URL, [
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "thinking_delta", "thinking": TEXT}},
    ])
    assert _events(chunks[:1]) == [{"delta": TEXT, "thinking": True}]
    _assert_incomplete(chunks, partial=True)


@pytest.mark.parametrize("complete", [False, True])
def test_anthropic_tool_calls_require_completion_signal(monkeypatch, complete):
    events = [
        {"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "call-1", "name": "inspect", "input": {},
        }},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": '{"id": 1}'}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
    ]
    if complete:
        events.append({"type": "message_stop"})
    chunks = _feed(monkeypatch, ANTHROPIC_URL, events)
    if complete:
        assert _events(chunks) == [{"type": "tool_calls", "calls": [
            {"id": "call-1", "name": "inspect", "arguments": '{"id": 1}'},
        ]}]
        assert chunks[-1] == DONE
    else:
        assert not any(event.get("type") == "tool_calls" for event in _events(chunks))
        _assert_incomplete(chunks, partial=True)


def test_anthropic_gateway_eof_after_stop_reason_closes_text_reply(monkeypatch):
    chunks = _feed(monkeypatch, ANTHROPIC_URL, [
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": TEXT}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 4}},
    ])
    assert _events(chunks[:1]) == [{"delta": TEXT}]
    assert chunks[-1] == DONE
    assert chunks.count(DONE) == 1
    assert not any(event.get("error_class") for event in _events(chunks))


def test_subscription_incomplete_status_is_a_terminal_event(monkeypatch):
    chunks = _feed(monkeypatch, SUBSCRIPTION_URL, [
        {"type": "response.output_text.delta", "delta": TEXT},
        {"type": "response.incomplete", "response": {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13},
        }},
    ])
    assert _events(chunks[:1]) == [{"delta": TEXT}]
    assert chunks[-1] == DONE
    assert not any(event.get("error_class") for event in _events(chunks))


OLLAMA_URL = "https://ollama.com/api"


@pytest.mark.parametrize("primary", [OLLAMA_URL, ANTHROPIC_URL, SUBSCRIPTION_URL],
                         ids=["ollama", "anthropic", "subscription"])
@pytest.mark.parametrize("fallback_on_empty", [True, False])
def test_empty_eof_moves_to_next_candidate_only_with_fallback_on_empty(
        monkeypatch, primary, fallback_on_empty):
    import asyncio
    from src import llm_core
    from tests.test_llm_core_streaming_retries import _SeqClient

    alternate = "https://api.example-stream-retry.test/v1/chat/completions"
    client = _SeqClient([
        _StreamCtx(resp=_Resp(lines=[])),
        _StreamCtx(resp=_Resp(lines=[
            'data: {"choices":[{"index":0,"delta":{"content":"From the alternate"}}]}',
            "data: [DONE]",
        ])),
    ])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda *a: False)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "get_context_length", lambda *a: 32768)
    monkeypatch.setattr(llm_core, "_ollama_model_caps", lambda *a: None)

    async def run():
        return [chunk async for chunk in llm_core.stream_llm_with_fallback(
            [(primary, "primary", {}), (alternate, "alternate", {})],
            [{"role": "user", "content": "hi"}],
            hedge=False, fallback_statuses={502, 503}, fallback_on_empty=fallback_on_empty,
        )]

    chunks = asyncio.run(run())
    if fallback_on_empty:
        assert client.calls == 2, (client.calls, chunks)
        assert any(event.get("delta") == "From the alternate" for event in _events(chunks))
        assert DONE in chunks
    else:
        assert client.calls == 1, (client.calls, chunks)
        assert not any(event.get("delta") for event in _events(chunks))
