"""A system prompt that does not fit is shortened only as far as needed, and keeps the notes of the turn."""
from src.context_compactor import trim_for_context
from src.model_context import estimate_tokens

RULES = "You are the assistant of this house. " + "Rule about tools and files. " * 900
NOTE = "This project comes from https://example.org/acme/widgets, version 4.2."


def _prompt(turns=0):
    past = []
    for i in range(turns):
        past += [{"role": "user", "content": f"question {i} " + "word " * 300},
                 {"role": "assistant", "content": f"answer {i} " + "word " * 300}]
    return [{"role": "system", "content": RULES + "\n" + NOTE}, *past, {"role": "user", "content": "What changed?"}]


def test_a_prompt_slightly_too_long_loses_little_and_keeps_the_note():
    messages = _prompt()
    window = int(estimate_tokens(messages) * 0.9)
    out = trim_for_context(messages, window, reserve_tokens=0)
    system = out[0]["content"]
    assert system.startswith("You are the assistant of this house.")
    assert NOTE in system
    assert len(system) > len(RULES) * 0.8
    assert estimate_tokens(out) <= window


def test_a_long_conversation_fills_the_window_and_the_note_stays():
    messages = _prompt(turns=12)
    window = int(estimate_tokens(messages[:1]) * 0.6)
    out = trim_for_context(messages, window, reserve_tokens=0)
    assert estimate_tokens(out) <= window
    assert NOTE in out[0]["content"]
    assert estimate_tokens(out) > window * 0.85
    assert out[-1]["content"] == "What changed?"
