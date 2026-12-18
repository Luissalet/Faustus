"""The published history of a project's files, inside a turn of the agent.

The parts are tested where they live (tests/test_origin_notes.py and
tests/test_origin_tool.py). Here: that a turn offers the tool with a folder
that declares its source, says the source once, hands a call's note to the
model beside that call's result and nowhere else, records at the close what
the request changed, and does none of it for a request that may not use the
tool. The fake model and tool execution follow test_agent_harness_loop.py.
"""

import asyncio
import json

import pytest

import src.agent_loop as al
from src import origin_notes
from src import origin_session

FACT = "This folder declares https://example.org/team/widgets as the repository it comes from."
NOTE = "\n[Harness note] pkg/core.py: 1 published change(s) after commit abc1234 of https://example.org/team/widgets touch this file (def5678 fix the reader)."


def _collect(gen):
    async def _run():
        return [c async for c in gen]
    return asyncio.run(_run())


def _events(chunks):
    out = []
    for c in chunks:
        if c.startswith("data: ") and not c.startswith("data: [DONE]"):
            try:
                out.append(json.loads(c[6:]))
            except Exception:
                pass
    return out


class _Seen:
    def __init__(self):
        self.messages = []      # one flat text per call to the model
        self.tools = []         # the tool names offered on each call
        self.notes = []         # arguments of every per-call look
        self.closes = []        # arguments of every closing record
        self.observed = []      # what the security record was told to observe


def _wire(monkeypatch, steps, *, fact=FACT, note=NOTE, close="", native=False, result=None):
    seen = _Seen()
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda owner: set(), raising=False)

    async def _fake_stream(_candidates, messages, **kwargs):
        seen.messages.append("\n".join(
            str(m.get("content") or "") for m in messages if isinstance(m.get("content"), str)))
        seen.tools.append({
            str((t.get("function") or {}).get("name") or t.get("name") or "")
            for t in (kwargs.get("tools") or [])})
        i = min(len(seen.messages) - 1, len(steps) - 1)
        step = steps[i]
        last = i >= len(steps) - 1
        if isinstance(step, str):
            yield f'data: {json.dumps({"delta": step})}\n\n'
            yield f'data: {json.dumps({"type": "finish", "finish_reason": "stop" if last else "tool_calls"})}\n\n'
        else:
            yield f'data: {json.dumps({"type": "tool_calls", "calls": step})}\n\n'
            yield f'data: {json.dumps({"type": "finish", "finish_reason": "tool_calls"})}\n\n'
        yield "data: [DONE]\n\n"
    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)

    async def _fake_exec(block, *a, **k):
        if result is not None:
            return (block.tool_type, dict(result))
        return (block.tool_type, {"output": "value = 1", "exit_code": 0})
    monkeypatch.setattr(al, "execute_tool_block", _fake_exec, raising=False)

    monkeypatch.setattr(origin_notes, "identity_fact", lambda workspace, disabled_tools=(): fact)

    def _note(ledger, event, tool, content, workspace, owner, session_id, disabled_tools=()):
        seen.notes.append({"event": event, "tool": tool, "content": content, "session": session_id})
        return note(tool, content) if callable(note) else note
    monkeypatch.setattr(origin_notes, "note", _note)

    def _close(workspace, owner, session_id, own_paths, modified_paths=None, disabled_tools=(), request=""):
        seen.closes.append({"own": own_paths, "session": session_id, "request": request})
        return close
    monkeypatch.setattr(origin_notes, "audit_addendum", _close)

    from src.context_tool_gate import ContextAwareSecurityContext as kind
    real = kind.observe_tool_result

    def _observe(self, tool, result_, content=""):
        seen.observed.append((tool, str((result_ or {}).get("output") or "")))
        return real(self, tool, result_, content)
    monkeypatch.setattr(kind, "observe_tool_result", _observe)
    return seen


#: An endpoint the turn hands tool schemas to, and one it writes tool calls as text for.
SCHEMAS = "http://127.0.0.1:8888/v1"
AS_TEXT = "http://127.0.0.1:11434/v1"


