"""The debt journal tells two cases of one test apart by their whole names, and keeps and shows neither's values."""
import importlib
import json
import os
from pathlib import Path

import pytest

PROJECT = "proj-a"
STAR = "tests/test_x.py::test_shape[DEMO_MARKER star]"
MOON = "tests/test_x.py::test_shape[DEMO_MARKER moon]"


@pytest.fixture()
def debt(tmp_path, monkeypatch):
    import src.constants as constants
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    import src.test_debt as module
    importlib.reload(module)
    monkeypatch.setattr(module, "_DEBT_DIR", str(tmp_path / "test_debt"))
    monkeypatch.setattr(module, "_enabled", lambda: True)
    monkeypatch.setattr(module, "_turns_setting", lambda turns: 3 if turns is None else max(1, int(turns)))
    return module


def _result(*names, **more):
    return {"pre_existing": [f"{n} — AssertionError" for n in names], "exempt": [], **more}


def _kept(debt):
    return Path(debt._registry_path(PROJECT)).read_text(encoding="utf-8")


def _earlier_journal(debt, tests):
    os.makedirs(debt._DEBT_DIR, exist_ok=True)
    Path(debt._registry_path(PROJECT)).write_text(json.dumps({"project_id": PROJECT, "tests": tests}), encoding="utf-8")


def _entry(test_id, turns=2, **more):
    return {"test_id": test_id, "first_seen": "2026-01-01T00:00:00+00:00", "last_seen": "2026-01-02T00:00:00+00:00",
            "turns_seen": turns, "last_turn": "t2", "dismissed": False, "dismiss_reason": None, "dismissed_at": None, **more}


def test_two_cases_that_are_shown_alike_are_two_debts(debt):
    # a second case whose value is, letter for letter, the mark the first one is shown with
    twin = debt._shown(STAR)
    assert twin != STAR and "DEMO_MARKER" not in twin
    for turn in (1, 2, 3):
        entries = debt.record(PROJECT, _result(STAR, twin), turn=turn)
    assert len(entries) == 2 and {e["name"] for e in entries} == {twin} and len({e["key"] for e in entries}) == 2
    assert all(e["turns_seen"] == 3 for e in entries)
    one, other = debt.todo_items(PROJECT)
    assert one["id"] != other["id"] and one["content"] != other["content"] and one["test_id"] == other["test_id"] == twin
    assert len(debt.merge_todo_items([{"content": "unrelated", "status": "pending"}], [one, other])) == 3
    # the name fits both, also as the whole name of one of them: nothing is dismissed by it
    assert debt.dismiss(PROJECT, twin, "accepted") is False and len(debt.todo_items(PROJECT)) == 2
    # one is dismissed by what tells it apart, and the other stays owed
    assert debt.dismiss(PROJECT, STAR, "accepted") is True
    left, = debt.todo_items(PROJECT)
    assert left["test_id"] == twin and left["id"] in (one["id"], other["id"])
    assert {e["dismissed"] for e in debt.all_entries(PROJECT)} == {True, False}
    assert debt.dismiss(PROJECT, left["id"], "accepted too") is True and debt.todo_items(PROJECT) == []
    assert "DEMO_MARKER" not in _kept(debt) + json.dumps(debt.all_entries(PROJECT) + [one, other])


def test_values_are_neither_kept_nor_handed_on_and_a_dash_inside_them_cuts_nothing(debt):
    first, second = "tests/test_x.py::test_order[DEMO_MARKER — a]", "tests/test_x.py::test_order[DEMO_MARKER — b]"
    for turn in (1, 2, 3):
        entries = debt.record(PROJECT, _result(STAR, first, second, "tests/test_x.py::test_plain"), turn=turn)
    assert len(entries) == 4 and len({e["name"] for e in entries}) == 4
    items = debt.todo_items(PROJECT)
    assert len(items) == 4 and "tests/test_x.py::test_plain" in {i["test_id"] for i in items}
    assert "DEMO_MARKER" not in _kept(debt) + json.dumps(items + entries)
    # one case by its whole name; a name that fits one case only, by that name
    assert debt.dismiss(PROJECT, first, "known") and debt.dismiss(PROJECT, "tests/test_x.py::test_plain", "known")
    assert len(debt.todo_items(PROJECT)) == 2
    # a name the run could not read whole was matched with nothing: it is nobody's debt
    cut = "tests/test_x.py::test_cut[DEMO_MARKER - ol"
    entries = debt.record(PROJECT, {"pre_existing": [cut, f"{STAR} — AssertionError"], "unclear_ids": [cut]}, turn=4)
    assert [e["name"] for e in entries if not e["dismissed"]] == [debt._shown(STAR)]


