"""A headless task that is only a conversation keeps no requirement book and
takes no closing audit; one that also asks for a file is treated like any
other task. Driven by a scripted model like tests/test_agent_loop_contract_criteria.py."""
import asyncio
import json

import pytest

import src.agent_loop as al

RULES = (
    "# Front desk\n\n"
    "You answer guests of a small hotel on behalf of the manager. Talk to the guest with `send_message_to_user`. "
    + "The desk is staffed around the clock and guests write at any hour. " * 12 + "\n\n"
    "## House rules\n\n"
    "- Always confirm the guest's name and room before changing anything.\n"
    "- A booking must never be moved to a smaller room without the guest agreeing first.\n"
    "- Each room can have at most three guests.\n"
    "- Only the manager may waive a late fee, so you should pass those requests on.\n"
    "- You must not promise a refund before checking how the stay was paid.\n\n"
    "## Background\n\n"
    + "The hotel changed its booking system last spring and some guests still hold old confirmations. " * 10 + "\n"
)
HANDOVER = (
    "\n## Hand-over\n\n"
    "- When the guest is done, write a summary of what was changed to `handover.md`.\n"
    "- The summary must start with the line `Shift report`.\n"
)
RELAY = "mcp__desk__send_message_to_user"


def test_what_makes_a_task_conversation_only(monkeypatch):
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    tools = ["bash", "apply_patch", "mcp__desk__lookup_booking", RELAY, "mcp__desk__end_conversation"]
    assert al._conversation_only_task(tools, RULES) is True
    # it also asks for something to be left behind: a deliverable like any other
    assert al._conversation_only_task(tools, RULES + HANDOVER) is False
    # no relay tool: not a conversation, whatever the statement reads like
    assert al._conversation_only_task(["bash", "read_file", "send_email"], RULES) is False
    assert al._conversation_only_task(None, RULES) is False
    # a channel merely on offer says nothing: the request has to run its work through it
    assert al._conversation_only_task(tools, "Fix the parser and run the test suite. Notify the user when done.") is False
    assert al._conversation_only_task(tools, "Entrevista al cliente y guarda el informe en un PDF.") is False
    assert al._conversation_only_task(tools, "Speak to the customer, then save the signed report.") is False


def test_a_request_that_picks_the_relay_s_server_is_a_conversation_too(monkeypatch):
    class Manager:
        def get_all_openai_schemas(self, _disabled):
            return [{"type": "function", "function": {
                "name": name, "description": "[MCP:desk] a desk tool",
                "parameters": {"type": "object", "properties": {}}}}
                for name in ("mcp__desk__lookup_booking", RELAY, "mcp__desk__end_conversation")]
    monkeypatch.setattr(al, "get_mcp_manager", lambda: Manager(), raising=False)
    tools = ["bash", "mcp__desk__lookup_booking", RELAY]
    by_server = "You answer guests of a small hotel. Use the tools of the `desk` server. Always confirm the room first."
    assert al._conversation_only_task(tools, by_server) is True
    assert al._conversation_only_task(tools, by_server + " Do not use the desk server for refunds.") is False
    assert al._conversation_only_task(tools, "You answer guests of a small hotel. Always confirm the room first.") is False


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


def _text(text, finish="stop"):
    return [
        f'data: {json.dumps({"delta": text})}\n\n',
        f'data: {json.dumps({"type": "finish", "finish_reason": finish})}\n\n',
        "data: [DONE]\n\n",
    ]


def _tool(name, body):
    return _text(f"```{name}\n{body}\n```", "tool_calls")


@pytest.fixture
def run(monkeypatch, tmp_path):
    settings = {"agent_contract_criteria_auto_link": False}
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: settings.get(key, default), raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda owner: set(), raising=False)
    monkeypatch.setattr("src.plan_tracker.PLAN_TRACKER_DIR", str(tmp_path / "tracker"))
    # A relay tool is offered for the whole turn; once a tool has run, the
    # conversation counts as closed, so a final text is not sent back to it.
    monkeypatch.setattr(al, "_unattended_relay_tool",
                        lambda names, events, **_: None if events else RELAY, raising=False)
    monkeypatch.setattr("src.relay_channel.relay_tools", lambda names: [RELAY])
    executed = []

    async def _fake_exec(block, *a, **k):
        executed.append(block.tool_type)
        return block.tool_type, {"output": "ok", "exit_code": 0}
    monkeypatch.setattr(al, "execute_tool_block", _fake_exec, raising=False)

    def go(user, rounds):
        seen = []

        async def _fake_stream(_candidates, messages, **kwargs):
            i = min(len(seen), len(rounds) - 1)
            seen.append([dict(m) for m in messages])
            for chunk in rounds[i]:
                yield chunk
        monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
        gen = al.stream_agent_loop(
            "http://127.0.0.1:11434/v1", "qwen3-coder:30b", [{"role": "user", "content": user}],
            max_rounds=8, relevant_tools={"read_file", "glob", "bash"},
            workspace=str(tmp_path), unattended=True,
        )
        return seen, _events(_collect(gen))

    go.executed = executed
    return go


def test_a_conversation_only_task_keeps_no_book_and_takes_no_closing_rounds(run):
    seen, events = run(RULES, [_tool("bash", "echo served"), _text("The guest is served.")])
    book = [e for e in events if e.get("status") == "contract_criteria"]
    assert len(book) == 1 and book[0].get("skipped") == "rulebook" and book[0]["count"] >= 4, events
    assert "[Contract criteria" not in json.dumps(seen[0], ensure_ascii=False)
    assert not [e for e in events if e.get("reason") in ("completion_audit", "contract_gap")]
    assert len(seen) == 2 and "criteria_check" not in run.executed
    summary = next(e["data"] for e in reversed(events) if e.get("type") == "harness_summary")
    assert "criteria" not in summary


def test_a_conversation_that_also_asks_for_a_file_is_audited_like_any_task(run):
    seen, events = run(RULES + HANDOVER, [
        _tool("bash", "echo served"), _text("The guest is served and the hand-over is written."),
        _text("Checked the hand-over."), _text("Final: served; hand-over saved."), _text("extra"),
    ])
    book = [e for e in events if e.get("status") == "contract_criteria" and not e.get("final")]
    assert len(book) == 1 and not book[0].get("skipped") and book[0]["count"] >= 5, events
    assert "[Contract criteria" in json.dumps(seen[0], ensure_ascii=False)
    assert len([e for e in events if e.get("reason") == "completion_audit"]) == 1
