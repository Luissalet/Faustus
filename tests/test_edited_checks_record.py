"""What a request's own runs said of the case an edited check is in: said only when its record can order it."""
import pytest

from src import case_verdicts as cv
from src import edited_checks as ec
from src.agent_harness import TurnLedger
from test_edited_checks import OWN, _code_moved, _edit, _git, repo  # noqa: F401 - fixture and helpers

FILE = "tests/test_reader.py"
RUN = "python -m pytest tests/test_reader.py -v"
CASE = "tests/test_reader.py::test_load_reads_a_saved_file"


def _ran(book, verdict, round_num, epoch, case=CASE, command=RUN, root="", cwd=""):
    out = f"collected 1 item\n\n{case} {verdict}\n"
    return cv.observe(book, command, {"output": out, "exit_code": 0 if verdict == "PASSED" else 1}, round_num, epoch,
                      cwd=cwd, root=root)


def _events(*edits):
    return [{"ok": True, "kind": "mutation", "paths": list(paths), "epoch": number}
            for number, paths in enumerate(edits, 1)]


def _shown(repo):
    """The code moved and the condition of the existing check edited: the places, pairs and blocks of it."""
    _code_moved(repo)
    _edit(repo, FILE, "doc.pages == 3,", "doc.sheets == 3,")
    pairs, blocks = [], {}
    places = ec.edited_checks(str(repo), OWN, 10.0, pairs, blocks)
    assert places == [(FILE, 6, "condition")] and pairs and pairs[0][:3] == (FILE, 6, "condition")
    return places, pairs, blocks


def _story(root, *, between=(), first="FAILED", second="PASSED", after=()):
    """Code edited (1), the case read, the check edited (2), the case read again."""
    book = {}
    _ran(book, first, 3, 1, root=root)
    for verdict, round_num, epoch in between:
        _ran(book, verdict, round_num, epoch, root=root)
    _ran(book, second, 5, 2, root=root)
    for verdict, round_num, epoch in after:
        _ran(book, verdict, round_num, epoch, root=root)
    return book


def test_the_function_an_edited_check_is_in_is_named_only_when_both_versions_agree_on_it(repo):
    _, pairs, blocks = _shown(repo)
    assert blocks == {(FILE, 6): ((), "test_load_reads_a_saved_file")}
    source = "class A:\n    class B:\n        def test_x(self):\n            assert 1\n\ndef test_x():\n    assert 2\n"
    assert ec._block(source, 4) == (("A", "B"), "test_x") and ec._block(source, 7) == ((), "test_x")
    assert ec._block(source, 5) is None                                        # in no function
    assert ec._block("def test_x():\n    assert 1\n\ndef test_x():\n    assert 2\n", 2) is None    # named twice
    assert ec._block("def outer():\n    def test_x():\n        assert 1\n", 3) == ((), "outer")    # the one a runner names
    assert ec._block("def broken(:\n", 1) is None


def test_a_check_moved_to_another_function_is_tied_to_none(repo):
    _code_moved(repo)
    text = (repo / FILE).read_text(encoding="utf-8")
    (repo / FILE).write_text(text.replace("def test_load_reads_a_saved_file():", "def test_load_reads_another_file():")
                             .replace("doc.pages == 3,", "doc.sheets == 3,"), encoding="utf-8")
    pairs, blocks = [], {}
    ec.edited_checks(str(repo), OWN, 10.0, pairs, blocks)
    assert blocks == {}


def test_failed_before_the_check_was_edited_and_passed_after_is_said_with_its_rounds(repo):
    places, pairs, blocks = _shown(repo)
    book = _story(str(repo))
    said = ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book)
    assert said == {(FILE, 6): "on record from this task's own runs: the case this line is in was reported as failed "
                               "in round 3, before the check was edited, and as passed in round 5, after it, with "
                               "the same runner and working directory; no edits to other files were recorded "
                               "between those runs"}
    text = ec.audit_addendum(places, pairs, said)
    assert "became `assert doc.sheets == 3, …` (on record from this task's own runs: the case this line is in" in text \
        or "(on record from this task's own runs: the case this line is in was reported as failed in round 3" in text
    assert "sample" not in text and ec.audit_addendum(places, pairs) == ec.audit_addendum(places, pairs, {})
    assert "on record from" not in ec.audit_addendum(places, pairs)