def test_the_key_of_a_case_is_the_same_on_every_read(debt, tmp_path):
    first = debt.record(PROJECT, _result(STAR, MOON), turn=1)
    kept = json.loads(_kept(debt))
    assert kept["format"] == 2 and kept["salt"] and set(kept["tests"]) == {e["key"] for e in first}
    importlib.reload(debt)                                    # another run of the program
    debt._DEBT_DIR = str(tmp_path / "test_debt")
    again = debt.record(PROJECT, _result(STAR, MOON), turn=2)
    assert {e["key"]: e["turns_seen"] for e in again} == {e["key"]: 2 for e in first}
    assert json.loads(_kept(debt))["salt"] == kept["salt"]
    # another project gives the same case another key
    other = debt.record("proj-b", _result(STAR), turn=1)
    assert other[0]["key"] not in {e["key"] for e in first} and other[0]["name"] == debt._shown(STAR)


def test_an_earlier_journal_is_read_without_losing_turns_or_dismissals(debt):
    seen_as = debt._shown(MOON)                  # an entry kept when names were already shown without values
    _earlier_journal(debt, {
        STAR: _entry(STAR),
        "tests/test_x.py::test_plain": _entry("tests/test_x.py::test_plain", dismissed=True, dismiss_reason="accepted",
                                              dismissed_at="2026-01-02T00:00:00+00:00"),
        seen_as: _entry(seen_as),
        "tests/test_x.py::test_order[DEMO_MARKER": _entry("tests/test_x.py::test_order[DEMO_MARKER"),
    })
    read = debt.all_entries(PROJECT)
    assert "DEMO_MARKER" not in json.dumps(read) + _kept(debt) and json.loads(_kept(debt))["format"] == 2
    assert {e["key"] for e in debt.all_entries(PROJECT)} == {e["key"] for e in read}          # written at once: same keys
    assert sorted(e["turns_seen"] for e in read) == [2, 2, 2, 2]
    now = debt.record(PROJECT, _result(STAR, "tests/test_x.py::test_plain", MOON,
                                       "tests/test_x.py::test_order[DEMO_MARKER — a]"), turn="t3")
    by_name = {e["name"]: e for e in now}
    assert len(now) == 4 and all(not e["key"].startswith("old:") for e in now)
    assert by_name[debt._shown(STAR)]["turns_seen"] == 3 and by_name[debt._shown(STAR)]["first_seen"].startswith("2026-01-01")
    assert by_name["tests/test_x.py::test_plain"]["dismissed"] and by_name["tests/test_x.py::test_plain"]["dismiss_reason"] == "accepted"
    assert by_name[seen_as]["turns_seen"] == 3                     # the one case that could be it goes on with its count
    assert by_name[debt._shown("tests/test_x.py::test_order[DEMO_MARKER — a]")]["turns_seen"] == 3
    assert len(debt.overdue(PROJECT)) == 3 and "DEMO_MARKER" not in _kept(debt)


def test_a_dismissal_is_not_passed_on_to_a_case_that_only_reads_the_same(debt):
    seen_as = debt._shown(MOON)
    _earlier_journal(debt, {seen_as: _entry(seen_as, turns=5, dismissed=True, dismiss_reason="accepted",
                                             dismissed_at="2026-01-02T00:00:00+00:00")})
    now = debt.record(PROJECT, _result(MOON), turn="t6")
    fresh = [e for e in now if not e["dismissed"]]
    assert len(now) == 2 and len(fresh) == 1 and fresh[0]["turns_seen"] == 1 and fresh[0]["name"] == seen_as
    kept = [e for e in now if e["dismissed"]]
    assert kept[0]["dismiss_reason"] == "accepted" and kept[0]["turns_seen"] == 5 and kept[0]["key"].startswith("old:")
    for turn in ("t7", "t8"):
        debt.record(PROJECT, _result(MOON), turn=turn)
    assert [e["key"] for e in debt.overdue(PROJECT)] == [fresh[0]["key"]]          # owed, and said so
    assert len(debt.all_entries(PROJECT)) == 2                                     # the record of the dismissal is still there


