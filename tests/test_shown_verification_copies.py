"""What a verification hands on carries test names without the values the tests were run with,
and whose each failure is was settled before that, on the failures as they were read."""
import copy
import json

from src import auto_review
from src import dispatch
from src import project_tests as pt
from src import robot_projection
from src import verification as ver
from src import workspace_checkpoints as wc

A = "tests/test_x.py::test_order[DEMO_MARKER - oldA]"
B = "tests/test_x.py::test_order[DEMO_MARKER - oldB]"
CUT_1 = "tests/test_x.py::test_cut[DEMO_MARKER - ol"
CUT_2 = "tests/test_x.py::test_cut[DEMO_MARKER - ne"
CUT = "tests/test_x.py::test_cut[...]"
SPEC = {"kind": "pytest", "argv": ["python", "-m", "pytest"], "label": "pytest -q"}


def _runs(monkeypatch, now, before=None, spec=None):
    """The project's run gives `now`; the same tests on the earlier state give `before`."""
    results = [{"ran": True, "ok": False, "inconclusive": False, "kind": "pytest", "label": "pytest -q",
                "command": "pytest -q", "summary": "failed", "related_files": ["tests/test_x.py"],
                "output_tail": "", **now}]
    if before is not None:
        results.append({"ran": True, "ok": False, "inconclusive": False, **before})
    calls = []

    def run_tests(workspace, spec, **kw):
        calls.append(kw)
        return copy.deepcopy(results[min(len(calls), len(results)) - 1])

    monkeypatch.setattr(wc, "export_tree", lambda workspace, sha, tmp: True)
    monkeypatch.setattr(pt, "run_tests", run_tests)
    monkeypatch.setattr(pt, "detect_command", lambda kind, workspace, override=None: dict(spec or SPEC))
    monkeypatch.setattr(dispatch, "_verification_spec", lambda workspace, verify: (dict(spec or SPEC), "auto"))


def _job(tmp_path):
    return dispatch.DispatchJob("example-user", {"tasks": [{"name": "w", "instruction": "do it"}]},
                                str(tmp_path), "", "m", None, "t")


def _bullets(text):
    return [line for line in text.splitlines() if line.startswith("- ")]


def test_with_no_earlier_state_the_failures_still_leave_without_values(tmp_path, monkeypatch):
    a = f"{A} — AssertionError"
    _runs(monkeypatch, {"failures": [a, CUT_1], "unclear_ids": [CUT_1]})
    out = ver.run_verifier("tests", str(tmp_path))
    assert out["attribution"] == "unknown" and out["not_compared"].startswith("no checkpoint")
    assert out["new_failures"] == out["after"]["failed"] == [pt.shown_failure(a), CUT]
    assert out["after"]["whose"] == ["unknown", "unknown"]
    assert "DEMO_MARKER" not in json.dumps(out) and "unclear_ids" not in json.dumps(out)
    _runs(monkeypatch, {"failures": [a, CUT_1], "unclear_ids": [CUT_1]})
    d = dispatch.run_verification(str(tmp_path), "", [])
    assert d["failures"] == d["new_failures"] == [pt.shown_failure(a), CUT] and d["failure_whose"] == ["unknown", "unknown"]
    assert d["attribution"] == "unknown" and "DEMO_MARKER" not in json.dumps(d) and "unclear_ids" not in d
    assert not any("already failed" in line or "matched with nothing" in line
                   for line in _bullets(dispatch._fixer_instruction(_job(tmp_path), d, 1)))


def test_two_values_of_one_test_keep_each_its_own_attribution(tmp_path, monkeypatch):
    a, b = f"{A} — AssertionError", f"{B} — AssertionError"
    shown_a, shown_b = pt.shown_failure(a), pt.shown_failure(b)
    assert shown_a != shown_b and "DEMO_MARKER" not in shown_a + shown_b
    _runs(monkeypatch, {"failures": [a, b]}, {"failures": [a]})
    out = ver.run_verifier("tests", str(tmp_path), checkpoint_sha="abc123", changed=["src/x.py"])
    assert out["attribution"] == "compared"
    assert out["preexisting"] == [shown_a] and out["new_failures"] == [shown_b] and "unattributed" not in out
    assert out["after"]["failed"] == [shown_a, shown_b] and out["after"]["whose"] == ["earlier", "change"]
    assert out["baseline"]["failed"] == [shown_a]
    assert "DEMO_MARKER" not in json.dumps(out)
    # one failed before and is named as passed now; the other failed before and is not seen now
    _runs(monkeypatch, {"failures": [f"{CUT_1}"], "unclear_ids": [CUT_1], "passed_ids": [A]}, {"failures": [a, b]})
    out = ver.run_verifier("tests", str(tmp_path), checkpoint_sha="abc123")
    assert out["fixed"] == [shown_a] and out["unconfirmed"] == [shown_b] and out["new_failures"] == [CUT]
    assert "DEMO_MARKER" not in json.dumps(out)


