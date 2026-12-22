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
    both = (["mcp__bb__docs_list", "mcp__aa__find_recipes", "read_file"], ["mcp__bb__doc_get"])
    found = tool_serve.serve(names=["proposal_open"], in_hand=both)
    # Both were called: neither is chosen for the model, and each choice says whose it is.
    assert found["promote"] == [] and found["ambiguous"][0]["apps"] == {"mcp__aa__proposal_open": "CookHoard", "mcp__bb__proposal_open": "Kafka's Hoard"}
    found = tool_serve.serve(names=["proposal_open"], in_hand=(["mcp__aa__find_recipes"], ["mcp__aa__get_recipe", "mcp__bb__doc_get"]))
    assert found["promote"] == ["mcp__aa__proposal_open"] and not found.get("ambiguous")
    assert tool_serve.serve(names=["proposal_open"], in_hand=([], ["mcp__bb__doc_get"]))["promote"] == ["mcp__bb__proposal_open"]


def test_a_turn_says_what_it_has_in_hand(monkeypatch):
    _connect(monkeypatch, aa="CookHoard", bb="Kafka's Hoard")
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda _owner: True)
    _desc, result = tool_serve.execute_lookup('{"names": ["proposal_open"]}', {"tools_in_hand": (["mcp__bb__docs_list"], ())})
    assert result["promote"] == ["mcp__bb__proposal_open"]


def test_without_anything_in_hand_the_choice_is_the_models(monkeypatch):
    _connect(monkeypatch, aa="CookHoard", bb="Kafka's Hoard")
    found = tool_serve.serve(names=["proposal_open"])
    assert found["promote"] == [] and len(found["ambiguous"][0]["choices"]) == 2


def test_who_opens_a_proposal_gets_the_tools_to_finish_it(monkeypatch):
    schemas = [{"type": "function", "function": {"name": f"mcp__aa__{name}", "description": "[MCP:CookHoard] x", "parameters": {"type": "object"}}}
               for name in ("proposal_open", "proposal_add", "proposal_ready", "proposal_list")]

    class Manager:
        def get_all_openai_schemas(self, _disabled=None):
            return schemas

    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: Manager())
    assert tool_serve.serve(names=["proposal_open"])["promote"] == [f"mcp__aa__proposal_{verb}" for verb in ("open", "add", "ready")]
    assert tool_serve.serve(names=["proposal_list"])["promote"] == ["mcp__aa__proposal_list"]


def test_with_native_tools_the_answer_names_them_and_their_definitions_come_in_the_next_round(monkeypatch):
    _connect(monkeypatch, bb="Kafka's Hoard")
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda _owner: True)
    asked = '{"names": ["proposal_open"], "query": "open a proposal"}'
    _desc, short = tool_serve.execute_lookup(asked, {"native_tools": True})
    _desc, whole = tool_serve.execute_lookup(asked, {})
    assert short["promote"] == whole["promote"] == ["mcp__bb__proposal_open"]
    assert "schema" not in short["lookup_tools"]["tools"][0] and "schema" in whole["lookup_tools"]["tools"][0]
    _desc, asked_for = tool_serve.execute_lookup('{"names": ["proposal_open"], "detail": "schema"}', {"native_tools": True})
    assert "schema" in asked_for["lookup_tools"]["tools"][0]
