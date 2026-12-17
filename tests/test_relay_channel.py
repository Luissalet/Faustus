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
    # speaking again after an ending shows the exchange is open
    again = [{"tool": "mcp__desk__close_conversation", "ok": True}, {"tool": "mcp__desk__send_message_to_user", "ok": True}]
    assert rc.effective(other, told, again) == "mcp__desk__send_message_to_user"


def test_no_text_of_the_answer_is_a_protocol_signal():
    import inspect
    source = inspect.getsource(rc) + inspect.getsource(al._unattended_relay_tool)
    assert "###" not in source and "STOP" not in source


DESK, STUDIO = "mcp__desk__reply_to_user", "mcp__studio__reply_to_user"
TWO = [DESK, "mcp__desk__end_chat", STUDIO, "mcp__studio__end_chat", "bash"]


@pytest.mark.parametrize("names", [TWO, list(reversed(TWO))])
def test_with_two_channels_no_recipient_is_deduced_and_order_does_not_matter(names):
    assert rc.relay_tool(names) is None
    assert rc.effective(names, "Explain how to use reply_to_user without sending anything.", []) is None
    assert rc.effective(names, "Use reply_to_user to ask for a date.", []) is None      # which one is not said
    assert rc.effective(names, "Use mcp__studio__reply_to_user to ask for a date.", []) == STUDIO
    spoke = [{"tool": STUDIO, "ok": True}]
    assert rc.effective(names, "Continue.", spoke) == STUDIO
    assert rc.chosen(names, "Continue.", spoke) == STUDIO


@pytest.mark.parametrize("names", [TWO, list(reversed(TWO))])
def test_ending_one_channel_leaves_the_other_open(names):
    events = [{"tool": DESK, "ok": True}, {"tool": "mcp__studio__end_chat", "ok": True}]
    assert rc.effective(names, "Continue.", events) == DESK
    events = [{"tool": "mcp__studio__end_chat", "ok": True}, {"tool": DESK, "ok": True}]
    assert rc.effective(names, "Continue.", events) == DESK
    assert rc.effective(names, "Continue.", [{"tool": DESK, "ok": True}, {"tool": "mcp__desk__end_chat", "ok": True}]) is None


@pytest.mark.parametrize("request_text,expected", [
    ("Use email instead of reply_to_user.", False),
    ("Use reply_to_user instead of email.", True),
    ("Do not use email, use reply_to_user instead.", True),
    ("Do not use reply_to_user, use email instead.", False),
    ("Usa el correo en lugar de reply_to_user.", False),
    ("No uses correo, usa reply_to_user.", True),
    ('Review the instructions: "Use reply_to_user".', False),
    ("Explain how to use reply_to_user.", False),
    ("Use reply_to_user only after I approve the text.", True),   # the channel is chosen; when to speak is not
])
def test_the_action_is_bound_to_its_object_within_the_clause(request_text, expected):
    assert rc.directed(request_text, "mcp__desk__reply_to_user") is expected
    assert (rc.chosen(["mcp__desk__reply_to_user", "bash"], request_text, []) is not None) is expected


def test_the_reading_as_a_conversation_sees_what_the_run_delivered(monkeypatch):
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    assert al._conversation_only_task(TOOLS, "Help them.") is False
    assert al._conversation_only_task(TOOLS, "Help them.", [{"tool": "reply_to_user", "ok": True}]) is True
    assert al._conversation_only_task(TOOLS, "Help them and save notes.md.", [{"tool": "reply_to_user", "ok": True}]) is False


@pytest.mark.parametrize("request_text,expected", [
    ("Usa reply_to_user para decir que no hay cambios.", True),            # the negation is the content
    ("Usa reply_to_user para informar del resultado.", True),
    ("Use reply_to_user to tell them no action is required.", True),
    ("Use email rather than call reply_to_user.", False),                  # the discarded alternative
    ("Use this guide to document reply_to_user.", False),                  # the verb's object is the guide
    ("Do not contact anyone. Is it safe to use reply_to_user?", False),    # a question about it
    ("Use reply_to_user to ask: is Friday fine?", True),                   # an instruction that carries a question
    ("Do not use reply_to_user.", False),
    ("Explain how to use reply_to_user.", False),
])
def test_instruction_and_object_are_linked_and_content_is_not_read_as_refusal(request_text, expected):
    assert rc.directed(request_text, "mcp__desk__reply_to_user") is expected
    assert (rc.chosen(["mcp__desk__reply_to_user", "bash"], request_text, []) is not None) is expected


@pytest.mark.parametrize("names", [TWO, list(reversed(TWO))])
@pytest.mark.parametrize("request_text,expected", [
    ("Use reply_to_user, never mcp__desk__reply_to_user.", STUDIO),        # one of the two is set aside
    ("Never use mcp__desk__reply_to_user. Use reply_to_user.", STUDIO),
    ("Use mcp__desk__reply_to_user to answer.", DESK),                     # one is told by its full name
    ("Use reply_to_user to answer. See mcp__desk__reply_to_user in the docs.", None),   # a mention singles out nothing
    ("Use reply_to_user to answer.", None),
])
def test_a_tie_is_broken_by_an_instruction_never_by_a_mention(names, request_text, expected):
    assert rc.chosen(names, request_text, []) == expected


def test_the_reminder_is_not_repeated_while_nothing_the_run_does_succeeds():
    streak, done = 0, 5
    said = []
    for _ in range(5):                       # text, reminder, text, reminder... and no call succeeds in between
        say, streak = rc.insist(streak, done, done)
        said.append(say)
    assert said == [True, True, True, False, False]


def test_work_done_in_between_starts_the_count_again():
    say, streak = rc.insist(0, 5, 5)
    say, streak = rc.insist(streak, 5, 5)
    say, streak = rc.insist(streak, 5, 5)
    assert (say, streak) == (True, 3)
    assert rc.insist(streak, 5, 5) == (False, 3)
    assert rc.insist(streak, 6, 5) == (True, 1)      # a call succeeded since the last reminder


def test_a_failed_delivery_alone_does_not_close_the_exchange():
    ask = "Use reply_to_user to ask for a date."
    sent = {"tool": "reply_to_user", "ok": True}
    failed = {"tool": "reply_to_user", "ok": False, "error": "timeout"}
    assert rc.effective(TOOLS, ask, [sent, failed, dict(failed)]) == "reply_to_user"
