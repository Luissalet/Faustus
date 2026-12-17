"""The state kept when an unattended request starts reaches its closing audit.

Regression: the key of that state was assigned inside a nested function and
never reached the audit, so every check built on it stayed silent in real
runs while its own unit tests passed."""
import subprocess

import pytest

import src.agent_loop as al
from tests.test_agent_loop_contract_criteria import _collect, _events, _text, _tool


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda owner: set(), raising=False)
    monkeypatch.setattr("src.plan_tracker.PLAN_TRACKER_DIR", str(tmp_path / "tracker"))
    work = tmp_path / "work"
    (work / "app").mkdir(parents=True)
    (work / "tests").mkdir()
    (work / "app" / "reader.py").write_text("def load(path):\n    return open_v1(path)\n", encoding="utf-8")
    (work / "tests" / "test_reader.py").write_text(
        "from app.reader import load\n\n\ndef test_load():\n    assert load('sample.v1').pages == 3\n", encoding="utf-8")
    _git(work, "init", "-q")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "base")

    def go(effect, session_id="s-footprint", command="python tools/migrate.py && echo done > app/out.txt"):
        async def _fake_exec(block, *a, **k):
            effect(work)
            return block.tool_type, {"output": "ok", "exit_code": 0}
        monkeypatch.setattr(al, "execute_tool_block", _fake_exec, raising=False)
        rounds = [_tool("bash", command), _text("Done."), _text("Checked.")]
        seen = []

        async def _fake_stream(_candidates, messages, **kwargs):
            i = min(len(seen), len(rounds) - 1)
            seen.append([dict(m) for m in messages])
            for chunk in rounds[i]:
                yield chunk
        monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
        gen = al.stream_agent_loop(
            "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
            [{"role": "user", "content": "Change the reader in app/reader.py so that it opens the second format."}],
            max_rounds=12, relevant_tools={"read_file", "glob", "bash"},
            workspace=str(work), unattended=True, session_id=session_id,
        )
        _events(_collect(gen))
        return next(m["content"] for msgs in reversed(seen) for m in reversed(msgs)
                    if m.get("role") == "user" and "audit the work" in str(m.get("content")))
    return go


def _both(work):
    (work / "app" / "reader.py").write_text("def load(path):\n    return open_v2(path)\n", encoding="utf-8")
    (work / "app" / "out.txt").write_text("done\n", encoding="utf-8")
    text = (work / "tests" / "test_reader.py").read_text(encoding="utf-8")
    (work / "tests" / "test_reader.py").write_text(text.replace("sample.v1", "sample.v2"), encoding="utf-8")


def test_the_audit_sees_what_changed_since_the_request_began(run):
    audit = run(_both)
    assert "Changes observed under" in audit and "app/out.txt" in audit
    assert "This request edited existing checks while it changed the code they exercise" in audit
    assert "`tests/test_reader.py` line 5" in audit and "sample" not in audit.split("edited existing checks")[1]


def _quiet(work):
    # a script run through the shell rewrites two tracked files; no tool call shows an edit
    (work / "app" / "reader.py").write_text("def load(path):\n    return open_v2(path)\n", encoding="utf-8")
    text = (work / "tests" / "test_reader.py").read_text(encoding="utf-8")
    (work / "tests" / "test_reader.py").write_text(text.replace("sample.v1", "sample.v2"), encoding="utf-8")


def test_files_changed_by_a_command_that_shows_no_edit_are_still_audited(run):
    audit = run(_quiet, session_id="s-quiet", command="python tools/migrate.py")
    assert "audit the work" in audit
    assert "This request edited existing checks while it changed the code they exercise" in audit
