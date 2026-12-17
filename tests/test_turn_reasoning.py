"""The route's treatment of a turn's reasoning is measured on the server, and
follow-up rounds think when the prompt still carries it."""
import pytest

from src import round_reasoning as rr
from src import turn_reasoning as tr

BASE = "http://127.0.0.1:39171/v1/chat/completions"
MODEL = "some-served-model"
THINK = {"think": True, "reasoning_budget": 4096, "temperature": 0.4}


@pytest.fixture(autouse=True)
def clean():
    tr.reset_for_tests()
    yield
    tr.reset_for_tests()


def _carries(messages):
    return any("reasoning_content" in m for m in messages)


def tokenizer(renders):
    """A server with a chat tokenizer whose template does / does not render
    the reasoning of an earlier assistant message."""
    calls = []

    def post(url, body, timeout):
        calls.append(url)
        assert url == "http://127.0.0.1:39171/tokenize"
        assert body["chat_template_kwargs"] == {"enable_thinking": True}
        return {"count": 400 + (70 if renders and _carries(body["messages"]) else 0)}
    post.calls = calls
    return post


def test_a_template_that_renders_earlier_reasoning_is_measured_as_keeping_it():
    assert tr.measure(BASE, MODEL, post=tokenizer(True)) is True
    assert tr.measure(BASE, MODEL, post=tokenizer(False)) is False


def test_the_probe_puts_the_reasoning_on_the_first_of_several_rounds():
    plain, carrying = tr._probe_histories()
    assistants = [m for m in carrying if m["role"] == "assistant"]
    assert len(assistants) >= 4  # a template with a short window of recent rounds must not pass
    assert "reasoning_content" in assistants[0]
    assert not any("reasoning_content" in m for m in assistants[1:])
    assert not _carries(plain)


def test_a_server_without_a_chat_tokenizer_is_asked_for_the_rendered_prompt():
    def post(url, body, timeout):
        if url.endswith("/tokenize"):
            raise OSError("404")
        assert url.endswith("/apply-template")
        text = " ".join(str(m.get("reasoning_content") or "") for m in body["messages"])
        return {"prompt": "<prompt>" + text}
    assert tr.measure(BASE, MODEL, post=post) is True

    def drops(url, body, timeout):
        if url.endswith("/tokenize"):
            raise OSError("404")
        return {"prompt": "<prompt without the reasoning>"}
    assert tr.measure(BASE, MODEL, post=drops) is False


def test_a_server_that_cannot_be_asked_stays_unknown_and_reads_as_not_keeping():
    def post(url, body, timeout):
        raise OSError("refused")
    assert tr.measure(BASE, MODEL, post=post) is None
    assert tr.ensure(BASE, MODEL, measure_fn=lambda *a, **k: None) is None
    assert tr.keeps_turn_reasoning(BASE, MODEL) is False


def test_the_generation_path_reads_the_cache_and_never_asks_the_server(monkeypatch):
    monkeypatch.setattr(tr, "_post_json", lambda *a, **k: pytest.fail("generation must not probe"))
    assert tr.keeps_turn_reasoning(BASE, MODEL) is False
    asked = []
    tr.ensure(BASE, MODEL, measure_fn=lambda *a, **k: asked.append(1) or True)
    tr.ensure(BASE, MODEL, measure_fn=lambda *a, **k: asked.append(1) or True)
    assert asked == [1]  # measured once per route and model
    assert tr.keeps_turn_reasoning(BASE, MODEL) is True
    assert tr.keeps_turn_reasoning(BASE, "another-model") is False
    assert tr.keeps_turn_reasoning("http://127.0.0.1:39172/v1", MODEL) is False


def test_a_failed_remeasurement_does_not_erase_a_known_answer(monkeypatch):
    tr.ensure(BASE, MODEL, measure_fn=lambda *a, **k: True)
    monkeypatch.setattr(tr, "_TTL_KNOWN", 0.0)
    assert tr.ensure(BASE, MODEL, measure_fn=lambda *a, **k: None) is True
    assert tr.keeps_turn_reasoning(BASE, MODEL) is True


