"""Many apps have a tool of the same name. Asked for by that name, it is the one of the app the turn works with."""
from src import tool_serve


def _connect(monkeypatch, **servers):
    schemas = [{"type": "function", "function": {"name": f"mcp__{server}__proposal_open", "parameters": {"type": "object"},
                                                 "description": f"[MCP:{label}] Open a proposal"}} for server, label in servers.items()]

    class Manager:
        def get_all_openai_schemas(self, _disabled=None):
            return schemas

    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: Manager())


def test_the_app_the_turn_has_used_answers(monkeypatch):
    _connect(monkeypatch, aa="CookHoard", bb="Kafka's Hoard")
    tool_serve.work_with(["mcp__bb__docs_list", "mcp__aa__find_recipes", "read_file"], ["mcp__bb__doc_get"])
    try:
        found = tool_serve.serve(names=["proposal_open"])
        # Both were called: neither is chosen for the model, and each choice says whose it is.
        assert found["promote"] == [] and found["ambiguous"][0]["apps"] == {"mcp__aa__proposal_open": "CookHoard", "mcp__bb__proposal_open": "Kafka's Hoard"}
        tool_serve.work_with(["mcp__aa__find_recipes"], ["mcp__aa__get_recipe", "mcp__bb__doc_get"])
        found = tool_serve.serve(names=["proposal_open"])
        assert found["promote"] == ["mcp__aa__proposal_open"] and not found.get("ambiguous")
        tool_serve.work_with([], ["mcp__bb__doc_get"])
        assert tool_serve.serve(names=["proposal_open"])["promote"] == ["mcp__bb__proposal_open"]
    finally:
        tool_serve.work_with([])


def test_without_anything_at_hand_the_choice_is_the_models(monkeypatch):
    _connect(monkeypatch, aa="CookHoard", bb="Kafka's Hoard")
    tool_serve.work_with([])
    found = tool_serve.serve(names=["proposal_open"])
    assert found["promote"] == [] and len(found["ambiguous"][0]["choices"]) == 2