@pytest.mark.parametrize("why,kwargs", [
    ("a failure after the edit, on the files the pass was read on", {"between": [("FAILED", 4, 2)]}),
    ("no failure before", {"first": "PASSED"}),
    ("not a pass after", {"second": "FAILED"}),
    ("an error, not a failure", {"first": "ERROR"}),
    ("failed again afterwards", {"after": [("FAILED", 6, 2)]}),
    ("in error afterwards", {"after": [("ERROR", 6, 2)]}),
])
def test_what_the_two_readings_do_not_show_exactly_is_not_said(repo, why, kwargs):
    _, pairs, blocks = _shown(repo)
    book = _story(str(repo), **kwargs)
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book) == {}, why


def test_the_reading_just_before_the_edit_and_the_next_one_are_the_two_taken(repo):
    _, pairs, blocks = _shown(repo)
    # failed twice before the check was edited: the one just before the edit is the one named
    book = _story(str(repo), between=[("FAILED", 4, 1)])
    said = ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book)
    assert "failed in round 4" in said[(FILE, 6)] and "passed in round 5" in said[(FILE, 6)]
    # the check edited twice with a reading between the two edits: the readings on either side of the
    # edits are not one after the other, and the one between was of a check that is no longer there
    book = {}
    _ran(book, "FAILED", 3, 1, root=str(repo))
    _ran(book, "PASSED", 4, 2, root=str(repo))
    _ran(book, "PASSED", 5, 3, root=str(repo))
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE], [FILE]), 3, book) == {}
    # a pass before the edit, then the failure, then the pass: only the last two are taken
    book = {}
    _ran(book, "PASSED", 2, 0, root=str(repo))
    _ran(book, "FAILED", 3, 1, root=str(repo))
    _ran(book, "PASSED", 5, 2, root=str(repo))
    assert "failed in round 3" in ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book)[(FILE, 6)]


def test_a_case_read_both_ways_on_one_state_of_the_files_is_said_nothing_about(repo):
    _, pairs, blocks = _shown(repo)
    book = {}
    _ran(book, "PASSED", 2, 1, root=str(repo))
    _ran(book, "FAILED", 3, 1, root=str(repo))              # same files, other verdict
    _ran(book, "PASSED", 5, 2, root=str(repo))
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book) == {}


def test_later_passes_do_not_unsay_it_and_the_pass_must_be_of_the_check_as_it_is(repo):
    _, pairs, blocks = _shown(repo)
    book = _story(str(repo), after=[("PASSED", 6, 2), ("PASSED", 7, 2)])
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book)
    # the check edited again after the pass on record: that pass is not of the check as it is
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE], [FILE]), 3, book) == {}
    # the failure read after the check was first edited: not of the check as it stood
    late = {}
    _ran(late, "FAILED", 3, 2, root=str(repo))
    _ran(late, "PASSED", 5, 2, root=str(repo))
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, late) == {}


@pytest.mark.parametrize("why,events,edits_now", [
    ("another file edited between the two readings", [["app/reader.py"], [FILE, "app/reader.py"]], 2),
    ("another file edited between, in a call of its own", [["app/reader.py"], ["app/other.py"], [FILE]], 3),
    ("an edit that is not on record", [["app/reader.py"], [FILE]], 3),
    ("the check's file never recorded as edited", [["app/reader.py"], ["app/other.py"]], 2),
])
def test_edits_the_record_cannot_order_keep_it_unsaid(repo, why, events, edits_now):
    _, pairs, blocks = _shown(repo)
    book = {}
    _ran(book, "FAILED", 3, 1, root=str(repo))
    _ran(book, "PASSED", 5, edits_now, root=str(repo))
    assert ec.on_record(pairs, blocks, _events(*events), edits_now, book) == {}, why


