import json

from src.agent_harness import TurnLedger
from src.output_flipflop import MAX_BYTES, audit_addendum, changed_answers, snapshot


def test_revisions_are_bounded_and_do_not_reveal_contents(tmp_path):
    versions = {}
    out = tmp_path / "report.md"
    for i, data in enumerate(("old", "new", "new", "private-value")):
        out.write_text(data)
        snapshot(versions, [str(out)], str(tmp_path), i, "Save the summary to report.md.")
    changes = changed_answers(versions)
    assert len(changes) == 1 and [r for r, _ in changes[0][1]] == [1, 3]
    assert "private-value" not in repr(versions)
    note = audit_addendum(changes)
    assert "report.md" in note and "private-value" not in note


def test_observed_paths_are_not_automatically_outputs(tmp_path):
    versions = {}
    paths = ["progress.json", "settings.ini", ".env", "data.csv", "run.py", "report.md"]
    for i in range(2):
        for name in paths:
            (tmp_path / name).write_text(str(i))
        (tmp_path / "report.md").write_bytes(b"x" * (MAX_BYTES + 1))
        snapshot(versions, paths, str(tmp_path), i, "Read data.csv. Write the report to report.md.")
    assert not versions and audit_addendum([]) == ""


def test_paths_outside_workspace_are_not_read(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "secret.txt").write_text("private-value")
    versions = {}
    snapshot(versions, ["../secret.txt"], str(work), 1, "Save to `../secret.txt`.")
    assert versions == {}


def test_ledger_requires_successful_output_writes(tmp_path):
    ledger = TurnLedger(str(tmp_path), "Save totals to totals.csv.")
    out = tmp_path / "totals.csv"
    command = json.dumps({"command": "echo 42 > totals.csv"})
    out.write_text("42")
    ledger.record("bash", command, {"output": "", "exit_code": 0}, 1)
    out.write_text("41")
    ledger.record("bash", "cat totals.csv", {"output": "41", "exit_code": 0}, 2)
    ledger.record("bash", "cat totals.csv > debug.txt", {"exit_code": 0}, 3)
    ledger.record("bash", command, {"exit_code": 1}, 4)
    assert not changed_answers(ledger.file_versions)
    ledger.record("write_file", '{"path":"totals.csv","content":"41"}', {"exit_code": 0}, 5)
    assert [r for r, _ in ledger.file_versions["totals.csv"]] == [1, 5]
