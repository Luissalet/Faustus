"""A closing test run that was started and broke inside the runtime is not
the same as there being no tests, and it is not the project failing."""
from src import outcome_verification as ov
from src import project_tests as pt
from tests.test_agent_harness_functional import (  # noqa: F401 - `project` is a fixture
    _edit_call, _patch_common, _real_edit, _run, _scripted_stream, project,
)

_RAN_FINE = [{"tool": "bash", "exit_code": 0, "ok": True}]


def test_a_check_that_could_not_be_carried_out_is_never_a_pass():
    assert ov.verify_outcome(tool_results=_RAN_FINE)["outcome"] == ov.VERIFIED
    # no tests applied: says nothing either way, as before
    assert ov.verify_outcome(tool_results=_RAN_FINE, tests={"ran": False, "inconclusive": True})["outcome"] == ov.VERIFIED
    broken = ov.verify_outcome(tool_results=_RAN_FINE,
                               tests={"ran": False, "inconclusive": True, "verifier_error": True, "summary": "broke"})
    assert broken["outcome"] != ov.VERIFIED
    assert [r["kind"] for r in broken["reasons"]] == ["tests_not_carried_out"]


def test_the_loop_closes_uncertain_and_asks_for_no_repair(project, monkeypatch):
    _patch_common(monkeypatch, settings={"agent_project_tests": True}, tool_exec=_real_edit(project))

    def _boom(*args, **kwargs):
        raise RuntimeError("the runner wrapper broke")
    monkeypatch.setattr(pt, "run_for_turn", _boom)
    calls = _scripted_stream(monkeypatch, [
        (_edit_call("src/calc.py", "return a - b", "return a * b"), "tool_calls"),     # still wrong
        ("Hecho: he corregido src/calc.py.", "stop"),
    ])
    events = _run(project)
    statuses = [e["status"] for e in events if e.get("type") == "harness_check"]
    assert "tests_running" in statuses
    assert "verified" not in statuses and "tests_failed" not in statuses, statuses
    assert calls["n"] == 2                                   # no round was spent repairing the project
    closing = [e for e in events if e.get("type") == "harness_check" and isinstance(e.get("tests"), dict)]
    assert closing and closing[-1]["tests"].get("verifier_error") is True
    assert closing[-1]["verification"]["outcome"] != "verified"


def test_why_the_earlier_state_was_not_looked_at_is_recorded(tmp_path):
    spec = {"kind": "pytest", "argv": ["py", "-m", "pytest"]}
    res = pt.compare_with_baseline(str(tmp_path), None, spec, {"failures": ["tests/test_a.py::test_a"], "ran": True})
    assert res["attribution"] == "unknown" and res["not_compared"] == "no checkpoint of the earlier state"
    assert pt.compact(res)["not_compared"] == "no checkpoint of the earlier state"
    res = pt.compare_with_baseline(str(tmp_path), "abc", {"kind": "custom"}, {"failures": ["x"], "ran": True})
    assert res["attribution"] == "declared" and res["not_compared"] == "not a pytest run"
