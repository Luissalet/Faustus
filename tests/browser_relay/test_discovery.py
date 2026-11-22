"""Exercise the actual manager discovery methods without booting app/database.

Use the real discovery code with an in-memory catalogue and no connections.
Transport is covered separately by a real stdio server; no model or DB.
"""
import pytest

from src import mcp_manager


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(mcp_manager, "builtin_browser_policy_disabled", lambda: set())
    subset = mcp_manager.McpManager.__new__(mcp_manager.McpManager)
    schema = {"type": "object", "properties": {"action": {"type": "string"}}}
    subset._tools = {
        server: [{"name": tool, "description": "Existing browser session", "input_schema": schema}]
        for server, tool in [("browser_session", "browser_session"), ("builtin_browser", "browser_snapshot"),
                             ("email", "list_emails"), ("external", "lookup")]
    }
    subset._connections = {server: {"name": server} for server in subset._tools}
    return subset


def test_real_session_is_visible_to_function_and_text_models(manager):
    subject = manager
    assert subject.is_builtin("browser_session")
    assert not subject.is_builtin("external")
    schemas = subject.get_all_openai_schemas()
    assert {entry["function"]["name"] for entry in schemas} == {
        "mcp__browser_session__browser_session", "mcp__builtin_browser__browser_snapshot", "mcp__external__lookup"}
    grouped = subject._grouped_prompt_tools()
    assert set(grouped) == {"browser_session", "builtin_browser", "external"}
    assert grouped["browser_session"][0]["qualified_name"] == "mcp__browser_session__browser_session"


def test_existing_disabled_map_applies_to_both_catalogues(manager):
    subject = manager
    disabled = {"browser_session": {"browser_session"}}
    assert all(entry["function"]["name"] != "mcp__browser_session__browser_session"
               for entry in subject.get_all_openai_schemas(disabled))
    assert "browser_session" not in subject._grouped_prompt_tools(disabled)
    assert "builtin_browser" in subject._grouped_prompt_tools(disabled)