def test_reasoning_of_finished_requests_is_left_out_of_the_wire_copy():
    history = [
        {"role": "user", "content": "first request", "_history_index": 0},
        {"role": "assistant", "content": None, "reasoning_content": "OLD", "_reasoning_origin": {"base": "b"},
         "tool_calls": [{"id": "a"}]},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
        {"role": "assistant", "content": "done", "reasoning_content": "OLD2", "_history_index": 1},
        {"role": "user", "content": "context the harness added"},
        {"role": "user", "content": "second request", "_history_index": 2},
        {"role": "assistant", "content": None, "reasoning_content": "NOW1", "tool_calls": [{"id": "b"}]},
        {"role": "tool", "tool_call_id": "b", "content": "ok"},
        {"role": "user", "content": "a note mid-turn", "_harness_note": True},
        {"role": "assistant", "content": None, "reasoning_content": "NOW2", "tool_calls": [{"id": "c"}]},
    ]
    scoped = tr.scope_to_current_turn(history)
    assert [m.get("reasoning_content") for m in scoped if m["role"] == "assistant"] == [None, None, "NOW1", "NOW2"]
    assert "_reasoning_origin" not in scoped[1]
    assert history[1]["reasoning_content"] == "OLD"  # the source is not mutated
    assert tr.current_turn_start(history) == 5


def _round(tag, call_id):
    return [{"role": "assistant", "content": None, "reasoning_content": tag, "tool_calls": [{"id": call_id}]},
            {"role": "tool", "tool_call_id": call_id, "content": "ok"}]


def _kept(messages):
    return [m.get("reasoning_content") for m in messages if m["role"] == "assistant"]


def test_the_turn_is_found_by_what_each_message_is_not_by_history_stamps():
    # A stamped earlier request followed by a new one that carries no stamp.
    mixed = ([{"role": "user", "content": "saved request", "_history_index": 0}] + _round("OLD", "a")
             + [{"role": "user", "content": "new request"}] + _round("NOW", "b"))
    assert tr.current_turn_start(mixed) == 3
    assert _kept(tr.scope_to_current_turn(mixed)) == [None, "NOW"]
    # Context injected around the request is not a request.
    injected = ([{"role": "user", "content": "the request"}] + _round("FIRST", "a")
                + [{"role": "user", "content": "memory", "_agent_injected": "context"}] + _round("SECOND", "b"))
    assert tr.current_turn_start(injected) == 0
    assert tr.scope_to_current_turn(injected) is injected
    # Neither is outside content the harness relays as a user message.
    picture = ([{"role": "user", "content": "the request"}] + _round("FIRST", "a")
               + [{"role": "user", "content": [{"type": "text", "text": "[image from read_file]"}],
                   "metadata": {"trusted": False, "source": "tool_image:read_file"}}] + _round("SECOND", "b"))
    assert tr.current_turn_start(picture) == 0
    assert _kept(tr.scope_to_current_turn(picture)) == ["FIRST", "SECOND"]


def test_under_pressure_the_oldest_reasoning_goes_first_in_stable_blocks():
    def turn(rounds):
        out = [{"role": "user", "content": "the request"}]
        for n in range(rounds):
            out += _round("R" * 100, f"c{n}")
        return out

    def carried(messages):
        return sum(1 for m in messages if m.get("reasoning_content"))

    def fits_with(limit):
        return lambda ms: carried(ms) <= limit

    history = turn(40)
    assert tr.relieve(history, fits_with(40)) is history  # it fits: untouched
    relieved = tr.relieve(history, fits_with(30), block=16)
    assert carried(relieved) == 24 and carried(history) == 40  # one block given up, source intact
    assert _kept(relieved)[:16] == [None] * 16 and _kept(relieved)[16] == "R" * 100
    # Three rounds later the cut has not moved: the prefix the server cached is the same.
    later = tr.relieve(turn(43), fits_with(30), block=16)
    assert _kept(later)[:17] == _kept(relieved)[:17] and carried(later) == 27
    # When even that is not enough, another whole block goes; content is never touched here.
    tight = tr.relieve(turn(43), fits_with(12), block=16)
    assert carried(tight) == 11 and len(tight) == len(turn(43))
    assert carried(tr.relieve(turn(5), fits_with(0), block=16)) == 0


