from src import agent_loop


def test_coding_rules_treat_examples_as_format_not_data():
    rules = agent_loop._workspace_coding_rules("/app")
    assert "show the format, not data to match" in rules
    assert "will be run on other inputs" in rules


def test_coding_rules_prefer_the_named_library_when_paths_differ():
    rules = agent_loop._workspace_coding_rules("/app")
    assert "the named library's answer is the one to deliver" in rules


def test_coding_rules_remove_by_kind_and_stay_in_scope():
    rules = agent_loop._workspace_coding_rules("/app")
    assert "search for the kind and not only for the instances you saw first" in rules
    assert "Stay within the kinds the request names" in rules


def test_closing_audit_cleans_own_leftovers_but_keeps_sources():
    note = agent_loop.COMPLETION_AUDIT_NOTE
    assert "remove what you made only for your own use" in note
    assert "keep everything the task asked you to fetch, unpack, build or keep" in note


def test_audit_derives_documented_expectations_from_the_definition():
    note = agent_loop.COMPLETION_AUDIT_NOTE
    assert "from the documented definition itself" in note
    assert "never from what the current code returns" in note


def test_unattended_rules_for_acting_under_written_rules_are_general():
    directive = agent_loop.UNATTENDED_DIRECTIVE
    assert "list every condition the rules attach to that action" in directive
    assert "a condition that allows the action does not cancel one that forbids it" in directive
    assert "Refuse only what a rule forbids, and say which rule" in directive
    assert "comparing the same items before and after" in directive
    assert "finish what they confirmed and tell them the difference" in directive
    # Domain nouns of one benchmark do not belong in a general rule.
    for word in ("reservation", "insurance", "fares", "bags", "hf_", "embedding"):
        assert word not in directive and word not in agent_loop._workspace_coding_rules("/app")