def test_an_earlier_failure_beside_one_matched_with_nothing_is_not_a_run_of_earlier_failures_only(tmp_path, monkeypatch):
    a = f"{A} — AssertionError"
    now, before = {"failures": [a, CUT_1], "unclear_ids": [CUT_1]}, {"failures": [a]}
    _runs(monkeypatch, now, before)
    out = ver.run_verifier("tests", str(tmp_path), checkpoint_sha="abc123")
    assert out["preexisting"] == [pt.shown_failure(a)] and out["new_failures"] == out["unattributed"] == [CUT]
    assert out["after"]["whose"] == ["earlier", "unknown"]
    carried = auto_review.verification_from_run_verifier(out)
    assert carried.pre_existing_only is False and carried.failures == (CUT,)
    # the same when whoever calls lists it apart from the new ones
    carried = auto_review.verification_from_run_verifier(dict(out, new_failures=[]))
    assert carried.pre_existing_only is False and carried.failures == (CUT,)
    _runs(monkeypatch, now, before)
    d = dispatch.run_verification(str(tmp_path), "", [], checkpoint_sha="abc123")
    assert "pre_existing_only" not in d and dispatch.verification_failed(d)
    assert d["pre_existing"] == [pt.shown_failure(a)] and d["unattributed"] == [CUT]
    assert d["failure_whose"] == ["earlier", "unknown"] and "unclear_ids" not in d
    first, second = _bullets(dispatch._fixer_instruction(_job(tmp_path), d, 1))
    assert "already failed before" in first and "whose it is is not known" in second
    told = robot_projection._verification(d)
    assert told["failures"] == d["failures"] and told["failure_whose"] == ["earlier", "unknown"]
    assert told["unattributed"] == [CUT] and "failures_key" not in told and "output_tail" not in told
    # the control: without the one matched with nothing, the run is one of earlier failures only
    _runs(monkeypatch, {"failures": [a]}, before)
    d = dispatch.run_verification(str(tmp_path), "", [], checkpoint_sha="abc123")
    assert d.get("pre_existing_only") is True and not dispatch.verification_failed(d)
    _runs(monkeypatch, {"failures": [a]}, before)
    alone = ver.run_verifier("tests", str(tmp_path), checkpoint_sha="abc123")
    assert auto_review.verification_from_run_verifier(alone).pre_existing_only is True


def test_two_pieces_of_one_name_that_are_shown_alike_stay_two(tmp_path, monkeypatch):
    now = {"failures": [CUT_1, CUT_2], "unclear_ids": [CUT_1, CUT_2]}
    before = {"failures": [CUT_1], "unclear_ids": [CUT_1]}
    _runs(monkeypatch, now, before)
    out = ver.run_verifier("tests", str(tmp_path), checkpoint_sha="abc123")
    assert out["after"]["failed"] == [CUT, CUT] and out["after"]["whose"] == ["unknown", "unknown"]
    assert out["new_failures"] == out["unattributed"] == [CUT, CUT] and out["preexisting"] == [] and out["fixed"] == []
    _runs(monkeypatch, now, before)
    d = dispatch.run_verification(str(tmp_path), "", [], checkpoint_sha="abc123")
    assert d["failures"] == [CUT, CUT] and d["failure_whose"] == ["unknown", "unknown"] and "pre_existing" not in d
    # two rounds whose failures only read alike did not leave the same thing behind
    _runs(monkeypatch, {"failures": [CUT_1], "unclear_ids": [CUT_1]})
    one = dispatch.run_verification(str(tmp_path), "", [])
    _runs(monkeypatch, {"failures": [CUT_2], "unclear_ids": [CUT_2]})
    other = dispatch.run_verification(str(tmp_path), "", [])
    job = _job(tmp_path)
    assert one["failures"] == other["failures"] and one["failures_key"] != other["failures_key"]
    assert dispatch._round_artifact(job, one) != dispatch._round_artifact(job, other)
    assert dispatch._round_artifact(job, one) == dispatch._round_artifact(job, copy.deepcopy(one))
    _runs(monkeypatch, {"failures": [CUT_1], "unclear_ids": [CUT_1]})
    assert dispatch.run_verification(str(tmp_path), "", [])["failures_key"] == one["failures_key"]     # the same failures again
    # the mark is made with something only this process holds: nobody can try names against it
    assert one["failures_key"] != pt.failures_key({"failures": [CUT_1]})
    assert pt.failures_key({"failures": [CUT_1]}, salt="s") != pt.failures_key({"failures": [CUT_1]}, salt="t")
    assert "DEMO_MARKER" not in dispatch._round_artifact(job, one) + json.dumps(one)


