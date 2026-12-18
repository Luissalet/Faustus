"""Availability can pause a reminder, never establish a successful delivery."""
import json

import pytest

from src import relay_channel as channel
from src.agent_harness import TurnLedger

RELAY = "mcp__desk__reply_to_user"
CHECK = "mcp__desk__observe"
END = "mcp__desk__end_chat"
TERMINAL = {"conversation_state": "ended"}


def schema(name, *fields):
    params = {"type": "object", "properties": {k: {"type": "string"} for k in fields}}
    return {"type": "function", "function": {"name": name, "parameters": params}}


CATALOG = [schema(RELAY, "text"), schema(CHECK), schema(END)]


def record(ledger, data=TERMINAL, name=CHECK, args="{}", **kwargs):
    result = {"exit_code": 0, "structured_content": data, **kwargs}
    return ledger.record(name, args, result)


def paused(ledger, catalog=CATALOG):
    return channel.pause_reminder(RELAY, ledger.events, ledger.notes, lambda: catalog)


@pytest.mark.parametrize("body", [
    TERMINAL, {"conversation_status": "CLOSED"}, {"conversation_accepting_messages": False},
    {"conversation": {"state": "terminated", "active": False}},
    {"result": {"conversation_active": False}}, {"result": json.dumps(TERMINAL)},
])
def test_observation_neither_delivers_nor_closes_and_is_not_resumed(body):
    ledger = TurnLedger()
    record(ledger, body)
    assert paused(ledger) and paused(ledger)
    assert ledger.notes.count("relay_pending") == 1
    assert not channel.closed(ledger.events, RELAY)
    assert not channel.delivered(ledger.events, RELAY)
    assert channel.effective([RELAY], "Use reply_to_user to ask for a date.", ledger.events) == RELAY
    snapshot = ledger.approval_evidence()
    assert "conversation_unavailable" not in snapshot and "paused_reminder" not in snapshot
    resumed = TurnLedger()
    resumed.restore_approval_evidence(snapshot)
    assert not paused(resumed) and not paused(TurnLedger())


@pytest.mark.parametrize("body", [
    None, {}, [], "closed", {"status": "closed"}, {"active": False},
    {"termination_reason": "ended"}, {"conversation_state": "paused"},
    {"conversation_active": 0}, {"conversation_active": "false"},
    {"conversation_status": "closed", "conversation_active": True},
    {"conversation": {"state": "closed", "id": "other"}},
    {"conversation_id": "old", **TERMINAL}, {"message": TERMINAL},
    {"result": '{"conversation_state":"open","conversation_state":"ended"}'},
    {"result": json.dumps(TERMINAL) + " trailing text"},
    {"result": " " * 4096 + json.dumps(TERMINAL)},
    {"result": "[" * 1800 + "]" * 1800},
    {"result": TERMINAL, "status": "open"},
])
def test_unrelated_or_ambiguous_evidence_is_ignored_even_with_convincing_text(body):
    ledger = TurnLedger()
    record(ledger, body, stdout=json.dumps(TERMINAL), output=json.dumps(TERMINAL))
    assert not paused(ledger) and "relay_pending" not in ledger.notes


@pytest.mark.parametrize("kwargs", [
    {"args": '{"id":"other"}'}, {"args": "invalid"}, {"exit_code": 1}, {"blocked": True},
    {"result_status": "failed"}, {"name": "mcp__other__observe"}, {"name": END},
])
def test_unrelated_or_unsuccessful_call_is_not_an_observation(kwargs):
    ledger = TurnLedger()
    record(ledger, **kwargs)
    assert not paused(ledger)


@pytest.mark.parametrize("catalog", [
    None, [], [schema(RELAY, "text")], CATALOG + [schema("mcp__desk__other")],
    CATALOG + [schema("mcp__desk__say_to_user", "text")],
    [schema(RELAY, "recipient", "text"), schema(CHECK)],
    [schema(RELAY, "message"), schema(CHECK, "thread")],
    [schema(RELAY, "message"), {"function": {"name": CHECK}}],
])
def test_ambiguous_or_addressable_channels_keep_the_reminder(catalog):
    ledger = TurnLedger()
    record(ledger)
    assert not paused(ledger, catalog)


@pytest.mark.parametrize("next_result", [
    {"data": {"conversation_active": True}}, {"data": {}}, {"exit_code": 1},
    {"name": "mcp__desk__other", "data": None},
    {"name": "mcp__desk__other__operation", "data": None},
])
def test_next_same_server_result_replaces_the_observation(next_result):
    ledger = TurnLedger()
    record(ledger)
    record(ledger, name="mcp__other__observe", data={})
    assert paused(ledger)
    record(ledger, **next_result)
    assert not paused(ledger)


def test_confirmed_delivery_after_a_pause_is_recorded():
    ledger = TurnLedger()
    record(ledger)
    assert paused(ledger)
    record(ledger, name=RELAY, args='{"text":"ok"}', data={})
    assert not paused(ledger) and "relay_resumed" in ledger.notes
    assert channel.delivered(ledger.events, RELAY) and not channel.closed(ledger.events, RELAY)


def test_observation_failure_cannot_drop_the_tool_receipt(monkeypatch):
    def broken(*args):
        raise ValueError("unavailable status")

    ledger = TurnLedger()
    monkeypatch.setattr(channel, "observe", broken)
    event = record(ledger)
    assert ledger.events == [event] and event["ok"] and not paused(ledger)


@pytest.mark.parametrize("data,is_error,expected", [
    (TERMINAL, False, True), (TERMINAL, True, False), (None, False, False),
])
def test_native_call_and_adapter_keep_structured_status_separate_from_text(data, is_error, expected):
    from src.tool_schemas import function_call_to_tool_block
    from test_mcp_structured_content import _call

    block = function_call_to_tool_block(CHECK, "{}")
    receipt = _call(data, text=json.dumps(TERMINAL), is_error=is_error)
    ledger = TurnLedger()
    ledger.record(block.tool_type, block.content, receipt)
    assert paused(ledger) is expected


@pytest.mark.parametrize("body,expected", [(TERMINAL, 0), ({"conversation_state": "open"}, 3)])
def test_headless_loop_only_pauses_the_delivery_reminder(monkeypatch, body, expected):
    from src import agent_harness, agent_loop
    from test_unattended_conversation import _patch_common, _run, _scripted, _text

    _patch_common(monkeypatch)
    ledger = TurnLedger()
    record(ledger, body)
    monkeypatch.setattr(agent_harness, "TurnLedger", lambda *args, **kwargs: ledger)
    monkeypatch.setattr(agent_loop, "_mcp_schemas", lambda: CATALOG)
    monkeypatch.setattr(agent_loop, "_unattended_relay_tool", lambda *args, **kwargs: RELAY)
    _scripted(monkeypatch, [_text("What time would be convenient?")])
    events = _run()
    assert sum(e.get("reason") == "undelivered_message" for e in events) == expected
    assert "relay_pending" in ledger.notes
    assert not channel.delivered(ledger.events, RELAY) and not channel.closed(ledger.events, RELAY)
