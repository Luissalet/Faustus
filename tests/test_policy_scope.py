"""Operation-specific policy excerpts in model-facing tool results."""
import asyncio
import json

import pytest

from src.policy_scope import PolicyScope


REQUEST = """Read the account and explain which changes are available.
<policy>
The tiers are **Starter** and **Team Starter**.
Change owner:
- Team Starter accounts cannot change owner.
Change address:
- A closed account cannot be changed.
- In other cases, all tiers, including Team Starter, can change address.
</policy>"""
ACCOUNT = '{"tier": "team_starter"}'
MARK = "[Declared policy by operation]"


def test_distinct_scopes_once_with_conditions_and_original_text():
    scope = PolicyScope(REQUEST)
    assert not scope.note({"output": '{"tier": "Starter"}'})
    assert not scope.note({"output": ACCOUNT, "exit_code": 2})
    assert not scope.note({"stdout": ACCOUNT, "error": "failed"})
    assert not scope.note({"content": '{"team_starter": "unknown"}'})
    result = {"stdout": ACCOUNT, "exit_code": 0}
    note = scope.note(result)
    assert note.count("Change owner:") == note.count("Change address:") == 1
    assert "A closed account cannot be changed." in note
    assert "including Team Starter, can change address" in note
    assert result == {"stdout": ACCOUNT, "exit_code": 0}
    assert not scope.note(result)
    assert PolicyScope(REQUEST).note(result) == note


@pytest.mark.parametrize("request_text", [
    REQUEST.replace("<policy>", ""),
    REQUEST.replace("</policy>", ""),
    REQUEST.replace("Change owner:", "Change address:"),
    REQUEST.replace("cannot", "can"),
    "Look up the account.",
])
def test_no_explicit_contrast_no_note(request_text):
    assert not PolicyScope(request_text).note({"stdout": ACCOUNT + REQUEST})


def test_separate_categories_and_spanish_headings():
    scope = PolicyScope("""<política>
## Traslado
Los planes **Azul** y **Oro** no pueden cambiar de sede.
## Horarios
Los planes Azul y Oro pueden cambiar de turno.
</política>""")
    for tier in ("oro", "azul"):
        result = {"output": json.dumps({"plan": tier})}
        assert "Horarios:" in scope.note(result)
        assert not scope.note(result)


@pytest.mark.parametrize("native", [False, True])
def test_scope_reaches_next_model_round_without_changing_tool_output(tmp_path, monkeypatch, native):
    import src.agent_loop as loop
    import src.tool_execution as execution

    seen = []

    async def stream(candidates, messages, **kwargs):
        seen.append([dict(message) for message in messages])
        if len(seen) == 1:
            args = json.dumps({"path": "account.json"})
            call = {"name": "read_file", "arguments": args, "id": "call_one"}
            event = ({"type": "tool_calls", "calls": [call]} if native
                     else {"delta": "```read_file\n" + args + "\n```"})
        else:
            event = {"delta": "The address can be changed for an open account."}
        yield "data: " + json.dumps(event) + "\n\n"
        reason = "tool_calls" if len(seen) == 1 else "stop"
        yield "data: " + json.dumps({"type": "finish", "finish_reason": reason}) + "\n\n"
        yield "data: [DONE]\n\n"

    async def run():
        return [chunk async for chunk in loop.stream_agent_loop(
            "http://127.0.0.1:11434/v1", "fake-coder",
            [{"role": "user", "content": REQUEST}], workspace=str(tmp_path),
            max_rounds=3, relevant_tools={"read_file"},
        )]

    (tmp_path / "account.json").write_text(ACCOUNT, encoding="utf-8")
    monkeypatch.setattr(loop, "stream_llm_with_fallback", stream)
    monkeypatch.setattr(loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(loop, "get_mcp_manager", lambda: None)
    monkeypatch.setattr(loop, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(execution, "_owner_is_admin", lambda owner: True)
    chunks = asyncio.run(run())
    assert len(seen) >= 2
    matches = [m for m in seen[1] if MARK in str(m.get("content"))]
    assert len(matches) == 1
    if native:
        assert matches[0]["tool_call_id"] == "call_one"
    assert all(MARK not in c for c in chunks if '"tool_output"' in c)


def test_multiple_conditions_on_one_action_survive():
    request = """<policy>
## Publication
**Draft** files cannot be published without review.
Draft files cannot be published during a freeze.
## Preview
Draft files can be previewed.
</policy>"""
    note = PolicyScope(request).note({"output": '{"stage":"draft"}'})
    assert "without review" in note and "during a freeze" in note and "previewed" in note