def test_an_edit_found_by_its_effect_or_with_no_file_named_keeps_it_unsaid(repo):
    _, pairs, blocks = _shown(repo)
    book = _story(str(repo))
    good = _events(["app/reader.py"], [FILE])
    assert ec.on_record(pairs, blocks, good, 2, book)
    for spoil in ({"unrecorded": True}, {"paths": []}, {"kind": "effect"}, {"epoch": None}):
        events = [dict(good[0]), dict(good[1], **spoil)]
        assert ec.on_record(pairs, blocks, events, 2, book) == {}, spoil
    assert ec.on_record(pairs, blocks, good, 2, None) == {} and ec.on_record(pairs, {}, good, 2, book) == {}
    assert ec.on_record([], blocks, good, 2, book) == {}


def test_a_case_with_parameters_is_one_of_several_and_another_of_them_not_passing_keeps_it_unsaid(repo):
    _, pairs, blocks = _shown(repo)
    book = {}
    for variant in ("[a]", "[b]"):
        _ran(book, "FAILED", 3, 1, case=CASE + variant, root=str(repo))
    for variant in ("[a]", "[b]"):
        _ran(book, "PASSED", 5, 2, case=CASE + variant, root=str(repo))
    said = ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book)
    assert "a case in this function was reported as failed in round 3" in said[(FILE, 6)]
    assert "[a]" not in said[(FILE, 6)] and "the case this line is in" not in said[(FILE, 6)]
    _ran(book, "FAILED", 6, 2, case=CASE + "[c]", root=str(repo))
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book) == {}


def test_a_case_is_tied_to_a_file_only_through_the_folder_its_run_was_started_from(tmp_path):
    root = str(tmp_path).replace("\\", "/")
    here = cv.place_of("tests/test_reader.py", (), "test_load")
    assert cv._place("tests/test_reader.py::test_load", "", root) == here
    assert cv._place("tests/test_reader.py::test_load[a-1]", "", root) == here                 # parameters are no part
    assert cv._place("test_reader.py::test_load", "tests", root) == here
    assert cv._place("test_reader.py::test_load", root + "/tests", root) == here
    assert cv._place("tests/test_reader.py::test_load", root, root) == here
    assert cv._place("tests/test_reader.py::Suite::test_load", "", root) == cv.place_of("tests/test_reader.py", ("Suite",), "test_load")
    assert cv._place("tests/test_reader.py::Suite::test_load", "", root) != here               # another class, another place
    assert cv._place("test_reader.py::test_load", "", root) != here                             # another file
    for case, cd in (("test_load (pkg.Suite)", ""), ("tests/test_reader.py::test_load", "/somewhere/else"),
                     ("tests/test_reader.py::test_load", "$HOME/x"), ("tests/test_reader.py::test_load", "~/x"),
                     ("../test_reader.py::test_load", ""), ("/abs/test_reader.py::test_load", ""),
                     ("test_reader.py::test_load", "../outside")):
        assert cv._place(case, cd, root) == "", (case, cd)
    assert cv._place("test_reader.py::test_load", root + "/tests", "") == ""                   # no workspace to put it under


def test_a_run_started_from_another_folder_names_another_file(repo):
    _, pairs, blocks = _shown(repo)
    book = {}
    elsewhere = "cd app && python -m pytest tests/test_reader.py -v"
    _ran(book, "FAILED", 3, 1, command=elsewhere, root=str(repo))
    _ran(book, "PASSED", 5, 2, command=elsewhere, root=str(repo))
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book) == {}
    inside = "cd tests && python -m pytest test_reader.py -v"
    short = "test_reader.py::test_load_reads_a_saved_file"
    _ran(book, "FAILED", 3, 1, case=short, command=inside, root=str(repo))
    _ran(book, "PASSED", 5, 2, case=short, command=inside, root=str(repo))
    assert ec.on_record(pairs, blocks, _events(["app/reader.py"], [FILE]), 2, book)


