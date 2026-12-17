"""A server the request names as the means of the task is offered whole."""
from src import named_mcp_server as nm


def _schema(server_id, label, tool):
    return {"type": "function", "function": {
        "name": f"mcp__{server_id}__{tool}", "description": f"[MCP:{label}] does {tool}",
        "parameters": {"type": "object", "properties": {}}}}


SCHEMAS = (
    [_schema("ab12", "billing", t) for t in ("find_invoice", "refund", "close_account", "send_message_to_user")]
    + [_schema("cd34", "email (ana@example.org)", t) for t in ("list_emails", "read_email", "send_email")]
    + [_schema("ef56", "warehouse", f"tool_{n}") for n in range(60)]
    + [{"type": "function", "function": {"name": "bash", "description": "Run a command."}}]
)


def test_servers_are_read_from_the_offered_schemas():
    found = nm.servers(SCHEMAS)
    assert sorted(found) == ["billing", "email", "warehouse"]  # the account in brackets is not part of the name
    assert found["billing"][0] == "mcp__ab12__find_invoice" and len(found["warehouse"]) == 60


def test_a_server_named_in_the_request_brings_all_its_tools():
    request = "You help customers. Use the MCP tools exposed by the `billing` server: start by greeting them."
    named = nm.named_server_tools(request, SCHEMAS)
    assert list(named) == ["billing"]
    assert named["billing"] == sorted(f"mcp__ab12__{t}" for t in
                                      ("find_invoice", "refund", "close_account", "send_message_to_user"))


def test_naming_takes_quotes_or_a_word_that_says_it_is_a_server():
    assert nm.names_server('Work through the "billing" tools only.', "billing")
    assert nm.names_server("Use the billing server for every change.", "billing")
    assert nm.names_server("Usa las herramientas del servidor billing.", "billing")
    assert nm.names_server("Everything goes through the tools of billing", "billing")
    # an ordinary word of the request is not a server being named
    assert not nm.names_server("Send an email to the customer about the billing dispute.", "email")
    assert not nm.names_server("Check the billing dispute and answer.", "billing")
    assert not nm.names_server("Use the available tools; then, separately, write about billing.", "billing")
    # part of a longer name does not count, and very short names never do
    assert not nm.names_server("Use the `billing-archive` server.", "billing")
    assert not nm.names_server("Use the `db` server.", "db")


def test_a_server_too_big_to_offer_whole_is_left_to_retrieval():
    request = "Use the `warehouse` server and the `billing` server."
    named = nm.named_server_tools(request, SCHEMAS)
    assert sorted(named) == ["billing"]
    assert sorted(nm.named_server_tools(request, SCHEMAS, max_tools=100)) == ["billing", "warehouse"]


def test_nothing_named_nothing_added():
    assert nm.named_server_tools("Fix the failing test in the parser.", SCHEMAS) == {}
    assert nm.named_server_tools("", SCHEMAS) == {} and nm.named_server_tools("Use the `billing` server.", []) == {}