def _turn(workspace, user="Corrige el lector de pkg/core.py", url=SCHEMAS, **kwargs):
    kwargs.setdefault("max_rounds", 5)
    kwargs.setdefault("session_id", "sess-origin-loop")
    return _events(_collect(al.stream_agent_loop(
        url, "qwen3-coder:30b",
        [{"role": "user", "content": user}],
        workspace=workspace, **kwargs)))


def _read(path="pkg/core.py"):
    return [{"id": "c-" + path, "name": "read_file", "arguments": json.dumps({"path": path})}]


READ = _read()
READ_AS_TEXT = '```read_file\n{"path": "pkg/core.py"}\n```'
DONE = "No se cambió ningún fichero."


def _folder(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "core.py").write_text("value = 1\n", encoding="utf-8")
    return str(tmp_path)


def test_the_source_is_said_once_and_its_tool_is_offered(tmp_path, monkeypatch):
    seen = _wire(monkeypatch, [READ, DONE])
    _turn(_folder(tmp_path))
    assert len(seen.messages) == 2
    for text in seen.messages:
        assert text.count(FACT) == 1
    assert all(origin_notes.TOOL in names for names in seen.tools), seen.tools


def test_a_call_s_note_reaches_the_model_beside_that_call_s_result(tmp_path, monkeypatch):
    seen = _wire(monkeypatch, [READ, DONE])
    _turn(_folder(tmp_path))
    assert [n["tool"] for n in seen.notes] == ["read_file"]
    assert seen.notes[0]["event"] is not None and seen.notes[0]["session"] == "sess-origin-loop"
    assert NOTE.strip() not in seen.messages[0]
    assert seen.messages[1].count(NOTE.strip()) == 1
    # after the result the tool produced, not in place of it
    assert seen.messages[1].index("value = 1") < seen.messages[1].index(NOTE.strip())
    assert (origin_notes.TOOL, NOTE) in seen.observed


def test_a_call_written_as_text_gets_its_note_too(tmp_path, monkeypatch):
    seen = _wire(monkeypatch, [READ_AS_TEXT, DONE])
    _turn(_folder(tmp_path), url=AS_TEXT)
    assert [n["tool"] for n in seen.notes] == ["read_file"]
    assert all(text.count(FACT) == 1 for text in seen.messages)
    assert seen.messages[1].count(NOTE.strip()) == 1


def test_a_note_belongs_to_its_own_call_only(tmp_path, monkeypatch):
    """Two calls, a note for the first: the second call's result carries none,
    and the first one's is not said twice."""
    seen = _wire(monkeypatch, [READ, _read("pkg/other.py"), DONE],
                 note=lambda tool, content: NOTE if "core.py" in content else "")
    folder = _folder(tmp_path)
    (tmp_path / "pkg" / "other.py").write_text("other = 2\n", encoding="utf-8")
    _turn(folder)
    assert len(seen.notes) == 2
    assert seen.messages[1].count(NOTE.strip()) == 1
    assert seen.messages[2].count(NOTE.strip()) == 1      # the first call's, still in the history, once


def test_a_long_result_is_shortened_without_losing_the_note(tmp_path, monkeypatch):
    long = {"output": "\n".join(f"line {i} = {i}" for i in range(60000)), "exit_code": 0}
    seen = _wire(monkeypatch, [READ, DONE], result=long)
    _turn(_folder(tmp_path))
    assert seen.messages[1].count(NOTE.strip()) == 1
    assert len(seen.messages[1]) < len(long["output"])        # the result was shortened; the note was not


def test_nothing_is_looked_up_for_a_request_that_may_not_use_the_tool(tmp_path, monkeypatch):
    seen = _wire(monkeypatch, [READ, DONE])
    _turn(_folder(tmp_path), disabled_tools={origin_notes.TOOL})
    assert seen.notes == [] and seen.closes == []
    assert all(FACT not in text and NOTE.strip() not in text for text in seen.messages)
    assert all(names and origin_notes.TOOL not in names for names in seen.tools), seen.tools


