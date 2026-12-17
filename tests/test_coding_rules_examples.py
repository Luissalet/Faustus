from src import agent_loop


def test_general_rules_carry_no_nouns_of_one_task_family():
    texts = (agent_loop.UNATTENDED_DIRECTIVE, agent_loop.COMPLETION_AUDIT_NOTE,
             agent_loop._workspace_coding_rules("/app"))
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
