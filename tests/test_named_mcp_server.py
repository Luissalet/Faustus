"""A server the request picks as the means of the task is offered whole; the
pick has to be positive, unambiguous and within budget."""
from src import named_mcp_server as nm


def _schema(server_id, label, tool, pad=0):
    return {"type": "function", "function": {
        "name": f"mcp__{server_id}__{tool}", "description": f"[MCP:{label}] does {tool}" + " x" * pad,
        "parameters": {"type": "object", "properties": {}}}}


BILLING = ("find_invoice", "refund", "close_account", "send_message_to_user")
SCHEMAS = (
    [_schema("ab12", "billing", t) for t in BILLING]
    + [_schema("cd34", "email (ana@example.org)", t) for t in ("list_emails", "read_email", "send_email")]
    + [_schema("ef56", "warehouse", f"tool_{n}") for n in range(60)]
    + [{"type": "function", "function": {"name": "bash", "description": "Run a command."}}]
)


def test_connections_are_read_from_the_offered_schemas():
    found = nm.connections(SCHEMAS)
    assert sorted(found) == ["ab12", "cd34", "ef56"]
    assert found["cd34"]["name"] == "email" and found["cd34"]["identity"] == "ana@example.org"
    assert found["ab12"]["tools"][0] == "mcp__ab12__find_invoice" and len(found["ef56"]["tools"]) == 60
    assert found["ab12"]["chars"] > 0


def test_a_server_picked_as_the_means_brings_all_its_tools():
    request = "You help customers. Use the MCP tools exposed by the `billing` server: start by greeting them."
    picked = nm.named_server_tools(request, SCHEMAS)
    assert picked == {"ab12": sorted(f"mcp__ab12__{t}" for t in BILLING)}
    assert nm.server_names(picked, SCHEMAS) == ["billing"]


def test_the_name_has_to_stand_next_to_a_word_that_says_it_is_a_server():
    for text in ("Use the billing server for every change.",
                 "Usa las herramientas del servidor billing.",
                 'Work with the server named "billing".',
                 "Connect through MCP `billing` and close the account.",
                 "Everything goes through the `billing` MCP server."):
        assert nm.names_server(text, "billing"), text
    for text in ('Rename the column "billing" to "amount".',          # a quoted word is not a server
                 "Use the warehouse server for billing.",              # another server; billing is the topic
                 "Send an email to the customer about the billing dispute.",
                 "Check the `billing` table and answer.",
                 "Use the `billing-archive` server.",                  # part of a longer name
                 "Use the available tools; then, separately, write about billing."):
        assert not nm.names_server(text, "billing"), text
    assert not nm.names_server("Use the `db` server.", "db")  # too short to be told apart from a word


def test_a_server_the_request_rules_out_is_not_picked():
    assert not nm.names_server("Do not use the billing server.", "billing")
    assert not nm.names_server("Work without the billing server this time.", "billing")
    both = [_schema("ab12", "billing", "refund"), _schema("gh78", "warehouse", "stock")]
    picked = nm.named_server_tools("No uses el servidor billing. Usa el servidor warehouse.", both)
    assert picked == {"gh78": ["mcp__gh78__stock"]}
    # ruled out once, asked for elsewhere: in doubt, retrieval stands
    assert not nm.names_server("Never use the billing server for refunds. Use the billing server to look up.",
                               "billing")


def test_two_connections_with_one_name_need_the_request_to_say_which():
    twin = [_schema("old1", "billing (old)", "refund"), _schema("new1", "billing (new)", "refund"),
            _schema("new1", "billing (new)", "close_account")]
    assert nm.named_server_tools("Use the billing server.", twin) == {}
    assert nm.named_server_tools("Use the billing server, the new one.", twin) == {
        "new1": ["mcp__new1__close_account", "mcp__new1__refund"]}
    assert nm.named_server_tools("Use the billing server: compare old and new.", twin) == {}


def test_the_budget_counts_everything_picked_together():
    request = "Use the `warehouse` server and the `billing` server."
    assert nm.named_server_tools(request, SCHEMAS) == {}  # 64 tools: nothing is half-picked
    assert sorted(nm.named_server_tools(request, SCHEMAS, max_tools=100)) == ["ab12", "ef56"]
    wordy = [_schema("ab12", "billing", t, pad=6000) for t in BILLING]
    assert nm.named_server_tools("Use the billing server.", wordy) == {}  # the schema text is the cost
    assert nm.named_server_tools("Use the billing server.", wordy, max_chars=200_000) != {}


def test_nothing_picked_nothing_added():
    assert nm.named_server_tools("Fix the failing test in the parser.", SCHEMAS) == {}
    assert nm.named_server_tools("", SCHEMAS) == {} and nm.named_server_tools("Use the `billing` server.", []) == {}