def test_a_count_nobody_can_be_given_is_given_to_nobody(debt):
    seen_as = debt._shown(MOON)
    _earlier_journal(debt, {seen_as: _entry(seen_as, turns=7)})
    now = debt.record(PROJECT, _result(MOON, seen_as), turn="t8")          # two cases of this run read like it
    assert len(now) == 2 and all(e["turns_seen"] == 1 and not e["key"].startswith("old:") for e in now)


def test_what_an_earlier_entry_passes_on_does_not_depend_on_the_order_they_are_listed_in(debt):
    case = "tests/t.py::test_x[DEMO_MARKER — A]"
    cut, seen_as = "tests/t.py::test_x[DEMO_MARKER", debt._shown(case)
    for order in ((cut, seen_as), (seen_as, cut)):
        # two earlier entries could be this one case: the one cut at the dash and the one already shown
        _earlier_journal(debt, {text: _entry(text, turns=6 if text == cut else 3) for text in order})
        now = debt.record(PROJECT, _result(case), turn="t9")
        assert [(e["turns_seen"], e["key"].startswith("old:")) for e in now] == [(1, False)]
    # a case tracked already keeps its own count, and the other one that reads like it is given nothing
    twin, salt = debt._shown(STAR), "s" * 32
    tracked, earlier = debt._key(salt, STAR), "old:" + debt._key(salt, twin)
    for order in ((tracked, earlier), (earlier, tracked)):
        entries = {tracked: {**_entry(twin, turns=3), "key": tracked, "name": twin},
                   earlier: {**_entry(twin, turns=7), "key": earlier, "name": twin}}
        os.makedirs(debt._DEBT_DIR, exist_ok=True)
        Path(debt._registry_path(PROJECT)).write_text(json.dumps(
            {"project_id": PROJECT, "format": 2, "salt": salt, "tests": {k: entries[k] for k in order}}), encoding="utf-8")
        now = {e["key"]: e["turns_seen"] for e in debt.record(PROJECT, _result(STAR, twin), turn="t3")}
        assert now == {tracked: 4, debt._key(salt, twin): 1}


def test_turned_off_it_reads_an_earlier_journal_and_writes_nothing(debt, monkeypatch):
    _earlier_journal(debt, {STAR: _entry(STAR), "tests/test_x.py::test_order[DEMO_MARKER": _entry("x")})
    before = _kept(debt)
    written = []
    monkeypatch.setattr(debt, "_enabled", lambda: False)
    monkeypatch.setattr(debt, "_save", lambda *a, **k: written.append(a))
    entries = debt.record(PROJECT, _result(STAR, MOON), turn="t3")
    assert written == [] and _kept(debt) == before
    assert len(entries) == 2 and "DEMO_MARKER" not in json.dumps(entries)
    assert sorted(e["turns_seen"] for e in entries) == [2, 2]


def test_two_items_with_ids_of_their_own_are_both_listed_and_an_item_without_one_stands_for_one(debt):
    a = {"id": "test_debt:aaaa", "content": "Test debt: x has been exempt for 3 turns", "status": "pending"}
    b = {"id": "test_debt:bbbb", "content": "Test debt: x has been exempt for 3 turns", "status": "pending"}
    assert debt.merge_todo_items([a], [b]) == [a, b]
    assert debt.merge_todo_items([a, b], [a, b]) == [a, b]
    written_by_hand = {"content": a["content"], "status": "pending"}
    merged = debt.merge_todo_items([written_by_hand], [a, b])
    assert merged == [written_by_hand, b] and debt.merge_todo_items(merged, [a, b]) == merged
    assert debt.merge_todo_items([written_by_hand, dict(written_by_hand)], [a, b]) == [written_by_hand, written_by_hand]


def test_the_journal_is_given_the_result_as_the_run_gave_it():
    source = (Path(__file__).resolve().parents[1] / "src" / "agent_loop.py").read_text(encoding="utf-8")
    assert "_tdebt.record(_pid_for_debt, _tres if _ledger.tests is not None else None," in source
    assert "_tdebt.record(_pid_for_debt, _ledger.tests" not in source