def test_a_policy_that_blocks_the_tool_blocks_the_unasked_look(tmp_path, monkeypatch):
    class _Policy:
        mode = "custom"

        def blocks(self, tool):
            return tool == origin_notes.TOOL

        def blocks_action(self, tool, content):
            return tool == origin_notes.TOOL

        def __getattr__(self, name):          # whatever else the turn asks of a policy: nothing blocked
            return lambda *a, **k: False

    assert origin_notes.may_act(_Policy()) is False
    assert origin_notes.may_act(None) is True
    assert origin_notes.may_act(None, {origin_notes.TOOL}) is False
    assert origin_notes.may_act(None, (), True) is False
    assert origin_notes.may_act(None, (), False, {"read_file"}) is False
    assert origin_notes.may_act(None, (), False, {"read_file", origin_notes.TOOL}) is True
    assert origin_notes.may_act(None, (), False, set()) is True       # nobody fixed anything

    class _Broken:
        def blocks(self, tool):
            raise RuntimeError("no answer")

    assert origin_notes.may_act(_Broken()) is False


def test_a_fixed_set_of_tools_is_not_widened(tmp_path, monkeypatch):
    seen = _wire(monkeypatch, [READ, DONE])
    _turn(_folder(tmp_path), relevant_tools={"read_file", "edit_file", "glob"})
    assert all(names and origin_notes.TOOL not in names for names in seen.tools), seen.tools
    # and what the request cannot ask for is not looked up or said on its behalf
    assert seen.notes == [] and seen.closes == []
    assert all(FACT not in text and NOTE.strip() not in text for text in seen.messages)


def test_a_fixed_set_that_holds_the_tool_keeps_the_notes(tmp_path, monkeypatch):
    seen = _wire(monkeypatch, [READ, DONE])
    _turn(_folder(tmp_path), relevant_tools={"read_file", "edit_file", "glob", origin_notes.TOOL})
    assert [n["tool"] for n in seen.notes] == ["read_file"]
    assert all(text.count(FACT) == 1 for text in seen.messages)
    assert seen.messages[1].count(NOTE.strip()) == 1


def test_a_fixed_set_silences_the_close_too(tmp_path, monkeypatch):
    seen = _a_request_that_changes_a_file(tmp_path, monkeypatch, relevant_tools={"read_file", "glob", "bash"})
    assert [text for text in seen.messages if "audit the work" in text]       # the close itself took place
    assert seen.closes == [] and seen.notes == []
    assert all(CLOSE.strip() not in text and FACT not in text for text in seen.messages)


def test_a_folder_with_no_declared_source_gets_no_fact_and_no_tool(tmp_path, monkeypatch):
    seen = _wire(monkeypatch, [READ, DONE], fact="", note="")
    _turn(_folder(tmp_path))
    assert all("[Harness note]" not in text for text in seen.messages)
    assert all(names and origin_notes.TOOL not in names for names in seen.tools), seen.tools


def test_a_failing_look_never_breaks_the_turn(tmp_path, monkeypatch):
    def _boom(tool, content):
        raise RuntimeError("no network")
    seen = _wire(monkeypatch, [READ, DONE], note=_boom)
    events = _turn(_folder(tmp_path))
    assert len(seen.messages) == 2 and "value = 1" in seen.messages[1]
    assert not [e for e in events if e.get("type") == "error"], events


def test_deleting_a_session_removes_what_it_fetched(tmp_path, monkeypatch):
    import os
    import src.constants as constants
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path / "data"))
    session = origin_session.session_for("owner", "sess-to-delete", str(tmp_path))
    store = origin_session.store_of(session)
    os.makedirs(store, exist_ok=True)
    with open(os.path.join(store, "kept"), "w", encoding="utf-8") as fh:
        fh.write("x")
    origin_session.forget("sess-to-delete")
    assert not os.path.exists(store)


def _git(root, *args):
    import subprocess
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


