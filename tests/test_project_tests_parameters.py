"""A test's name is read whole, values included, to tell cases apart; and shown without them."""
import copy
import json

import pytest

from src import project_tests as pt
from src import suite_outcome as so

A = "tests/test_x.py::test_order[DEMO_MARKER - oldA]"
B = "tests/test_x.py::test_order[DEMO_MARKER - oldB]"
SPEC = {"kind": "pytest", "argv": ["python", "-m", "pytest"]}


def _summary(*lines, counts="2 failed, 1 passed"):
    return "=========================== short test summary info ===========================\n" + \
        "\n".join(lines) + f"\n========================= {counts} in 0.1s =========================\n"


def test_two_cases_of_one_test_are_two_names_whatever_their_values_hold():
    out = _summary(f"FAILED {A} - AssertionError: assert [1] == [2]", f"FAILED {B} - AssertionError: other",
                   "FAILED tests/test_x.py::test_spaces[a b] - AssertionError",
                   "FAILED tests/test_x.py::test_spaces[a c] - AssertionError",
                   "FAILED tests/test_x.py::test_nested[a[b] - c] - AssertionError",
                   "FAILED tests/[v2]/test_x.py::test_x[DEMO_MARKER - old] - boom",
                   "FAILED tests/test_x.py::test_plain - assert [1] == [2]",
                   "FAILED tests/test_x.py::TestC::test_m[x-1]",
                   "ERROR tests/test_broken.py - ImportError: no module named shop",
                   "ERROR tests/test_broken.py", counts="8 failed, 2 errors")
    parsed = pt.parse_output("pytest", 1, out)
    assert [pt._failure_id(f) for f in parsed["failures"]] == [
        A, B, "tests/test_x.py::test_spaces[a b]", "tests/test_x.py::test_spaces[a c]",
        "tests/test_x.py::test_nested[a[b] - c]", "tests/[v2]/test_x.py::test_x[DEMO_MARKER - old]",
        "tests/test_x.py::test_plain", "tests/test_x.py::TestC::test_m[x-1]", "tests/test_broken.py", "tests/test_broken.py"]
    assert parsed["failures"][0] == f"{A} — AssertionError: assert [1] == [2]"      # the message is the message
    assert parsed["failures"][6] == "tests/test_x.py::test_plain — assert [1] == [2]"
    assert "unclear_ids" not in parsed
    # the same for what the runner names as passed
    passed = _summary(f"PASSED {A}", f"PASSED {B}", "PASSED tests/test_x.py::test_spaces[a b]", "PASSED tests/test_x.py::test_plain",
                      counts="4 passed")
    ids, _ = pt._passes_the_runner_named(passed)
    assert ids == [A, B, "tests/test_x.py::test_spaces[a b]", "tests/test_x.py::test_plain"]


def test_a_name_that_cannot_be_read_whole_is_kept_apart_and_never_taken_for_another():
    cut_a, cut_b = "tests/test_x.py::test_cut[DEMO_MARKER - ol", "tests/test_x.py::test_cut[DEMO_MARKER - ne"
    odd = "tests/test_x.py::test_odd[a] b] - AssertionError"
    parsed = pt.parse_output("pytest", 1, _summary(f"FAILED {cut_a}", f"FAILED {cut_b}", f"FAILED {odd}", counts="3 failed"))
    assert parsed["failures"] == [cut_a, cut_b, odd] and parsed["unclear_ids"] == [cut_a, cut_b, odd]
    assert pt._node_and_message("tests/a.py::test_x and more") is None                     # not a line of the summary
    # a close that may not be the close: what follows holds a closing bracket nothing opened
    doubt = "tests/test_x.py::test_order[ok] - DEMO_MARKER] - AssertionError"
    assert pt._node_and_message(doubt) == (doubt, "", False)
    assert pt._node_and_message("tests/test_x.py::test_order[ok]DEMO_MARKER]") == ("tests/test_x.py::test_order[ok]DEMO_MARKER]", "", False)
    assert pt._node_and_message("tests/a.py::t[a] - assert [1] == [2]") == ("tests/a.py::t[a]", "assert [1] == [2]", True)
    for text in (doubt, "tests/test_x.py::test_order[ok]DEMO_MARKER]"):
        assert pt.shown_failure(text) == "tests/test_x.py::test_order[...]"
        assert pt._hide_values("FAILED " + text) == "FAILED tests/test_x.py::test_order[...]"


