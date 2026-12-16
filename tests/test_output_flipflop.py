from src.agent_harness import TurnLedger
from src.output_flipflop import audit_addendum, changed_answers, snapshot


def test_replaced_answer_is_named(tmp_path):
    versions = {}
    out = tmp_path / "result.txt"
    out.write_text("MTEB: Massive Text Embedding Benchmark\n")
    snapshot(versions, [str(out)], str(tmp_path), 6)
    snapshot(versions, [str(out)], str(tmp_path), 7)  # unchanged: no new version
    out.write_text("HumanEval: Benchmarking Python code generation\n")
    snapshot(versions, ["result.txt"], str(tmp_path), 9)
    changed = changed_answers(versions)
    assert len(changed) == 1 and [r for r, _ in changed[0][1]] == [6, 9]
    note = audit_addendum(changed)
    assert note.startswith("\n10.") and "MTEB" in note and "HumanEval" in note and "round 9" in note


def test_scripts_temp_and_big_files_are_ignored(tmp_path):
    versions = {}
    script = tmp_path / "run.py"
    big = tmp_path / "out.json"
    for i in range(2):
        script.write_text(f"print({i})")
        big.write_text("x" * 5000 + str(i))
        snapshot(versions, [str(script), str(big), "/tmp/scratch.txt"], str(tmp_path), i)
    assert changed_answers(versions) == []
    assert audit_addendum([]) == ""


def test_ledger_records_versions_from_shell_calls(tmp_path):
    ledger = TurnLedger(str(tmp_path))
    out = tmp_path / "answer.txt"
    out.write_text("42")
    ledger.record("bash", '{"command": "echo 42 > answer.txt"}', {"output": "", "exit_code": 0}, 1)
    out.write_text("41")
    ledger.record("bash", '{"command": "echo 41 > answer.txt"}', {"output": "", "exit_code": 0}, 2)
    assert len(changed_answers(getattr(ledger, "file_versions", {}))) == 1