def test_two_failures_cut_to_the_same_text_are_not_given_the_same_attribution(tmp_path, monkeypatch):
    long = "tests/test_x.py::test_" + "a" * 220
    one, two = long + "_one", long + "_two"
    _runs(monkeypatch, {"failures": [one, two]}, {"failures": [one]})
    d = dispatch.run_verification(str(tmp_path), "", [], checkpoint_sha="abc123")
    assert d["failures"][0] == d["failures"][1] and d["failure_whose"] == ["earlier", "change"]
    first, second = _bullets(dispatch._fixer_instruction(_job(tmp_path), d, 1))
    assert "already failed before" in first and "already failed before" not in second
    # a verdict kept from before whose was recorded has only the lists, and is read as it was
    kept = {k: v for k, v in d.items() if k != "failure_whose"}
    assert all("already failed before" in line for line in _bullets(dispatch._fixer_instruction(_job(tmp_path), kept, 1)))


def test_the_output_is_shown_first_and_cut_after(tmp_path, monkeypatch):
    plain = "tests/[v2]/test_x.py::test_plain"
    tail = (f"FAILED tests/test_x.py::test_order[DEMO_MARKER - {'v' * 1490}] - AssertionError\n"
            f"_____ test_order[DEMO_MARKER - oldA] _____\nFAILED {plain} - boom\n")
    _runs(monkeypatch, {"failures": [f"{A} — AssertionError", f"{plain} — boom"], "output_tail": tail})
    d = dispatch.run_verification(str(tmp_path), "", [])
    assert len(d["output_tail"]) <= 1500 and "vvvv" not in d["output_tail"] and "DEMO_MARKER" not in json.dumps(d)
    assert f"FAILED {plain} - boom" in d["output_tail"] and d["failures"][1] == f"{plain} — boom"    # brackets in a path are no values
    # shown once is shown: doing it again changes nothing
    assert [pt.shown_failure(f) for f in d["failures"]] == d["failures"]
    assert pt.shown_output(d["output_tail"]) == d["output_tail"]
    kept = {k: d[k] for k in dispatch._TESTS_BLOCK_KEYS if k in d}
    assert {"failures", "output_tail", "failure_whose", "attribution"} <= set(kept) and "failures_key" not in kept


def test_a_check_with_no_failures_of_its_own_keeps_its_label_as_it_is(tmp_path, monkeypatch):
    spec = {"kind": "custom", "argv": ["check"], "label": "check tests/a.py::t[x y]"}
    a = f"{A} — AssertionError"
    _runs(monkeypatch, {"failures": [a]}, {"failures": [a]}, spec=spec)
    out = ver.run_verifier("lint", str(tmp_path), checkpoint_sha="abc123")
    assert out["preexisting"] == ["lint: check tests/a.py::t[x y]"]
    assert out["after"]["failed"] == out["baseline"]["failed"] == [pt.shown_failure(a)]
    assert pt.whose_failures({"failures": [a], "attribution": "declared"}) == ["declared"]
    assert pt.failures_key({"failures": []}) == "" and pt.failures_key({}) == ""
