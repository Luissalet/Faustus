"""A pause cuts the answer that is being written, not only the next round."""
import asyncio
import json

import pytest

from src.stream_pause import until_paused


def _drain(agen):
    async def _run():
        return [chunk async for chunk in agen]
    return asyncio.run(_run())


def test_a_pause_cuts_between_chunks_and_closes_the_source():
    closed = []

    async def source():
        try:
            for i in range(100):
                yield f"c{i}"
        finally:
            closed.append(True)

    asked = {"n": 0}

    def stop_when():
        asked["n"] += 1
        return asked["n"] > 3

    state = {}
    assert _drain(until_paused(source(), stop_when, state, closing=("end",))) == ["c0", "c1", "c2", "end"]
    assert state["paused"] is True
    assert closed == [True]
    assert asked["n"] == 4  # the request is consumed once


def test_a_silent_provider_is_cut_too():
    async def silent():
        await asyncio.sleep(30)
        yield "never"

    began = asyncio.new_event_loop().time()
    asked = {"now": False}

    async def _run():
        asyncio.get_running_loop().call_later(0.05, lambda: asked.update(now=True))
        return [c async for c in until_paused(silent(), lambda: asked["now"], {}, poll_s=0.02)]

    assert asyncio.run(_run()) == []
    assert asyncio.new_event_loop().time() - began < 5


def test_without_a_pause_nothing_changes_and_errors_pass():
    async def source():
        yield "a"
        raise TimeoutError("provider")

    state = {}

    async def _run():
        out = []
        with pytest.raises(TimeoutError, match="provider"):
            async for chunk in until_paused(source(), lambda: False, state, closing=("end",)):
                out.append(chunk)
        return out

    assert asyncio.run(_run()) == ["a"]
    assert not state.get("paused")
    assert _drain(until_paused(source_ok(), None, {}, closing=("end",))) == ["a", "b"]


async def source_ok():
    yield "a"
    yield "b"


def test_the_loop_keeps_the_partial_answer_and_runs_nothing_from_it(tmp_path, monkeypatch):
    import src.agent_loop as al
    from tests.test_agent_harness_loop import _collect, _events, _patch_common

    _patch_common(monkeypatch, tool_result={"output": "ok", "exit_code": 0})
    ran = []

    async def _exec(block, *a, **k):
        ran.append(block.tool_type)
        return (block.tool_type, {"output": "x", "exit_code": 0})
    monkeypatch.setattr(al, "execute_tool_block", _exec, raising=False)
    pause = {"now": False}

    async def _fake_stream(_candidates, messages, **kwargs):
        yield f'data: {json.dumps({"delta": "The first half of the answer. "})}\n\n'
        yield f'data: {json.dumps({"delta": "Still going. "})}\n\n'
        pause["now"] = True
        yield f'data: {json.dumps({"delta": "Last words."})}\n\n'
        yield f'data: {json.dumps({"delta": chr(10) + "```read_file" + chr(10) + json.dumps({"path": "a.py"}) + chr(10) + "```"})}\n\n'
        yield "data: [DONE]\n\n"
    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")

    events = _events(_collect(al.stream_agent_loop(
        "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
        [{"role": "user", "content": "Tell me about it"}],
        max_rounds=4, relevant_tools={"read_file"}, workspace=str(tmp_path),
        pending_pause=lambda: pause["now"],
    )))
    assert [e["round"] for e in events if e.get("type") == "paused"] == [1]
    said = [e["text"] for e in events if e.get("type") == "response_replace"][-1]
    assert said.startswith("The first half of the answer.") and "Last words." in said
    assert "```" not in said
    assert ran == []


def test_a_turn_paused_before_its_first_word_leaves_a_record(monkeypatch):
    from types import SimpleNamespace

    import routes.chat_helpers as ch

    monkeypatch.setattr("core.database.update_session_last_accessed", lambda _sid: None, raising=False)
    kept = []
    sess = SimpleNamespace(model="m", _turn_think_mode=None, add_message=kept.append)
    manager = SimpleNamespace(save_sessions=lambda: None)
    assert ch.save_empty_answer_record(sess, manager, "s", {}) is None
    rec = ch.save_empty_answer_record(sess, manager, "s", {}, paused=True)
    assert rec["reason"] == "paused"
    assert kept[0].content == "" and kept[0].metadata["paused"] is True


def test_a_run_paused_in_the_queue_leaves_it_at_once():
    from src import agent_runs

    agent_runs._RUNS.clear()
    agent_runs._LANES.clear()

    async def _run():
        release = asyncio.Event()

        async def first():
            await release.wait()
            yield 'data: {"delta": "a"}\n\n'

        async def second():
            # The turn's own safe point: it reads the pause and ends there.
            assert agent_runs.take_pause_request("b")
            yield 'data: {"type": "paused"}\n\n'

        a = agent_runs.start("a", first(), label="a", lane="local")
        b = agent_runs.start("b", second(), label="b", lane="local")
        await asyncio.sleep(0.05)
        assert b.queued_position == 1
        assert agent_runs.request_pause("b", b.run_id)
        await asyncio.wait_for(b.task, 2)
        assert b.status == "waiting_user" and not a.task.done()
        assert agent_runs.lanes_snapshot()["local"]["waiting"] == [] if hasattr(agent_runs, "lanes_snapshot") else True
        release.set()
        await asyncio.wait_for(a.task, 2)
        assert a.status == "done" and agent_runs._LANES["local"].active == 0

    try:
        asyncio.run(_run())
    finally:
        agent_runs._RUNS.clear()
        agent_runs._LANES.clear()