CLOSE = ("\n\nPublished history: `pkg/core.py` has 1 published change after the version in this folder "
         "that this request did not open.")


def _a_request_that_changes_a_file(tmp_path, monkeypatch, **kwargs):
    monkeypatch.setattr("src.plan_tracker.PLAN_TRACKER_DIR", str(tmp_path / "tracker"))
    work = tmp_path / "work"
    (work / "pkg").mkdir(parents=True)
    (work / "pkg" / "core.py").write_text("value = 1\n", encoding="utf-8")
    _git(work, "init", "-q")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "base")
    seen = _wire(monkeypatch, ['```bash\npython tools/set.py\n```', "Done.", "Checked."],
                 note="", close=CLOSE)

    async def _edits(block, *a, **k):
        (work / "pkg" / "core.py").write_text("value = 2\n", encoding="utf-8")
        return block.tool_type, {"output": "ok", "exit_code": 0}
    monkeypatch.setattr(al, "execute_tool_block", _edits, raising=False)
    _turn(str(work), user="Change the value in pkg/core.py to 2.", url=AS_TEXT, max_rounds=12,
          unattended=True, session_id="sess-close-" + tmp_path.name, **kwargs)     # its own: what a request
    return seen                                                                   # started from is kept by session


def test_the_close_records_the_published_changes_of_what_the_request_changed(tmp_path, monkeypatch):
    seen = _a_request_that_changes_a_file(tmp_path, monkeypatch)
    assert len(seen.closes) == 1
    asked = seen.closes[0]
    assert "pkg/core.py" in {str(p).replace("\\", "/") for p in asked["own"]}
    assert asked["session"] == "sess-close-" + tmp_path.name and asked["request"]
    audits = [text for text in seen.messages if "audit the work" in text]
    assert audits and all(text.count(CLOSE.strip()) == 1 for text in audits)
    assert (origin_notes.TOOL, CLOSE) in seen.observed


def test_the_close_records_nothing_for_a_request_that_may_not_use_the_tool(tmp_path, monkeypatch):
    seen = _a_request_that_changes_a_file(tmp_path, monkeypatch, disabled_tools={origin_notes.TOOL})
    assert [text for text in seen.messages if "audit the work" in text]       # the close itself took place
    assert seen.closes == []
    assert all(CLOSE.strip() not in text for text in seen.messages)


def test_a_call_that_waited_for_a_go_ahead_gets_its_note_when_it_runs(tmp_path, monkeypatch):
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import capabilities_for_action
    folder = _folder(tmp_path)
    content = json.dumps({"path": "pkg/core.py"})
    store = ToolApprovalStore()
    card = store.create(owner="alice", session_id="sess-origin-resume", origin_run_id="origin",
                        tool_name="read_file", content=content, workspace=folder,
                        external_untrusted_context_seen=True,
                        capabilities=capabilities_for_action("read_file", content))
    grant = store.consume(card.approval_id, decision="approve_task", owner="alice",
                          session_id="sess-origin-resume", allow_continuation=False)
    assert grant is not None
    seen = _wire(monkeypatch, [DONE])
    _events(_collect(al.stream_agent_loop(
        SCHEMAS, "qwen3-coder:30b",
        [{"role": "user", "content": "Lee pkg/core.py y dime qué valor tiene."},
         {"role": "assistant", "content": "Allow this action?"}],
        owner="alice", session_id="sess-origin-resume", workspace=folder, exact_approval=grant, max_rounds=3,
        harness_options={"no_memory": True, "no_skills": True, "repo_map": False, "review_model": "off"})))
    assert [n["tool"] for n in seen.notes] == ["read_file"]
    assert seen.notes[0]["event"] is not None and seen.notes[0]["session"] == "sess-origin-resume"
    assert seen.messages and seen.messages[0].count(NOTE.strip()) == 1
    assert seen.messages[0].index("value = 1") < seen.messages[0].index(NOTE.strip())
    assert (origin_notes.TOOL, NOTE) in seen.observed
