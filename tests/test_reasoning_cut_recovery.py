"""A round cut for repetition while it had only reasoned is a reasoning loop
whatever shape the repetition took, and an unattended run does not end on the
server's own repetition stop."""
import json

import src.agent_loop as al
from tests.test_degenerate_output import _collect, _patch_common, _types

REQUEST = "Write filter.py so it strips the unsafe parts of a page and keeps the rest byte for byte."


def _phrase_cut():
    msg = "Stopped generation: m started repeating tokens (repeated phrase 'also check the href' 10 times)."
    return ("event: error\n" + "data: " + json.dumps(
        {"status": 502, "text": msg, "error": msg, "error_class": "degenerate_output",
         "fallback_eligible": False}) + "\n\n")


def _server_stop():
    msg = "The model repeated its response again and stopped. Rephrase your request and try again."
    return ("event: error\n" + "data: " + json.dumps(
        {"status": 422, "text": msg, "error": msg, "error_class": "provider_repetition_exhausted",
         "retryable": False, "fallback_eligible": False}) + "\n\n")


def _thinking(text="case one, case two, case three"):
    return f'data: {json.dumps({"delta": text, "thinking": True})}\n\n'


def _answer(text="Wrote filter.py and ran the cases."):
    return [f'data: {json.dumps({"delta": text})}\n\n',
            f'data: {json.dumps({"type": "finish", "finish_reason": "stop"})}\n\n', "data: [DONE]\n\n"]


def _run(monkeypatch, script, *, unattended=False, max_rounds=8):
    """`script(n)` yields the chunks of the n-th model call (1-based)."""
    _patch_common(monkeypatch)
    seen, overrides = [], []

    async def _fake_stream(_candidates, messages, **kwargs):
        seen.append([dict(m) for m in messages])
        overrides.append(dict(kwargs.get("gen_overrides") or {}))
        for chunk in script(len(seen)):
            yield chunk

    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
    raw = _collect(al.stream_agent_loop(
        "http://127.0.0.1:8081/v1", "m", [{"role": "user", "content": REQUEST}],
        max_rounds=max_rounds, relevant_tools={"read_file", "bash"}, unattended=unattended,
        gen_overrides={"think": True, "reasoning_budget": 4096},
    ))
    return seen, overrides, raw


def _notes(messages):
    return [m.get("content", "") for m in messages if m.get("_harness_note")]


def test_a_phrase_repeated_in_reasoning_is_answered_as_a_reasoning_loop(monkeypatch):
    seen, overrides, _raw = _run(monkeypatch, lambda n: [_thinking(), _phrase_cut()] if n == 1 else _answer())
    assert len(seen) >= 2  # the retry; later rounds are the loop's own follow-ups
    notes = _notes(seen[1])
    assert any("went round in circles" in n and "test the cases" in n for n in notes), notes
    assert overrides[1].get("reasoning_effort") == "low" and overrides[1].get("think") is True


def test_the_same_cut_after_visible_text_is_still_a_sampler_retry(monkeypatch):
    def script(n):
        if n == 1:
            return [f'data: {json.dumps({"delta": "also check the href also check the href"})}\n\n', _phrase_cut()]
        return _answer()
    seen, overrides, _raw = _run(monkeypatch, script)
    assert len(seen) >= 2
    assert not any("went round in circles" in n for n in _notes(seen[1]))
    assert overrides[1].get("repeat_penalty", 0) >= 1.15 and "reasoning_effort" not in overrides[1]


def test_an_unattended_run_retries_after_the_server_s_repetition_stop(monkeypatch):
    seen, _overrides, raw = _run(monkeypatch, lambda n: [_thinking(), _server_stop()] if n == 1 else _answer(),
                                 unattended=True)
    assert len(seen) >= 2, _types(raw)
    assert any("went round in circles" in n for n in _notes(seen[1]))


def test_an_attended_turn_still_ends_on_the_server_s_repetition_stop(monkeypatch):
    seen, _overrides, _raw = _run(monkeypatch, lambda n: [_thinking(), _server_stop()] if n == 1 else _answer())
    assert len(seen) == 1


def test_the_third_loop_of_a_turn_is_retried_without_thinking_and_then_thinks_again(monkeypatch):
    def script(n):
        if n <= 3:
            return [_thinking(), _phrase_cut()]
        if n == 4:
            return [f'data: {json.dumps({"delta": "```bash" + chr(10) + "echo ok" + chr(10) + "```"})}\n\n',
                    f'data: {json.dumps({"type": "finish", "finish_reason": "tool_calls"})}\n\n', "data: [DONE]\n\n"]
        return _answer()
    seen, overrides, raw = _run(monkeypatch, script, unattended=True, max_rounds=10)
    assert len(seen) >= 5, _types(raw)
    assert overrides[1].get("think") is True and overrides[2].get("think") is True
    assert overrides[3].get("think") is False and "reasoning_budget" not in overrides[3]
    assert overrides[4].get("think") is True
    events = [json.loads(line[5:]) for chunk in raw for line in chunk.splitlines()
              if line.startswith("data:") and line[5:].strip().startswith("{")]
    switched = [e for e in events if e.get("status") == "round_thinking"]
    assert [(e["think"], e["configured"]) for e in switched] == [(False, True)]
    infos = [e for e in events if e.get("type") == "round_info"]
    assert [e["think"] for e in infos][:2] == [False, True], infos
    assert all(e["think_configured"] is True for e in infos)
