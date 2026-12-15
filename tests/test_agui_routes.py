"""AG-UI 1.0 façade: Faustus turn events become a well-formed AG-UI run."""
from __future__ import annotations

import asyncio
import json

import pytest

from routes import agui_routes as a


def _frames(events):
    return "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"


def _run(events, split=7):
    raw = _frames(events)

    async def chunks():
        for i in range(0, len(raw), split):
            yield raw[i:i + split].encode()

    async def collect():
        return [json.loads(s[6:]) async for s in a.translate_stream(chunks(), a.Translator("t1", "r1"))]

    return asyncio.run(collect())


def _assert_well_formed(events):
    """The sequencing rules a strict AG-UI client enforces."""
    assert events[0]["type"] == "RUN_STARTED" and events[0]["threadId"] == "t1" and events[0]["runId"] == "r1"
    assert events[0]["protocolVersion"] == "1.0"
    assert events[-1]["type"] in ("RUN_FINISHED", "RUN_ERROR")
    open_msgs, open_calls, open_reasoning = set(), set(), set()
    for e in events[1:-1]:
        t = e["type"]
        assert all(v is not None for v in e.values()), e
        if t == "TEXT_MESSAGE_START":
            assert e["messageId"] not in open_msgs; open_msgs.add(e["messageId"])
        elif t == "TEXT_MESSAGE_CONTENT":
            assert e["messageId"] in open_msgs and e["delta"]
        elif t == "TEXT_MESSAGE_END":
            open_msgs.remove(e["messageId"])
        elif t == "TOOL_CALL_START":
            assert e["toolCallId"] not in open_calls; open_calls.add(e["toolCallId"])
        elif t == "TOOL_CALL_ARGS":
            assert e["toolCallId"] in open_calls; json.loads(e["delta"])
        elif t == "TOOL_CALL_END":
            open_calls.remove(e["toolCallId"])
        elif t == "REASONING_START":
            open_reasoning.add(e["messageId"])
        elif t == "REASONING_END":
            open_reasoning.remove(e["messageId"])
        assert t not in ("RUN_STARTED", "RUN_FINISHED", "RUN_ERROR")
    assert not open_msgs and not open_calls and not open_reasoning


def test_text_and_reasoning():
    out = _run([{"delta": "let me think", "thinking": True}, {"delta": "Hel"}, {"delta": "lo"}])
    _assert_well_formed(out)
    assert "".join(e["delta"] for e in out if e["type"] == "TEXT_MESSAGE_CONTENT") == "Hello"
    assert [e["type"] for e in out if e["type"].startswith("REASONING_")][0] == "REASONING_START"
    assert out[-1]["outcome"] == {"type": "success"}


def test_tool_calls_and_results():
    out = _run([{"delta": "Looking"},
                {"type": "tool_start", "tool": "bash", "command": "ls", "call_id": "c1"},
                {"type": "tool_start", "tool": "read_file", "command": "/x", "call_id": "c2"},
                {"type": "tool_output", "tool": "bash", "output": "a\nb", "call_id": "c1"},
                {"type": "tool_output", "tool": "read_file", "output": {"x": 1}, "call_id": "c2"},
                {"delta": "Done."}])
    _assert_well_formed(out)
    results = {e["toolCallId"]: e["content"] for e in out if e["type"] == "TOOL_CALL_RESULT"}
    assert results == {"c1": "a\nb", "c2": '{"x": 1}'}
    assert [e["toolCallName"] for e in out if e["type"] == "TOOL_CALL_START"] == ["bash", "read_file"]


def test_approval_becomes_an_interrupt():
    out = _run([{"type": "tool_start", "tool": "bash", "command": "rm x", "call_id": "c9"},
                {"type": "ask_user", "data": {"kind": "tool_approval", "approval_id": "ap1", "tool": "bash", "call_id": "c9"}}])
    _assert_well_formed(out)
    outcome = out[-1]["outcome"]
    assert outcome["type"] == "interrupt"
    assert outcome["interrupts"][0]["id"] == "ap1" and outcome["interrupts"][0]["toolCallId"] == "c9"
    assert outcome["interrupts"][0]["reason"] == "tool_call"


def test_failure_and_stop():
    err = _run([{"delta": "oops"}, {"type": "error", "error": "model down"}])
    _assert_well_formed(err)
    assert err[-1] == {"type": "RUN_ERROR", "message": "model down"}
    stopped = _run([{"delta": "partial"}, {"type": "cancelled"}])
    assert stopped[-1]["outcome"] == {"type": "cancelled"}


def test_a_broken_stream_still_ends_with_a_terminal_event():
    async def chunks():
        yield b'data: {"delta": "half"}\n\n'
        raise ConnectionError("gone")

    async def collect():
        return [json.loads(s[6:]) async for s in a.translate_stream(chunks(), a.Translator("t1", "r1"))]

    out = asyncio.run(collect())
    _assert_well_formed(out)
    assert out[-1]["type"] == "RUN_ERROR"


def test_input_rules():
    with pytest.raises(a.InputError):
        a.validate_input({"threadId": 1, "runId": "r", "messages": []})
    with pytest.raises(a.InputError):
        a.validate_input({"threadId": "t", "runId": "r"})
    ok = a.validate_input({"threadId": "t", "runId": "r", "messages": [{"id": "m", "role": "user", "content": "hi"}]})
    assert a.latest_user_text(ok) == "hi"
    assert a.with_context("hi", [{"description": "city", "value": "Madrid"}]).startswith("Context from the application:\n- city: Madrid")
    assert a.resume_decision([{"interruptId": "ap1", "status": "resolved", "payload": {"approved": True}}]) == {"id": "ap1", "decision": "approve_task"}
    assert a.resume_decision([{"interruptId": "ap1", "status": "resolved", "payload": False}])["decision"] == "deny"
    assert a.resume_decision([{"interruptId": "ap1", "status": "cancelled"}])["decision"] == "deny"
    assert a.thread_session_id("u", "t") == a.thread_session_id("u", "t") != a.thread_session_id("v", "t")
