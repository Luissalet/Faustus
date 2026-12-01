"""Calls run ahead in parallel keep their causal call id.

The executor keys its attempt log and pending-effect records on `call_id`;
the parallel path used to drop it, so two writes run side by side had no
record that could flag a write cut off mid-way.
"""
import src.agent_loop as al
from tests.test_agent_harness_loop import _collect, _events, _patch_common, _scripted_stream


def test_parallel_writes_forward_call_ids(tmp_path, monkeypatch):
    _patch_common(monkeypatch)
    import src.tool_capabilities as _tc
    monkeypatch.setattr(_tc, "tool_approval_mode", lambda: "full")
    seen = {}

    async def _exec(block, *a, **k):
        seen[block.content] = k.get("call_id")
        return (block.tool_type, {"output": "ok", "exit_code": 0})

    monkeypatch.setattr(al, "execute_tool_block", _exec, raising=False)
    call = (
        '```write_file\n{"path": "w1.py", "content": "a = 1"}\n```\n'
        '```write_file\n{"path": "w2.py", "content": "b = 2"}\n```'
    )
    _scripted_stream(monkeypatch, [(call, "tool_calls"), ("Done.", "stop")])
    gen = al.stream_agent_loop(
        "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
        [{"role": "user", "content": "Write both files"}],
        max_rounds=4, relevant_tools={"write_file"}, workspace=str(tmp_path),
    )
    _events(_collect(gen))
    ids = list(seen.values())
    assert len(ids) == 2, seen
    assert all(isinstance(i, str) and i for i in ids), seen
    assert len(set(ids)) == 2, seen


def test_parallel_exception_does_not_leave_sibling_running(tmp_path, monkeypatch):
    """When one call of a parallel batch raises, its sibling write is
    stopped: nothing lands after the failure has reached the caller."""
    import asyncio as _aio
    _patch_common(monkeypatch)
    import src.tool_capabilities as _tc
    monkeypatch.setattr(_tc, "tool_approval_mode", lambda: "full")
    log = []

    async def _exec(block, *a, **k):
        if "w1.py" in block.content:
            await _aio.sleep(0.05)
            raise RuntimeError("synthetic executor failure")
        await _aio.sleep(1.0)
        log.append("sibling wrote")
        return (block.tool_type, {"output": "ok", "exit_code": 0})

    monkeypatch.setattr(al, "execute_tool_block", _exec, raising=False)
    call = (
        '```write_file\n{"path": "w1.py", "content": "a = 1"}\n```\n'
        '```write_file\n{"path": "w2.py", "content": "b = 2"}\n```'
    )
    _scripted_stream(monkeypatch, [(call, "tool_calls"), ("Done.", "stop")])

    async def _run():
        gen = al.stream_agent_loop(
            "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
            [{"role": "user", "content": "Write both files"}],
            max_rounds=4, relevant_tools={"write_file"}, workspace=str(tmp_path),
        )
        try:
            async for _c in gen:
                pass
        except Exception:
            pass
        await _aio.sleep(1.5)  # long enough for a sibling left running to write

    _aio.run(_run())
    assert log == []


def test_spent_token_budget_prevents_parallel_dispatch(tmp_path, monkeypatch):
    """A metered round whose own usage already spent the token budget does
    not run its write batch ahead of the serial loop's budget check."""
    import json as _json
    _patch_common(monkeypatch)
    import src.tool_capabilities as _tc
    monkeypatch.setattr(_tc, "tool_approval_mode", lambda: "full")
    monkeypatch.setattr(al.autonomy_budget, "resolve_budget",
                        lambda *a, **k: al.autonomy_budget.Budget(max_tokens=10), raising=False)
    ran = []

    async def _exec(block, *a, **k):
        ran.append(block.content)
        return (block.tool_type, {"output": "ok", "exit_code": 0})

    monkeypatch.setattr(al, "execute_tool_block", _exec, raising=False)
    call = (
        '```write_file\n{"path": "w1.py", "content": "a = 1"}\n```\n'
        '```write_file\n{"path": "w2.py", "content": "b = 2"}\n```'
    )

    async def _fake_stream(_candidates, messages, **kwargs):
        yield "data: " + _json.dumps({"type": "usage", "data": {"input_tokens": 30, "output_tokens": 10}}) + "\n\n"
        yield "data: " + _json.dumps({"delta": call}) + "\n\n"
        yield "data: " + _json.dumps({"type": "finish", "finish_reason": "tool_calls"}) + "\n\n"
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
    events = _events(_collect(al.stream_agent_loop(
        "https://synthetic.invalid/v1", "m",
        [{"role": "user", "content": "Write both files"}],
        max_rounds=2, relevant_tools={"write_file"}, workspace=str(tmp_path), owner="admin",
    )))
    assert any(e.get("type") == "budget_exhausted" for e in events), [e.get("type") for e in events]
    assert ran == [], ran