def test_values_that_hold_the_separator_of_a_kept_failure_do_not_cut_its_name():
    name = "tests/test_x.py::test_order[first — DEMO_MARKER]"
    other = "tests/test_x.py::test_order[first — OTHER]"
    parsed = pt.parse_output("pytest", 1, _summary(f"FAILED {name} - AssertionError: a — b", f"FAILED {other}"))
    assert parsed["failures"] == [f"{name} — AssertionError: a — b", other] and "unclear_ids" not in parsed
    assert [pt._failure_id(f) for f in parsed["failures"]] == [name, other]
    assert pt._split_failure(parsed["failures"][0]) == (name, "AssertionError: a — b")
    assert pt._split_failure("tests/a.py::test_x — msg — more") == ("tests/a.py::test_x", "msg — more")
    assert pt._split_failure("not ok 3 - name — detail") == ("not ok 3 - name", "detail") and pt._split_failure("") == ("", "")
    shown = pt.shown_failure(parsed["failures"][0])
    assert "DEMO_MARKER" not in shown and shown.endswith("] — AssertionError: a — b") and shown.startswith("tests/test_x.py::test_order[#")
    assert pt.shown_failure(shown) == shown and pt.shown_failure(other) != pt.shown_failure(name)
    assert pt._test_files_from_failures(parsed["failures"]) == ["tests/test_x.py"]
    cut = "tests/test_x.py::test_order[first — DEMO"                         # cut inside the values: the whole text is the name
    assert pt._split_failure(cut) == (cut, "") and pt.shown_failure(cut) == "tests/test_x.py::test_order[...]"
    assert pt._node_and_message("tests/a.py::test_x") == ("tests/a.py::test_x", "", True)
    assert pt._node_and_message("") is None


def _compared(monkeypatch, tmp_path, before, now, **extra):
    from src import workspace_checkpoints as wc
    monkeypatch.setattr(wc, "export_tree", lambda workspace, sha, tmp: True)
    base = {"ran": True, "ok": False, "inconclusive": False, **before}
    monkeypatch.setattr(pt, "run_tests", lambda *a, **k: copy.deepcopy(base))
    current = {"ran": True, "ok": False, "kind": "pytest", "label": "pytest -q", "summary": "failed",
               "related_files": ["tests/test_x.py"], "output_tail": "", **now, **extra}
    return pt.compare_with_baseline(str(tmp_path), "abc123", SPEC, current)


def test_two_values_of_the_same_test_are_attributed_each_on_its_own(tmp_path, monkeypatch):
    a, b = f"{A} — AssertionError", f"{B} — AssertionError"
    res = _compared(monkeypatch, tmp_path, {"failures": [a]}, {"failures": [a, b]})
    assert res["pre_existing"] == [a] and res["new_failures"] == [b] and "unattributed" not in res
    # one failed before and passes now, by name; the other fails now
    res = _compared(monkeypatch, tmp_path, {"failures": [a]}, {"failures": [b]}, passed_ids=[A])
    assert res["fixed"] == [a] and res["new_failures"] == [b] and res["pre_existing"] == []
    res = _compared(monkeypatch, tmp_path, {"failures": [a]}, {"failures": [b]}, passed_ids=[B.replace("oldB", "oldC")])
    assert res["fixed"] == [] and res["unconfirmed"] == [a]


def test_a_name_not_read_whole_is_matched_with_nothing_from_the_earlier_state(tmp_path, monkeypatch):
    cut = "tests/test_x.py::test_cut[DEMO_MARKER - ol"
    plain = "tests/test_x.py::test_plain — AssertionError"
    # the same cut text failed before too: the same beginning is not the same test
    res = _compared(monkeypatch, tmp_path, {"failures": [cut, plain], "unclear_ids": [cut]},
                    {"failures": [cut, plain], "unclear_ids": [cut]})
    assert res["pre_existing"] == [plain] and res["new_failures"] == [cut] and res["unattributed"] == [cut]
    assert not res.get("pre_existing_only")
    message = pt.failure_message(res)
    assert ("- tests/test_x.py::test_cut[...] (its name could not be read whole from the output, so it was matched with "
            "nothing from the state before your change: whose it is is not known)") in message
    assert "- tests/test_x.py::test_plain — AssertionError (this one already failed before your change)" in message
    assert "DEMO_MARKER" not in message
    # unclear only on the earlier side: still matched with nothing
    res = _compared(monkeypatch, tmp_path, {"failures": [cut], "unclear_ids": [cut]}, {"failures": [cut]})
    assert res["pre_existing"] == [] and res["unattributed"] == [cut]


