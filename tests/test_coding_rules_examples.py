from src import agent_loop


def test_general_rules_carry_no_nouns_of_one_task_family():
    texts = (agent_loop.UNATTENDED_DIRECTIVE, agent_loop.COMPLETION_AUDIT_NOTE,
             agent_loop._workspace_coding_rules("/app"), agent_loop._DOMAIN_RULES["files"])
    for word in ("reservation", "insurance", "fares", "bags", "hf_", "embedding", "hidden test", "checker",
                 "airline", "flight", "booking", "customer", "refund", "fee", "credit", "money", "price",
                 "payment", "transaction", "send_message_to_user", "kata"):
        for text in texts:
            assert word not in text.lower(), word


def test_an_unattended_run_is_told_it_cannot_ask_and_what_it_may_use():
    directive = agent_loop.UNATTENDED_DIRECTIVE
    assert "Nobody can answer a question or approve anything until this run ends" in directive
    assert "package managers, git and the network are yours to use" in directive
    assert "instead of stopping at a plan or at partial progress" in directive
    assert "Do not infer consent for commitments the request does not cover" in directive


def test_a_deviation_is_checked_and_reported_without_dropping_what_was_authorized():
    directive = agent_loop.UNATTENDED_DIRECTIVE
    assert "check the actual state before repeating anything" in directive
    assert "carry out everything still authorized and feasible" in directive
    assert "pause" not in directive


def test_the_closing_audit_keeps_deliverables_and_removes_only_own_leftovers():
    note = agent_loop.COMPLETION_AUDIT_NOTE
    assert "Remove only your own unneeded temporary artifacts" in note
    assert "Preserve existing work and all requested deliverables" in note
    assert "Derive expected results independently from the specified sources" in note


def test_the_contract_rule_fixes_no_value_and_allows_a_requested_change():
    rules = agent_loop._DOMAIN_RULES["files"]
    line = next(l for l in rules.splitlines() if "observable contracts" in l)
    # a predicate may return False by contract; a requested migration may change a shape
    for fixed in ("`None`", "null", "`False`", "getter", "stays a", "exactly"):
        assert fixed not in line, fixed
    assert "except where the request asks to change them" in line
    assert "check how the result is used before choosing" in line
    both = next(l for l in rules.splitlines() if "makes an existing check fail" in l)
    assert "first look for an implementation that satisfies both the request and the check as it stands" in both
    assert "only when you can show that no such implementation exists" in both


def test_two_routes_that_disagree_are_not_settled_by_preference():
    directive = agent_loop.UNATTENDED_DIRECTIVE
    assert "When two ways of getting the same result disagree, find out why before choosing between them" in directive
    assert "goes through what the request names or says is at hand stands, unless the request says otherwise" in directive
