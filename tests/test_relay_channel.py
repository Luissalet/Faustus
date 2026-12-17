"""One decision about the channel to the person governs both the reminder that an
undelivered message goes through it and the reading of a request as a conversation."""
import pytest

import src.agent_loop as al
from src import relay_channel as rc

TOOLS = ["bash", "apply_patch", "reply_to_user", "end_chat"]


@pytest.mark.parametrize("request_text,expected", [
    ("Use reply_to_user to ask for a date.", True),
    ("Answer the person with `reply_to_user` until they have what they need.", True),
    ("Never call reply_to_user. Review the code and only report here.", False),
    ("Describe reply_to_user without contacting anyone.", False),
    ("Do not use reply_to_user for this; write the summary to notes.md.", False),
    ("Fix the parser and run the suite.", False),
    ('Summarise this README: "Call reply_to_user to answer the client."', False),
    ("Explain what this does:\n```\nUse reply_to_user to greet.\n```", False),
])
def test_what_counts_as_the_request_choosing_the_channel(request_text, expected, monkeypatch):
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    assert rc.directed(request_text, "reply_to_user") is expected
    assert (rc.effective(TOOLS, request_text, []) == "reply_to_user") is expected
    assert al._conversation_only_task(TOOLS, request_text) is expected


def test_delivery_through_the_channel_puts_it_in_effect_without_the_request_naming_it():
    assert rc.effective(TOOLS, "Help them.", []) is None
    assert rc.effective(TOOLS, "Help them.", [{"tool": "reply_to_user", "ok": False}]) is None
    assert rc.effective(TOOLS, "Help them.", [{"tool": "reply_to_user", "ok": True}]) == "reply_to_user"


def test_only_a_confirmed_ending_closes_the_exchange():
    ask = "Use reply_to_user to ask for a date."
    assert rc.effective(TOOLS, ask, [{"tool": "end_chat", "ok": False}]) == "reply_to_user"
    assert rc.effective(TOOLS, ask, [{"tool": "end_chat", "ok": True}]) is None
    other = ["mcp__desk__send_message_to_user", "mcp__desk__close_conversation"]
    told = "Call send_message_to_user for everything you say."
    assert rc.effective(other, told, []) == "mcp__desk__send_message_to_user"
    assert rc.effective(other, told, [{"tool": "mcp__desk__close_conversation", "ok": True}]) is None


def test_no_text_of_the_answer_is_a_protocol_signal():
    import inspect
    source = inspect.getsource(rc) + inspect.getsource(al._unattended_relay_tool)
    assert "###" not in source and "STOP" not in source
