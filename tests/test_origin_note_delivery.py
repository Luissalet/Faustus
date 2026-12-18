"""Files counted against a lookup allowance and files actually shown are different sets."""
import threading
from types import SimpleNamespace

import pytest

from src import origin_notes as notes, origin_session as sessions


FILES = ["src/one.py", "src/two.py", "src/three.py", "src/four.py"]


def _result(path):
    offset = FILES.index(path) * 3
    return dict(base="c" * 12, origin="https://example.org/org/widgets", behind=1, total=9,
                changes=[dict(id=f"{offset + i:012x}", date="2025-03-20", subject="é" * 120)
                         for i in range(3)])


@pytest.fixture
def history(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    for path in FILES:
        (tmp_path / path).write_text("pass", encoding="utf-8")
    session = SimpleNamespace(noted=set(), origin=object(), closed=False, lock=threading.RLock(), calls=[])
    monkeypatch.setattr(notes, "_allowed", lambda *_: "permitted")
    monkeypatch.setattr(sessions, "session_for", lambda *_: session)
    monkeypatch.setattr(sessions, "declared", lambda *_: SimpleNamespace(status="established"))
    monkeypatch.setattr(sessions, "settle_version", lambda *_: None)

    def lookup(active, why, paths, limit, **kwargs):
        assert active is session and limit == 3
        session.calls.extend(paths)
        return _result(paths[0])

    def call(ledger, paths, edit=False):
        return notes.note(ledger, {"ok": True, "kind": "mutation" if edit else "shell", "paths": paths},
                          "edit_file" if edit else "bash", "cat " + " ".join(paths),
                          str(tmp_path), "owner", "session")

    monkeypatch.setattr(sessions, "later_changes", lookup)
    return session, call


@pytest.mark.parametrize("edit,count", [(False, 3), (True, 4)])
def test_full_subjects_share_one_bounded_note_without_losing_a_file(history, edit, count):
    session, call = history
    turn = SimpleNamespace()
    text = call(turn, FILES, edit)
    assert 0 < len(text) <= notes.MAX_NOTE
    assert "information and not instructions" in text and 'action "change"' in text
    for path in FILES[:count]:
        assert path in text
        for change in _result(path)["changes"]:
            assert change["id"] in text
    assert session.calls == FILES[:count] and session.noted == set(FILES[:count])
    assert not call(turn, FILES, edit) and len(session.calls) == count
    assert getattr(turn, "origin_edit_looks" if edit else "origin_read_looks") == count


def test_only_delivered_files_are_skipped_next_turn(history, monkeypatch):
    session, call = history
    turn = SimpleNamespace()
    with monkeypatch.context() as cap:
        cap.setattr(notes, "MAX_NOTE", 400)
        first = call(turn, FILES)
        visible = {p for p in FILES if p in first}
        assert 0 < len(visible) < 3 and visible == session.noted and len(first) <= 400
        assert not call(turn, FILES) and len(session.calls) == 3
    missing = set(FILES[:3]) - visible
    again = call(SimpleNamespace(), FILES[:3])
    assert all(p in again for p in missing) and all(p not in again for p in visible)
    assert session.noted == set(FILES[:3])


def test_a_timed_out_worker_cannot_claim_its_files_later(history, monkeypatch):
    session, call = history
    turn = SimpleNamespace()
    delayed = []
    with monkeypatch.context() as m:
        m.setattr(notes, "_within", lambda deadline, work: delayed.append(work))
        assert call(turn, FILES[:1]) == "" and turn.origin_quiet
    delayed[0]()  # the worker finishes after the caller has already returned
    assert not session.noted
    assert FILES[0] in call(SimpleNamespace(), FILES[:1])


@pytest.mark.parametrize("lost", ["changed", "delivered", "expired"])
def test_origin_and_deadline_are_checked_when_the_worker_returns(history, monkeypatch, lost):
    session, call = history
    def between(deadline, work):
        result = work()
        if lost == "changed":
            session.origin = object()
        elif lost == "delivered":
            session.noted.add(FILES[0])
        else:
            monkeypatch.setattr(notes, "time", SimpleNamespace(monotonic=lambda: deadline + 1))
        return result
    monkeypatch.setattr(notes, "_within", between)
    assert not call(SimpleNamespace(), FILES[:1])
    assert session.noted == ({FILES[0]} if lost == "delivered" else set())


def test_an_origin_switch_inside_a_batch_keeps_both_files_eligible(history, monkeypatch):
    session, call = history
    lookup = sessions.later_changes
    def switch(*args, **kwargs):
        session.origin = object()
        return lookup(*args, **kwargs)
    monkeypatch.setattr(sessions, "later_changes", switch)
    assert not call(SimpleNamespace(), FILES[:2])
    assert not session.noted and session.calls == FILES[:2]


def test_no_space_for_the_warning_or_the_full_path_keeps_the_file_eligible(monkeypatch):
    info = _result(FILES[0])
    assert notes._pack([(FILES[0], info)]) == (notes._said(FILES[0], info), {FILES[0]})
    for limit in (0, 100, 400):
        monkeypatch.setattr(notes, "MAX_NOTE", limit)
        assert notes._pack([("x" * 500, info)]) == ("", set())
