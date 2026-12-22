"""Chats a machine opens are born marked, stay out of the person's list and do not pile up when they find nothing."""
import sqlite3
import uuid
from types import SimpleNamespace

import pytest

from src import session_origin as so
from src.stalled_requests import Caller


@pytest.fixture
def chats():
    from core.database import Session, get_db_session, init_db
    from core.session_manager import SessionManager
    init_db()
    manager, made = SessionManager(), []

    def new(name="chat", origin=None):
        sid = str(uuid.uuid4())
        manager.create_session(sid, name, "http://x/v1", "m", owner="origin-test")
        so.mark(sid, origin)
        made.append(sid)
        return sid
    yield SimpleNamespace(new=new, manager=manager)
    with get_db_session() as db:
        db.query(Session).filter(Session.id.in_(made)).delete(synchronize_session=False)


def test_what_machines_open_never_pushes_the_persons_chats_out_of_the_list(chats, monkeypatch):
    from core import session_manager as sm
    from core.models import ChatMessage
    monkeypatch.setattr(sm, "MACHINE_CHATS_LISTED", 3)
    mine = [chats.new(f"mine {i}") for i in range(4)]                        # the oldest ones
    theirs = [chats.new(f"look {i}", origin=Caller("app", "hermes", f"list:{i}")) for i in range(6)]
    for sid in mine + theirs:
        chats.manager.add_message(sid, ChatMessage("user", "hello"))
    empty = chats.new("never used")
    again = sm.SessionManager()                                              # what a restart loads
    assert set(mine) <= set(again.sessions) and empty not in again.sessions
    assert len(set(theirs) & set(again.sessions)) <= 3
    assert all(again.sessions[sid].message_count == 1 for sid in mine)


def request(agent="python-httpx/0.27"):
    return SimpleNamespace(headers={"user-agent": agent})


def test_what_callers_can_say():
    assert so.parse("person") == so.PERSON and so.parse("") is None and so.parse("{bad") is None
    assert so.parse("app:hermes") == Caller("app", "hermes")
    assert so.parse('{"app": "hermes", "key": "list:1", "label": "Look"}') == Caller("app", "hermes", "list:1", "Look")
    assert so.parse({"kind": "alien", "name": "x"}) is None


def test_who_sends_a_turn(chats, monkeypatch):
    mine, theirs = chats.new(), chats.new(origin=Caller("app", "hermes", "list:1"))
    assert so.turn_caller(request(), mine) is None
    assert so.turn_caller(request(), theirs) == Caller("app", "hermes", "list:1")
    assert so.turn_caller(request("Mozilla/5.0"), theirs) is None, "the person in Studio"
    assert so.turn_caller(request(), theirs, panel=True) is None, "the person in an app's panel"
    assert so.turn_caller(request(), mine, unattended=True).kind == "job"
    assert so.turn_caller(request("Mozilla/5.0"), mine, origin="app:kafka") == Caller("app", "kafka")
    assert so.turn_caller(request(), theirs, origin="person") is None


def test_an_app_that_does_not_say_it_is_only_a_guess(chats, monkeypatch):
    from services import hoard_copilot
    monkeypatch.setattr(hoard_copilot, "get_store", lambda: SimpleNamespace(app_of=lambda sid: "baird"))
    sid = chats.new("Recording")
    caller = so.turn_caller(request(), sid)
    assert caller.name == "baird" and not caller.sure
    so.mark(sid, caller)
    assert not so.is_machine(sid), "a button in the app's page may be behind it"


def test_a_chat_the_person_writes_in_becomes_theirs_for_good(chats):
    sid = chats.new(origin=Caller("app", "hermes"))
    assert so.is_machine(sid)
    so.person_wrote(sid)
    assert not so.is_machine(sid)
    so.mark(sid, Caller("app", "hermes"))
    assert not so.is_machine(sid) and so.turn_caller(request(), sid) is None
    used = chats.new()
    from core.models import ChatMessage
    chats.manager.add_message(used, ChatMessage("user", "hola"))
    so.mark(used, Caller("app", "hermes"))
    assert not so.is_machine(used), "a chat with words in it is not taken from the person"


