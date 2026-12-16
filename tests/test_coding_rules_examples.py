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

def test_coding_rules_prefer_the_named_library_when_paths_differ():
    rules = agent_loop._workspace_coding_rules("/app")
    assert "the named library's answer is the one to deliver" in rules
    assert "encode the query as a query" in rules

def test_coding_rules_ask_for_a_family_wide_search_when_removing():
    rules = agent_loop._workspace_coding_rules("/app")
    assert "search by the pattern of each kind the request names" in rules
    assert "Do not widen the change to kinds of values the request did not name" in rules
    assert "showing zero matches" in rules

def test_unattended_rules_only_exclude_options_a_policy_sentence_forbids():
    assert "Rule an option out only when a policy sentence forbids it" in agent_loop.UNATTENDED_DIRECTIVE

def test_unattended_rules_check_every_condition_of_an_action():
    assert "check every condition the policy attaches to that action" in agent_loop.UNATTENDED_DIRECTIVE
    assert "already been used or taken place" in agent_loop.UNATTENDED_DIRECTIVE

def test_audit_derives_documented_expectations_from_the_definition():
    note = agent_loop.COMPLETION_AUDIT_NOTE
    assert "from the documented definition itself" in note
    assert "never from what the current code returns" in note

def test_unattended_rules_compare_like_with_like_in_quotes():
    assert "compare like with like" in agent_loop.UNATTENDED_DIRECTIVE