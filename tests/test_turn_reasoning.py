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


def test_the_probe_puts_the_reasoning_on_the_earlier_assistant_message():
    plain, carrying = tr._probe_histories()
    assistants = [m for m in carrying if m["role"] == "assistant"]
    assert "reasoning_content" in assistants[0] and "reasoning_content" not in assistants[-1]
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
