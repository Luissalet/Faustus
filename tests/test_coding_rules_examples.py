from src import agent_loop


def test_coding_rules_treat_examples_as_format_not_data():
    rules = agent_loop._workspace_coding_rules("/app")
    assert "show the format, not data to match" in rules
    assert "will be run on other inputs" in rules


def test_closing_audit_cleans_test_builds_but_keeps_sources():
    note = agent_loop.COMPLETION_AUDIT_NOTE
    assert "__pycache__" in note and "compiled test executable" in note
    assert "must hold nothing else" in note
    assert "source trees, packaging metadata" in note