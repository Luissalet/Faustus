"""An unattended run is not pushed into keeping a task list nobody reads."""
import json

import src.agent_loop as al
from tests.test_agent_harness_loop import _collect, _events

NUDGE = "without a task list"


def _run(monkeypatch, tmp_path, unattended):
    monkeypatch.setattr(al, "get_setting", lambda k, d=None: d, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda owner: set(), raising=False)

    async def _fake_exec(block, *a, **k):
        return (block.tool_type, {"output": "ok", "exit_code": 0})
    monkeypatch.setattr(al, "execute_tool_block", _fake_exec, raising=False)
    for name in ("a.py", "b.py", "c.py", "d.py", "e.py"):
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    prompts = []
    script = [[{"name": "write_file", "arguments": json.dumps({"path": f"{n}.py", "content": "x = 2\n"})}]
              for n in "abcde"] + ["Listo: cinco ficheros cambiados."]

    async def _fake_stream(_c, messages, **kwargs):
        prompts.append(" ".join(str(m.get("content")) for m in messages if isinstance(m, dict)))
        item = script[min(len(prompts) - 1, len(script) - 1)]
        if isinstance(item, str):
            yield f'data: {json.dumps({"delta": item})}\n\n'
            yield f'data: {json.dumps({"type": "finish", "finish_reason": "stop"})}\n\n'
        else:
            yield f'data: {json.dumps({"type": "tool_calls", "calls": item})}\n\n'
            yield f'data: {json.dumps({"type": "finish", "finish_reason": "tool_calls"})}\n\n'
        yield "data: [DONE]\n\n"
    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
    _events(_collect(al.stream_agent_loop(
        "http://127.0.0.1:8081/v1", "qwen3-coder:30b",
        [{"role": "user", "content": "Cambia x a 2 en a.py, b.py, c.py, d.py y e.py."}],
        max_rounds=10, relevant_tools={"write_file", "todowrite"}, workspace=str(tmp_path),
        unattended=unattended,
    )))
    return prompts


def test_an_attended_run_gets_the_task_list_nudge(tmp_path, monkeypatch):
    assert any(NUDGE in p for p in _run(monkeypatch, tmp_path, unattended=False))


def test_an_unattended_run_does_not(tmp_path, monkeypatch):
    assert not any(NUDGE in p for p in _run(monkeypatch, tmp_path, unattended=True))
