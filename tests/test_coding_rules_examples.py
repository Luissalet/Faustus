from src import agent_loop


def test_coding_rules_treat_examples_as_format_not_data():
    rules = agent_loop._workspace_coding_rules("/app")
    assert "show the format, not data to match" in rules
    assert "will be run on other inputs" in rules