def test_a_name_not_read_whole_is_no_one_s_pass(tmp_path, monkeypatch):
    cut, doubt = "tests/test_x.py::test_order[cut", "tests/test_x.py::test_order[ok] - more]"
    # the runner's own summary: the lines are counted, and only names read whole are evidence
    summary = _summary(f"PASSED {cut}", f"PASSED {doubt}", f"PASSED {A}", "PASSED tests/test_x.py::test_plain",
                       "FAILED tests/test_x.py::test_other - AssertionError", counts="1 failed, 4 passed")
    ids, rest = pt._passes_the_runner_named(summary)
    assert ids == [A, "tests/test_x.py::test_plain"] and "PASSED" not in rest
    assert pt._passes_the_runner_named(summary.replace("4 passed", "3 passed")) == ([], summary.replace("4 passed", "3 passed"))
    # one name read whole and one cut, in a summary of two passes: the one that was identified is kept
    two = _summary(f"PASSED {A}", f"PASSED {cut}", counts="2 passed")
    assert pt._passes_the_runner_named(two)[0] == [A]
    a_failed, cut_failed = f"{A} — AssertionError", cut
    both = _compared(monkeypatch, tmp_path, {"failures": [a_failed, cut_failed], "unclear_ids": [cut]},
                     {"failures": ["tests/test_x.py::test_other — AssertionError"]}, passed_ids=pt._passes_the_runner_named(two)[0])
    assert both["fixed"] == [a_failed] and both["unconfirmed"] == [cut_failed]
    only_unclear = _summary(f"PASSED {cut}", counts="1 passed")
    assert pt._passes_the_runner_named(only_unclear)[0] == []                       # counted, and nothing proved
    # failed before under a name not read whole; a pass under that same text now, beside another failure
    other = "tests/test_x.py::test_other — AssertionError"
    for unclear_name in (cut, doubt):
        res = _compared(monkeypatch, tmp_path, {"failures": [unclear_name], "unclear_ids": [unclear_name]},
                        {"failures": [other]}, passed_ids=[unclear_name])
        assert res["fixed"] == [] and res["unconfirmed"] == [unclear_name] and res["new_failures"] == [other]
    # names read whole are still called fixed, with or without a dash in their values
    for name in ("tests/test_x.py::test_order[normal]", "tests/test_x.py::test_order[with - dash]"):
        res = _compared(monkeypatch, tmp_path, {"failures": [f"{name} — AssertionError"]}, {"failures": [other]}, passed_ids=[name])
        assert res["fixed"] == [f"{name} — AssertionError"] and "unconfirmed" not in res


OUTPUT = "\n".join([
    f"{A} FAILED                                   [ 50%]",
    f"{B} PASSED                                   [100%]",
    "tests/[v2]/test_x.py::test_x[DEMO_MARKER - old] FAILED",
    "_________________ test_order[DEMO_MARKER - oldA] _________________",
    "    def test_order(value):",
    ">       assert [1] == [2]",
    "E       assert [1] == [2]",
    "=========================== short test summary info ===========================",
    f"FAILED {A} - AssertionError: assert [1] == [2]",
    "FAILED tests/[v2]/test_x.py::test_x[DEMO_MARKER - old] - boom",
    "FAILED tests/test_x.py::test_cut[DEMO_MARKER - ol",
    "========================= 3 failed, 1 passed in 0.1s =========================",
])


def _result(**extra):
    parsed = pt.parse_output("pytest", 1, OUTPUT)
    # as a run leaves it: the verdict read from the output as it came, the excerpt with values already out
    return {"ran": True, "kind": "pytest", "label": "pytest -q", "related_files": ["tests/test_x.py"],
            "output_tail": pt._tail_of(pt._hide_values(OUTPUT)), **parsed, **extra}