def test_the_estimate_that_decides_the_pressure_counts_kept_reasoning():
    from src.agent_loop import estimate_tokens
    plain = [{"role": "user", "content": "the request"},
             {"role": "assistant", "content": None, "tool_calls": [{"id": "a", "type": "function",
                                                                    "function": {"name": "t", "arguments": "{}"}}]}]
    carrying = [dict(plain[0]), dict(plain[1], reasoning_content="word " * 2000)]
    assert estimate_tokens(carrying) > estimate_tokens(plain) + 1000


def test_a_single_request_is_returned_untouched():
    history = [{"role": "user", "content": "do it"},
               {"role": "assistant", "content": None, "reasoning_content": "A", "tool_calls": [{"id": "a"}]},
               {"role": "tool", "tool_call_id": "a", "content": "ok"},
               {"role": "user", "content": "note", "_harness_note": True},
               {"role": "assistant", "content": None, "reasoning_content": "B", "tool_calls": [{"id": "b"}]}]
    assert tr.scope_to_current_turn(history) is history
    assert tr.current_turn_start(history) == 0


def _settings(**values):
    return lambda key, default=None: values.get(key, default)


def test_auto_thinks_on_followup_rounds_only_where_the_reasoning_is_kept():
    kept, cap = rr.followup_overrides(THINK, round_num=4, trouble=False, pinned=False,
                                      get_setting=_settings(), keeps_reasoning=True)
    assert kept == THINK and cap is None
    dropped, cap = rr.followup_overrides(THINK, round_num=4, trouble=False, pinned=False,
                                         get_setting=_settings(), keeps_reasoning=False)
    assert dropped == {"think": False, "temperature": 0.4} and cap == 0


def test_off_and_the_budget_cap_still_decide_when_set():
    out, cap = rr.followup_overrides(THINK, round_num=4, trouble=False, pinned=False, keeps_reasoning=True,
                                     get_setting=_settings(agent_followup_thinking="off"))
    assert out["think"] is False and cap == 0
    out, cap = rr.followup_overrides(THINK, round_num=4, trouble=False, pinned=False, keeps_reasoning=True,
                                     get_setting=_settings(agent_followup_reasoning_budget=512))
    assert out["think"] is True and out["reasoning_budget"] == 512 and cap == 512


def test_the_loop_keeps_every_round_of_a_measured_route_and_only_the_newest_otherwise():
    from src import tool_index
    from src.agent_loop import _append_tool_results, _history_for_candidate

    def rounds(model):
        messages = [{"role": "user", "content": "current request"}]
        for n in (1, 2, 3):
            _append_tool_results(messages, "", [{"id": f"c{n}", "name": "echo", "arguments": "{}"}], ["ok"], ["ok"],
                                 True, n, round_reasoning=f"ROUND{n}", model=model, endpoint_url=BASE,
                                 tool_images_enabled=False)
        return messages

    original = tool_index.get_tool_index
    tool_index.get_tool_index = lambda: None
    try:
        tr.ensure(BASE, MODEL, measure_fn=lambda *a, **k: True)
        kept = rounds(MODEL)
        assert [m.get("reasoning_content") for m in kept if m["role"] == "assistant"] == ["ROUND1", "ROUND2", "ROUND3"]
        wire = _history_for_candidate(kept, BASE, MODEL)
        assert [m.get("reasoning_content") for m in wire if m["role"] == "assistant"] == ["ROUND1", "ROUND2", "ROUND3"]
        other = rounds("unmeasured-model")
        assert [m.get("reasoning_content") for m in other if m["role"] == "assistant"] == [None, None, "ROUND3"]
    finally:
        tool_index.get_tool_index = original
