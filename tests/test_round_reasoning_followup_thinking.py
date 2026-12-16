"""Routine follow-up rounds of a thinking turn run without thinking unless asked to."""
from src import round_reasoning as rr

THINK = {"think": True, "reasoning_budget": 4096, "reasoning_effort": "medium", "temperature": 0.4}


def _settings(**values):
    return lambda key, default=None: values.get(key, default)


def test_a_routine_followup_round_does_not_think_by_default():
    out, cap = rr.followup_overrides(THINK, round_num=3, trouble=False, pinned=False, get_setting=_settings())
    assert out == {"think": False, "temperature": 0.4} and cap == 0
    assert THINK["think"] is True  # never mutated


def test_rounds_that_have_something_new_keep_thinking():
    for kwargs in ({"round_num": 1, "trouble": False, "pinned": False},
                   {"round_num": 4, "trouble": True, "pinned": False},
                   {"round_num": 4, "trouble": False, "pinned": True}):
        out, cap = rr.followup_overrides(THINK, get_setting=_settings(), **kwargs)
        assert out == THINK and cap is None


def test_full_keeps_the_old_behaviour_and_the_budget_cap():
    out, cap = rr.followup_overrides(THINK, round_num=3, trouble=False, pinned=False,
                                     get_setting=_settings(agent_followup_thinking="full"))
    assert out == THINK and cap is None
    out, cap = rr.followup_overrides(THINK, round_num=3, trouble=False, pinned=False,
                                     get_setting=_settings(agent_followup_thinking="full",
                                                           agent_followup_reasoning_budget=512))
    assert out["think"] is True and out["reasoning_budget"] == 512 and cap == 512


def test_a_turn_that_does_not_think_is_left_alone():
    fast = {"think": False}
    out, cap = rr.followup_overrides(fast, round_num=5, trouble=False, pinned=False, get_setting=_settings())
    assert out == fast and cap is None


def test_unknown_values_fall_back_to_the_default():
    assert rr.followup_thinking_mode(_settings(agent_followup_thinking="sometimes")) == "auto"
    assert rr.followup_thinking_mode(_settings()) == "auto"


def test_a_light_harness_note_does_not_switch_thinking_back_on():
    light = [{"role": "assistant", "content": "done"},
             {"role": "user", "_harness_note": True, "_harness_note_light": True, "content": "audit"}]
    heavy = [{"role": "assistant", "content": "done"}, {"role": "user", "_harness_note": True, "content": "fix"}]
    assert rr.harness_note_pending(light) is False
    assert rr.harness_note_pending(heavy) is True


def test_the_unattended_directive_asks_for_a_short_final_answer():
    from src import agent_loop as al
    assert "Keep the final answer to a few lines" in al.UNATTENDED_DIRECTIVE


def test_a_request_is_audited_once_across_resumed_legs():
    from src import agent_loop as al
    al._AUDITED_REQUESTS.clear()
    first = [{"role": "user", "content": "Build the KV store server."}]
    resumed = first + [{"role": "assistant", "content": "done"}]
    assert al._request_already_audited("s1", first) is False
    al._remember_audited_request("s1", first)
    assert al._request_already_audited("s1", resumed) is True
    assert al._request_already_audited("s2", resumed) is False
    assert al._request_already_audited("s1", [{"role": "user", "content": "Another task."}]) is False
    assert al._request_already_audited("", first) is False
