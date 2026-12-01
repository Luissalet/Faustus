"""The turn wall-clock ceiling is checked before every tool call, not only
at the start of a round."""
import asyncio
import json

import src.agent_loop as al
from tests.test_agent_harness_loop import _collect, _events, _patch_common, _scripted_stream


def test_wall_clock_stops_before_next_tool(tmp_path, monkeypatch):
    _patch_common(monkeypatch)
    _orig_get = al.get_setting
    monkeypatch.setattr(al, "get_setting",
                        lambda k, d=None: 1 if k == "agent_turn_max_seconds" else _orig_get(k, d))
    ran = []

    async def _exec(block, *a, **k):
        ran.append(block.content)
        await asyncio.sleep(1.3)
        return (block.tool_type, {"output": "ok", "exit_code": 0})

    monkeypatch.setattr(al, "execute_tool_block", _exec, raising=False)
    call = '```bash\necho uno\n```\n```bash\necho dos\n```'
    _scripted_stream(monkeypatch, [(call, "tool_calls"), ("Done.", "stop")])
    gen = al.stream_agent_loop(
        "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
        [{"role": "user", "content": "Run both"}],
        max_rounds=4, relevant_tools={"bash"}, workspace=str(tmp_path),
        security_gate_bypass=True,
    )
    chunks = _collect(gen)
    assert ran == ["echo uno"], ran
    assert any("turn_wall_clock_ceiling" in c for c in chunks)
