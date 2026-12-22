"""In the middle of a turn, what does not fit gives way before what the person asked."""
import json

from src.context_compactor import estimate_tokens, trim_for_context


def _call(ident, name="docs_list"):
    return {"role": "assistant", "content": None, "tool_calls": [{"id": ident, "type": "function", "function": {"name": name, "arguments": "{}"}}]}


def _turn(result, *, before=()):
    return [{"role": "system", "content": "You are an assistant. " + "Rule. " * 3000}, *before,
            {"role": "user", "content": "¿Hasta cuándo tengo contrato en la nave?"},
            _call("c1", "lookup_tools"), {"role": "tool", "tool_call_id": "c1", "content": result}]


def test_a_long_result_is_shortened_and_the_request_stays():
    out = trim_for_context(_turn(json.dumps({"tools": ["x" * 90] * 400})), 6000, 1024)
    assert estimate_tokens(out) <= 6000 - 1024
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool"]
    assert out[1]["content"].endswith("la nave?") and out[2]["tool_calls"][0]["id"] == out[3]["tool_call_id"] == "c1"
    assert len(out[3]["content"]) > 2000


def test_older_rounds_go_first_and_the_rest_keep_their_order():
    middle = [message for n in range(8) for message in (_call(f"m{n}"), {"role": "tool", "tool_call_id": f"m{n}", "content": "y" * 3000})]
    messages = _turn("done", before=({"role": "user", "content": "Hola"}, {"role": "assistant", "content": "Hola"}))
    messages = messages[:4] + middle + messages[4:]
    out = trim_for_context(messages, 6000, 1024)
    assert estimate_tokens(out) <= 6000 - 1024
    roles = [m["role"] for m in out]
    assert out[roles.index("user")]["content"].startswith("¿Hasta") and out[-1]["content"] == "done"
    answered = [m["tool_call_id"] for m in out if m["role"] == "tool"]
    assert answered[-1] == "c1" and answered[:-1] == [f"m{n}" for n in range(8 - len(answered) + 1, 8)]


def test_what_fits_is_not_touched():
    messages = _turn("ok")
    assert trim_for_context(messages, 200000, 1024) == messages


def test_a_note_of_the_loop_after_the_result_does_not_take_its_place():
    note = {"role": "user", "content": "[Runtime] Answer in Spanish.", "_agent_injected": True}
    out = trim_for_context([*_turn(json.dumps({"tools": ["x" * 90] * 400})), note], 6000, 1024)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "user"] and out[1]["content"].endswith("la nave?")