@pytest.mark.parametrize("attribution", ["unknown", "compared"])
def test_what_is_shown_and_kept_goes_without_the_values_and_the_result_is_left_as_read(attribution):
    a = f"{A} — AssertionError: assert [1] == [2]"
    nested = {"ran": True, "ok": False, "failures": [f"{B} — AssertionError"], "output_tail": f"FAILED {B} - x"}
    res = _result(attribution=attribution, new_failures=[a], pre_existing=[], unattributed=["tests/test_x.py::test_cut[DEMO_MARKER - ol"],
                  node_tests=dict(nested), baseline=pt.compact(dict(nested)), passed_ids=[B])
    before = copy.deepcopy(res)
    message, kept = pt.failure_message(res), pt.compact(res)
    assert res == before                                                    # nothing of the result itself was changed
    mark_a, mark_b = so.without_parameters(A), so.without_parameters(B)
    assert mark_a != mark_b and "DEMO" not in mark_a + mark_b               # still two cases, told apart by their marks
    for text in (message, json.dumps(kept, ensure_ascii=False)):
        assert "DEMO_MARKER" not in text and "oldA" not in text and "oldB" not in text and "- ol" not in text, text
    assert f"- {mark_a} — AssertionError: assert [1] == [2]" in message      # the list
    assert f"{mark_a} FAILED" in message and f"FAILED {mark_a} - AssertionError: assert [1] == [2]" in message   # the output
    assert "_________________ test_order[#" in message and "E       assert [1] == [2]" in message              # values of the test's own output stay
    assert "tests/[v2]/test_x.py::test_x[#" in message and "tests/test_x.py::test_cut[...]" in message
    assert kept["failures"][0] == f"{mark_a} — AssertionError: assert [1] == [2]" and kept["new_failures"] == [kept["failures"][0]]
    assert kept["unattributed"] == ["tests/test_x.py::test_cut[...]"]
    assert kept["node_tests"]["failures"] == [f"{mark_b} — AssertionError"] and kept["node_tests"]["output_tail"] == f"FAILED {mark_b} - x"
    assert kept["baseline"]["failures"] == [f"{mark_b} — AssertionError"]
    assert "unclear_ids" not in kept and "passed_ids" not in kept            # what is only for comparing is not kept
    assert pt.compact(kept) == kept                                          # hiding twice changes nothing
    assert pt.shown_failure(pt.shown_failure(a)) == pt.shown_failure(a)


def test_the_excerpt_starts_at_a_line_so_no_name_is_cut_at_its_start():
    long_output = ("x" * 80 + "\n") * 50 + OUTPUT
    cut_inside_a_name = len(OUTPUT) - OUTPUT.index("DEMO_MARKER - oldA] FAILED") + 0
    tail = pt._tail_of(long_output, chars=cut_inside_a_name)
    assert not tail.startswith("DEMO_MARKER") and tail.startswith(f"{B} PASSED")      # the cut line is dropped whole
    assert "DEMO_MARKER" not in pt._hide_values(tail)
    assert pt._tail_of("short", chars=100) == "short" and pt._tail_of("", chars=10) == ""
    assert pt._tail_of("one very long line without any break", chars=10) == "any break"  # ordinary text: nothing to start a line at
    # so values go out before the cut, while the name is still whole: one long line with no break
    one_line = "FAILED tests/a.py::test_x[" + "DEMO_MARKER-" * 40 + "end] - AssertionError"
    assert "DEMO_MARKER" not in pt._tail_of(pt._hide_values(one_line), chars=60)
    assert "DEMO_MARKER" in pt._tail_of(one_line, chars=60)                              # which is why the order matters
    # headings of a test's sections, whatever they say before its name
    for heading in ("___ ERROR at setup of test_order[DEMO_MARKER] ___", "_____ ERROR at teardown of test_order[DEMO_MARKER - x] _____",
                    "________ TestC.test_m[DEMO_MARKER] ________", "___ test_order[DEMO_MARKER ___"):
        hidden = pt._hide_values(heading)
        assert "DEMO_MARKER" not in hidden and hidden.startswith("___") and hidden.endswith("___") and "test_" in hidden, hidden
    assert pt._hide_values("_______ summary [1] _______") != "" and pt._hide_values("____ plain heading ____") == "____ plain heading ____"
    assert pt._hide_values(pt._hide_values(OUTPUT)) == pt._hide_values(OUTPUT)
    # a line whose values never close shows nothing from the opening on, wherever it is cut afterwards
    assert pt._hide_values("FAILED tests/a.py::test_x[DEMO_MARKER - ol") == "FAILED tests/a.py::test_x[...]"
    assert pt._hide_values("tests/a.py::t[a] ok tests/b.py::u[b c] ok") == (
        f"{so.without_parameters('tests/a.py::t[a]')} ok {so.without_parameters('tests/b.py::u[b c]')} ok")
    assert pt._hide_values("no names here [1, 2] == [3]") == "no names here [1, 2] == [3]"