def test_marking_does_not_move_a_chat_in_the_list(chats):
    from core.database import Session, get_db_session
    sid = chats.new()
    with get_db_session() as db:
        before = db.query(Session.updated_at).filter(Session.id == sid).scalar()
    so.mark(sid, Caller("app", "hermes"))
    so.note_turn(sid, True)
    with get_db_session() as db:
        assert db.query(Session.updated_at).filter(Session.id == sid).scalar() == before


def test_a_chat_that_found_nothing_is_used_again_and_one_that_did_is_kept(chats):
    from core.models import ChatMessage
    caller = Caller("app", "origin-test-app", "list:" + uuid.uuid4().hex, "Look at a list")
    first = chats.new("look 1", caller)
    chats.manager.add_message(first, ChatMessage("user", "look"))
    so.note_turn(first, False)
    again = so.reuse(chats.manager, caller, "origin-test", "look 2")
    assert again.id == first and again.name == "look 2" and again.history == []
    so.note_turn(first, True)
    assert so.reuse(chats.manager, caller, "origin-test", "look 3") is None
    assert so.reuse(chats.manager, Caller("app", "origin-test-app", "other"), "origin-test") is None
    assert so.reuse(chats.manager, None, "origin-test") is None


def test_the_two_lists_and_the_count_per_app():
    rows = [{"id": "1", "origin": None, "last_message_at": "2026-12-01"},
            *({"id": f"h{n}", "origin": {"kind": "app", "name": "hermes", "label": ""}, "last_message_at": f"2026-12-0{n}"}
              for n in range(1, 4)),
            {"id": "t1", "origin": {"kind": "schedule", "name": "Digest", "label": ""}, "last_message_at": None},
            {"id": "t2", "origin": {"kind": "schedule", "name": "Radar", "label": ""}, "last_message_at": "2026-12-02"}]
    assert [r["id"] for r in so.keep(rows, "mine")] == ["1"]
    assert len(so.keep(rows, "apps")) == 5 and len(so.keep(rows)) == 6
    assert [r["id"] for r in so.keep(rows, app="hermes")] == ["h1", "h2", "h3"]
    assert so.count(rows) == {"mine": 1, "apps": 5, "by_app": [
        {"kind": "app", "name": "hermes", "count": 3, "last_message_at": "2026-12-03"},
        {"kind": "schedule", "name": "", "count": 2, "last_message_at": "2026-12-02"}]}


def test_older_chats_are_marked_once(tmp_path):
    from sqlalchemy import create_engine, text
    copilot = tmp_path / "hoard_copilot.db"
    with sqlite3.connect(copilot) as db:
        db.execute("CREATE TABLE conversations (session_id TEXT, owner TEXT, origin TEXT)")
        db.executemany("INSERT INTO conversations VALUES (?, '', ?)", [
            ("look", '{"app_id": "hermes", "data_space_id": "p", "surface": "open-window-watch"}'),
            ("panel", '{"app_id": "writer", "data_space_id": "p", "surface": "editor"}')])
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE sessions (id TEXT, name TEXT, folder TEXT, origin_kind TEXT, origin_name TEXT, origin_label TEXT)"))
        for sid, name, folder in (("look", "Hermes · Cartas", None), ("panel", "Novel", None), ("task", "[Task] Digest", "Tasks"),
                                  ("worker", "agent", "Agents"), ("mine", "Ideas", None)):
            conn.execute(text("INSERT INTO sessions (id, name, folder) VALUES (:i, :n, :f)"), {"i": sid, "n": name, "f": folder})
        assert so.backfill(conn, str(copilot)) == 3
        found = dict(conn.execute(text("SELECT id, COALESCE(origin_kind || ':' || origin_name, '') FROM sessions")).fetchall())
    assert found == {"look": "app:hermes", "panel": "", "task": "schedule:Digest", "worker": "job:workers", "mine": ""}