def test_readings_are_numbered_and_what_is_kept_of_a_case_goes_with_it():
    book = {}
    for round_num, verdict in enumerate(("PASSED", "FAILED", "ERROR", "PASSED", "PASSED", "PASSED"), 1):
        _ran(book, verdict, round_num, round_num)
    (key, readings), = book["history"].items()
    assert [r["seq"] for r in readings] == [3, 4, 5, 6] and readings[0].get("error") is True
    assert book["marks"][key]["seq"] == 6 and book["marks"][key]["bad"] == 3 and book["torn"] == {}
    assert book["marks"][key]["place"] == cv.place_of(FILE, (), "test_load_reads_a_saved_file")
    book["history"].clear()
    _ran(book, "PASSED", 9, 9, case="tests/test_other.py::test_b")
    assert list(book["marks"]) == list(book["history"])                         # no mark left of a case no longer kept
    assert set(book["latest"]) == {mark["which"] for mark in book["marks"].values()}


def test_each_change_of_the_files_is_numbered_on_the_event_that_made_it(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    ledger = TurnLedger(str(tmp_path), "Change a.py and b.py")
    ledger.record("read_file", '{"path": "a.py"}', {"output": "x = 1", "exit_code": 0}, 1)
    ledger.record("edit_file", '{"path": "a.py", "old_string": "1", "new_string": "2"}', {"output": "ok", "exit_code": 0}, 2)
    ledger.record("write_file", '{"path": "b.py", "content": "y = 1"}', {"output": "ok", "exit_code": 0}, 3)
    ledger.record("edit_file", '{"path": "a.py", "old_string": "9", "new_string": "2"}', {"error": "no match", "exit_code": 1}, 4)
    made = [(e.get("epoch"), e["paths"]) for e in ledger.events if e.get("kind") == "mutation" and e.get("ok")]
    assert [n for n, _ in made] == [1, 2] == list(range(1, ledger.mutation_epoch + 1))
    assert all("epoch" not in e for e in ledger.events if e.get("kind") == "read" or not e.get("ok"))


def test_a_case_read_both_ways_on_one_state_is_said_nothing_about_however_it_was_started(repo):
    _, pairs, blocks = _shown(repo)
    events = _events(["app/reader.py"], [FILE])
    # failed when started one way, passed when started another, on the same files: not a failure to build on
    book = {}
    _ran(book, "FAILED", 1, 1, command="pytest tests/test_reader.py -v", root=str(repo))
    _ran(book, "PASSED", 2, 1, command=RUN, root=str(repo))
    _ran(book, "PASSED", 3, 2, command="pytest tests/test_reader.py -v", root=str(repo))
    assert ec.on_record(pairs, blocks, events, 2, book) == {}
    # one output that names the case both as failed and as passed, in either order
    for first, second in (("FAILED", "PASSED"), ("PASSED", "FAILED")):
        book = {}
        cv.observe(book, RUN, {"output": f"{CASE} {first}\n{CASE} {second}\n", "exit_code": 1}, 3, 1, root=str(repo))
        _ran(book, "PASSED", 5, 2, root=str(repo))
        assert ec.on_record(pairs, blocks, events, 2, book) == {}, (first, second)
    # named as failed twice by one output is one failure, not a disagreement
    book = {}
    cv.observe(book, RUN, {"output": f"{CASE} FAILED\nFAILED {CASE} - assert 1 == 2\n", "exit_code": 1}, 3, 1, root=str(repo))
    _ran(book, "PASSED", 5, 2, root=str(repo))
    assert ec.on_record(pairs, blocks, events, 2, book)
    # two cases of one function are two cases: one failing and one passing on the same files is no disagreement
    book = {}
    _ran(book, "FAILED", 3, 1, case=CASE + "[a]", root=str(repo))
    _ran(book, "PASSED", 3, 1, case=CASE + "[b]", root=str(repo))
    _ran(book, "PASSED", 5, 2, case=CASE + "[a]", root=str(repo))
    _ran(book, "PASSED", 5, 2, case=CASE + "[b]", root=str(repo))
    assert "a case in this function" in ec.on_record(pairs, blocks, events, 2, book)[(FILE, 6)]


def test_a_record_that_let_go_of_a_case_says_nothing(repo, monkeypatch):
    """Letting go of what no longer fits must not make room for a statement the lost reading forbade."""
    _, pairs, blocks = _shown(repo)
    events = _events(["app/reader.py"], [FILE])
    monkeypatch.setattr(cv, "MAX_CASES", 4)
    book = {}
    _ran(book, "FAILED", 1, 1, case=CASE + "[a]", root=str(repo))
    _ran(book, "ERROR", 2, 2, case=CASE + "[b]", root=str(repo))         # another case of the function, not passing
    _ran(book, "PASSED", 3, 2, case=CASE + "[a]", root=str(repo))
    assert ec.on_record(pairs, blocks, events, 2, book) == {}
    many = "".join(f"tests/test_other.py::test_{n} PASSED\n" for n in range(8))
    cv.observe(book, "python -m pytest tests/test_other.py -v", {"output": many, "exit_code": 0}, 4, 2, root=str(repo))
    assert book.get("let_go") is True and len(book["history"]) <= 4
    assert ec.on_record(pairs, blocks, events, 2, book) == {}
    # and a record that never had to let go still speaks
    whole = _story(str(repo))
    cv.observe(whole, "python -m pytest tests/test_other.py -v",
               {"output": "tests/test_other.py::test_0 PASSED\n", "exit_code": 0}, 6, 2, root=str(repo))
    assert not whole.get("let_go") and ec.on_record(pairs, blocks, events, 2, whole)


def test_one_file_named_from_two_folders_is_one_case_and_two_files_named_alike_are_two(repo):
    _, pairs, blocks = _shown(repo)
    events = _events(["app/reader.py"], [FILE])
    root = str(repo)
    inside = "cd tests && python -m pytest test_reader.py -v"
    short = "test_reader.py::test_load_reads_a_saved_file"
    # the same case failed from the root and passed from its own folder, on the same files: read both ways
    for named, command in ((short + "[a]", inside), ("./" + CASE + "[a]", RUN)):
        book = {}
        _ran(book, "FAILED", 1, 1, case=CASE + "[a]", root=root)
        _ran(book, "PASSED", 2, 1, case=named, command=command, root=root)
        _ran(book, "PASSED", 3, 2, case=CASE + "[a]", root=root)
        assert ec.on_record(pairs, blocks, events, 2, book) == {}, named
    # a file of the same name under another folder is another file: its pass forbids nothing here
    book = {}
    _ran(book, "FAILED", 1, 1, case=CASE + "[a]", root=root)
    _ran(book, "PASSED", 2, 1, case=CASE + "[a]", command="cd other && python -m pytest tests/test_reader.py -v", root=root)
    _ran(book, "PASSED", 3, 2, case=CASE + "[a]", root=root)
    assert "failed in round 1" in ec.on_record(pairs, blocks, events, 2, book)[(FILE, 6)]
    # and another case of the same function read otherwise on the same files does not make this one torn
    book = {}
    _ran(book, "FAILED", 1, 1, case=CASE + "[a]", root=root)
    _ran(book, "PASSED", 2, 1, case=short + "[b]", command=inside, root=root)
    _ran(book, "PASSED", 3, 2, case=CASE + "[a]", root=root)
    assert "a case in this function" in ec.on_record(pairs, blocks, events, 2, book)[(FILE, 6)]
