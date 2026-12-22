"""Compacting changes what the model reads, never what the chat holds."""
import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from core import database, session_manager
from core.message_folds import FOLD_ID, FOLDED_INTO, copied_metadata, folded_rows, unsent_rows
from core.models import ChatMessage
from src import context_compactor as cc

SID = "long-chat"


@pytest.fixture
def factory(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + (tmp_path / "chat.db").as_posix())
    made = sessionmaker(bind=engine)
    database.Base.metadata.create_all(engine)
    for module in (database, session_manager):
        monkeypatch.setattr(module, "SessionLocal", made)
    monkeypatch.setattr(cc, "post_compact_reminder", lambda *a: None)
    from src import chat_versions
    monkeypatch.setattr(chat_versions, "_dir", lambda: str(tmp_path / "versions"))
    yield made
    engine.dispose()


@pytest.fixture
def manager(factory, monkeypatch):
    import core.models
    made = session_manager.SessionManager()
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: made)
    monkeypatch.setattr(core.models, "_SESSION_MANAGER_INSTANCE", made)
    return made


def seed(manager, n=12, sid=SID, **kw):
    manager.create_session(session_id=sid, name="Long chat", endpoint_url="http://local", model="test", owner=None, **kw)
    for i in range(n):
        manager.add_message(sid, ChatMessage("user" if i % 2 == 0 else "assistant", f"message {i} about topic-{i}"))
    return manager.get_session(sid)


def reopen(sid=SID):
    return session_manager.SessionManager().get_session(sid)


def compact(monkeypatch, session, summary="What was said so far.", **kw):
    async def fake(*a, **k):
        return summary
    monkeypatch.setattr(cc, "get_context_length", lambda *a: 1000)
    monkeypatch.setattr(cc, "estimate_tokens_for", lambda *a: 2000)
    monkeypatch.setattr(cc, "compaction_summary_mode", lambda: "model")
    monkeypatch.setattr(cc, "summarize_rows", fake)
    rows = session.get_context_messages()
    cc.annotate_history_positions(session, rows)
    prompt, _, done = asyncio.run(cc.maybe_compact(session, "http://local", "test", rows, **kw))
    assert done
    return prompt


def said(rows):
    return [m.content for m in rows if m.role != "system"]


def context(session):
    return [m["content"] for m in session.get_context_messages()]


def stored(factory, sid=SID):
    with factory() as db:
        return db.execute(text("SELECT id, content, timestamp FROM chat_messages WHERE session_id=:s ORDER BY timestamp"),
                          {"s": sid}).fetchall()


EVERYTHING = [f"message {i} about topic-{i}" for i in range(12)]


def test_automatic_compaction_keeps_every_row_and_its_id(manager, factory, monkeypatch):
    session = seed(manager)
    before = {row.id: row.content for row in stored(factory)}
    prompt = compact(monkeypatch, session)

    after = {row.id: row.content for row in stored(factory)}
    assert {k: after[k] for k in before} == before and len(after) == 13
    again = reopen()
    assert said(again.history) == EVERYTHING
    assert again.message_count == 13
    # The next turn sends what this one sent: the summary and the recent half.
    assert context(again) == context(session) == [again.history[6].content, *EVERYTHING[6:]]
    assert "What was said so far." in context(again)[0]
    assert [m["content"] for m in prompt][1:] == EVERYTHING[6:]
    assert again.history[6].metadata["summarized_count"] == 6


def test_a_deferred_compaction_of_a_delegate_keeps_every_row(manager, monkeypatch):
    # The agent loop (delegated workers, scheduled and night runs) knows its
    # chat by id and commits the plan when the route answers.
    session = seed(manager)
    state = {}
    compact(monkeypatch, session, persist=False, compaction_state=state)
    assert len(session.history) == 12
    assert cc.apply_compaction_state_for_session(SID, state) is True
    assert said(reopen().history) == EVERYTHING
    assert len(context(reopen())) == 7
    assert cc.apply_compaction_state_for_session(SID, state) is False


def test_compacting_again_never_covers_a_row_twice(manager, monkeypatch):
    session = seed(manager)
    compact(monkeypatch, session, "First summary.")
    for i in range(12, 18):
        manager.add_message(SID, ChatMessage("user" if i % 2 == 0 else "assistant", f"message {i} about topic-{i}"))
    compact(monkeypatch, manager.get_session(SID), "Second summary.")
    again = reopen()
    assert said(again.history) == [f"message {i} about topic-{i}" for i in range(18)]
    texts = context(again)
    assert "First summary." in texts[0] and "Second summary." in texts[1]
    assert texts[2:] == [f"message {i} about topic-{i}" for i in range(12, 18)]
    ids = {m.metadata[FOLD_ID] for m in again.history if m.metadata.get(FOLD_ID)}
    assert len(ids) == 2 and {m.metadata[FOLDED_INTO] for m in again.history if m.metadata.get(FOLDED_INTO)} == ids


def test_a_repeated_message_is_not_taken_for_the_one_already_covered(manager, monkeypatch):
    session = seed(manager)
    compact(monkeypatch, session)
    manager.add_message(SID, ChatMessage("user", EVERYTHING[0]))
    session = manager.get_session(SID)
    rows = session.get_context_messages()
    cc.annotate_history_positions(session, rows)
    assert rows[-1][cc.HISTORY_INDEX_KEY] == len(session.history) - 1


def test_undoing_past_the_summary_gives_the_messages_back_to_the_model(manager, monkeypatch):
    compact(monkeypatch, seed(manager))
    assert manager.truncate_messages(SID, 4)
    assert context(reopen()) == EVERYTHING[:4]


def test_undoing_after_the_summary_keeps_it(manager, monkeypatch):
    compact(monkeypatch, seed(manager))
    assert manager.truncate_messages(SID, 9)
    again = reopen()
    assert context(again) == [again.history[6].content, *EVERYTHING[6:8]]


def test_rows_written_a_microsecond_apart_keep_their_order(manager, factory, monkeypatch):
    # An import, a restored version or an older compaction writes them like that.
    session = seed(manager)
    assert manager.replace_messages(SID, list(session.history))
    compact(monkeypatch, manager.get_session(SID))
    rows = stored(factory)
    assert [r.content for r in rows if "Conversation summary" not in r.content] == EVERYTHING
    assert "Conversation summary" in rows[6].content
    assert len({r.timestamp for r in rows}) == 13


def test_nothing_changes_when_a_message_is_not_stored_yet(manager, factory, monkeypatch):
    session = seed(manager)
    del session.history[2].metadata["_db_id"]
    before = stored(factory)
    rows = session.get_context_messages()
    cc.annotate_history_positions(session, rows)
    assert cc._update_session_history(session, "Summary.", cc._history_targets(rows[:6], rows[6:])) is False
    assert stored(factory) == before and len(session.history) == 12
    assert not folded_rows(session.history)


def test_a_chat_compacted_by_an_earlier_version_reads_the_same(manager, monkeypatch):
    manager.create_session(session_id=SID, name="Old", endpoint_url="http://local", model="test")
    old = [ChatMessage("system", "[Conversation summary]\nOld summary.", metadata={"compacted": True, "summarized_count": 40}),
           ChatMessage("user", "question"), ChatMessage("assistant", "answer")]
    assert manager.replace_messages(SID, old)
    again = reopen()
    assert context(again) == ["[Conversation summary]\nOld summary.", "question", "answer"]
    assert not folded_rows(again.history)


def test_the_previous_build_sends_the_same_and_never_picks_a_covered_row(manager, monkeypatch):
    # What that build's prompt filter does with these rows: it must stay true
    # for going back to be safe (it deletes the rows it compacts).
    compact(monkeypatch, seed(manager))
    again = reopen()
    earlier = [m for m in again.history
               if (m.metadata or {}).get("source") != "slash" and not (m.metadata or {}).get("empty_answer")]
    assert [m.content for m in earlier] == context(again)


def test_the_message_keeps_its_own_metadata(manager, monkeypatch):
    session = seed(manager, 2)
    manager.add_message(SID, ChatMessage("user", "from a job", metadata={"source": "mailbox", "client_message_id": "c1"}))
    manager.add_message(SID, ChatMessage("assistant", "/setup done", metadata={"source": "slash"}))
    for i in range(6):
        manager.add_message(SID, ChatMessage("user" if i % 2 == 0 else "assistant", f"later {i}"))
    assert manager.fold_messages(SID, [0, 1, 2, 3], ChatMessage("system", "[Conversation summary]\nS"))
    copies = copied_metadata(reopen().history[:4])
    assert copies[2]["source"] == "mailbox" and copies[2]["client_message_id"] == "c1"
    assert FOLDED_INTO not in copies[2] and copies[3]["source"] == "slash"
    # Alone again, only the command chatter stays out of the prompt.
    assert unsent_rows(reopen().history[:4]) == {3}


# ---- the routes ------------------------------------------------------------

@pytest.fixture
def client(manager, factory, monkeypatch):
    import routes.history.history_routes as hr
    import routes.session_routes as sr
    import src.endpoint_resolver as endpoint_resolver
    import src.llm_core as llm_core

    async def fake(*a, **k):
        client.asked = a[2][1]["content"]
        return "Summary by hand."

    monkeypatch.setattr(llm_core, "llm_call_async", fake)
    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", lambda *a, **k: (None, None, {}))
    for module in (hr, sr):
        monkeypatch.setattr(module, "_verify_session_owner", lambda request, sid, *a, **k: None)
        monkeypatch.setattr(module, "SessionLocal", factory)
    app = FastAPI()
    app.include_router(sr.setup_session_routes(manager, {}))
    app.include_router(hr.setup_history_routes(manager, include_compact=False))
    client = TestClient(app)
    return client


def test_compacting_by_hand_keeps_and_shows_every_message(manager, client):
    seed(manager)
    out = client.post(f"/api/session/{SID}/compact").json()
    assert out == {"ok": True, "summarized": 8, "kept": 4, "message_count": 13}
    shown = client.get(f"/api/history/{SID}").json()["history"]
    assert [m["content"] for m in shown if m["role"] != "system"] == EVERYTHING
    card = shown[8]
    assert card["metadata"][FOLD_ID] and card["metadata"]["summarized_count"] == 8
    assert {m["metadata"][FOLDED_INTO] for m in shown[:8]} == {card["metadata"][FOLD_ID]}
    assert context(reopen())[1:] == EVERYTHING[8:]


def test_a_second_compaction_by_hand_reads_only_what_the_model_reads(manager, client):
    seed(manager)
    client.post(f"/api/session/{SID}/compact")
    for i in range(12, 16):
        manager.add_message(SID, ChatMessage("user" if i % 2 == 0 else "assistant", f"message {i} about topic-{i}"))
    assert client.post(f"/api/session/{SID}/compact").json()["ok"]
    assert "message 0 " not in client.asked and "Summary by hand." in client.asked and "message 8 " in client.asked
    again = reopen()
    assert said(again.history) == [f"message {i} about topic-{i}" for i in range(16)]
    assert context(again) == ["[Conversation summary]\nSummary by hand.", *[f"message {i} about topic-{i}" for i in range(12, 16)]]
    # The first summary is one of the messages the second one covers.
    first, second = [m for m in again.history if m.metadata.get(FOLD_ID)]
    assert first.metadata[FOLDED_INTO] == second.metadata[FOLD_ID]


def test_too_little_left_to_compact_is_refused(manager, client):
    seed(manager)
    assert client.post(f"/api/session/{SID}/compact").status_code == 200
    assert client.post(f"/api/session/{SID}/compact").status_code == 400


def test_a_fork_takes_the_covered_messages(manager, client, monkeypatch):
    compact(monkeypatch, seed(manager))
    whole = client.post(f"/api/session/{SID}/fork", json={"keep_count": 13}).json()["id"]
    assert said(reopen(whole).history) == EVERYTHING
    assert len(context(reopen(whole))) == 7
    part = client.post(f"/api/session/{SID}/fork", json={"keep_count": 4}).json()["id"]
    assert context(reopen(part)) == EVERYTHING[:4]
    assert all(FOLDED_INTO not in m.metadata and "source" not in m.metadata for m in reopen(part).history)
    assert len(context(reopen())) == 7


def test_an_edit_above_the_summary_can_be_undone_exactly(manager, client, monkeypatch):
    compact(monkeypatch, seed(manager))
    before = [(m.role, m.content) for m in reopen().history]
    sent = context(reopen())
    version = client.post(f"/api/session/{SID}/truncate", json={"keep_count": 2, "reason": "edit"}).json()["version"]
    assert context(reopen()) == EVERYTHING[:2]
    assert client.post(f"/api/session/{SID}/versions/{version['id']}/restore").status_code == 200
    assert [(m.role, m.content) for m in reopen().history] == before
    assert context(reopen()) == sent


def test_an_answer_set_aside_before_compacting_still_belongs_to_its_question(manager, client, monkeypatch):
    seed(manager)
    client.post(f"/api/session/{SID}/truncate", json={"keep_count": 10, "reason": "regenerate"})
    manager.add_message(SID, ChatMessage("user", EVERYTHING[10]))
    manager.add_message(SID, ChatMessage("assistant", "another answer"))
    assert list(client.get(f"/api/session/{SID}/alternatives").json()["alternatives"]) == ["10"]
    compact(monkeypatch, manager.get_session(SID))
    found = client.get(f"/api/session/{SID}/alternatives").json()["alternatives"]
    assert list(found) == ["11"] and found["11"][0]["answer"] == EVERYTHING[11]


def test_continuing_an_answer_does_not_reach_into_the_covered_part(manager, client):
    session = seed(manager, 4)
    manager.add_message(SID, ChatMessage("user", "go on"))
    manager.add_message(SID, ChatMessage("assistant", "more"))
    assert manager.fold_messages(SID, [0, 1, 2, 3], ChatMessage("system", "[Conversation summary]\nS"))
    assert client.post(f"/api/session/{SID}/merge-last-assistant", json={}).json()["merged"] is False
    assert context(reopen()) == ["[Conversation summary]\nS", "go on", "more"]
    assert session.history


def test_the_export_has_the_covered_messages(manager, monkeypatch):
    from src.chat_export import export_session
    compact(monkeypatch, seed(manager))
    result = export_session(reopen(), "md")
    body = getattr(result, "content", None) or getattr(result, "body", None) or getattr(result, "data", result)
    body = body.decode("utf-8") if isinstance(body, bytes) else str(body)
    assert all(line in body for line in EVERYTHING)


def test_search_finds_a_covered_message(manager, factory, monkeypatch):
    from src import session_search
    compact(monkeypatch, seed(manager))
    monkeypatch.setattr(session_search, "SessionLocal", factory, raising=False)
    with factory() as db:
        hits = session_search._search_like(db, "topic-2", 5, None, True, 1, False, True, None)
    assert hits and "topic-2" in json.dumps(hits, default=str)


def test_a_side_thread_keeps_its_place(manager, factory, monkeypatch):
    from core.database import SessionWire
    from src import side_threads
    monkeypatch.setattr(side_threads, "SessionLocal", factory)
    session = seed(manager)
    for sid, anchor in (("early", 2), ("late", 9)):
        manager.create_session(session_id=sid, name=sid, endpoint_url="http://local", model="test")
        with factory() as db:
            db.add(SessionWire(id=sid, kind="branch", source_session_id=SID, target_session_id=sid, anchor_index=anchor))
            db.commit()
    compact(monkeypatch, session)
    early = [m["content"] for m in side_threads._branch_chain(manager, None, "early")]
    late = [m["content"] for m in side_threads._branch_chain(manager, None, "late")]
    assert early == EVERYTHING[:3]
    assert "What was said so far." in late[0] and late[1:] == EVERYTHING[6:10]


def test_taking_a_summary_out_leaves_the_chat_as_it_was(manager, factory, monkeypatch):
    from core.database import SessionWire
    from src.condense import expand
    session = seed(manager)
    manager.create_session(session_id="other", name="Aside", endpoint_url="http://local", model="test")
    with factory() as db:
        db.add(SessionWire(id="w", kind="branch", source_session_id=SID, target_session_id="other", anchor_index=9))
        db.commit()
    before = [(m.role, m.content, {k: v for k, v in m.metadata.items()}) for m in reopen().history]
    compact(monkeypatch, session)
    assert expand(manager, None, SID, 6) == {"restored": 6}
    assert [(m.role, m.content, m.metadata) for m in reopen().history] == before
    assert context(reopen()) == context(manager.get_session(SID)) == EVERYTHING
    with factory() as db:
        assert db.query(SessionWire).one().anchor_index == 9


def test_taking_out_a_summary_that_another_covers_passes_its_messages_up(manager, client):
    seed(manager)
    client.post(f"/api/session/{SID}/compact")
    for i in range(12, 16):
        manager.add_message(SID, ChatMessage("user" if i % 2 == 0 else "assistant", f"message {i} about topic-{i}"))
    client.post(f"/api/session/{SID}/compact")
    sent = context(reopen())
    assert manager.unfold_messages(SID, 8) == 8
    assert context(reopen()) == context(manager.get_session(SID)) == sent
    assert said(reopen().history) == [f"message {i} about topic-{i}" for i in range(16)]
    assert manager.unfold_messages(SID, 0) == 0


def test_an_edit_while_the_summary_is_written_wins(manager, client, monkeypatch):
    import src.llm_core as llm_core
    seed(manager)

    async def slow(*a, **k):
        manager.truncate_messages(SID, 3)
        for i in range(8):
            manager.add_message(SID, ChatMessage("user" if i % 2 else "assistant", f"after the edit {i}"))
        return "Summary of what is no longer there."

    monkeypatch.setattr(llm_core, "llm_call_async", slow)
    assert client.post(f"/api/session/{SID}/compact").status_code == 500
    assert context(reopen()) == [*EVERYTHING[:3], *[f"after the edit {i}" for i in range(8)]]


def test_a_turn_that_lands_while_the_summary_is_written_is_kept(manager, client, monkeypatch):
    import src.llm_core as llm_core
    seed(manager)

    async def slow(*a, **k):
        manager.add_message(SID, ChatMessage("user", "meanwhile"))
        return "Summary."

    monkeypatch.setattr(llm_core, "llm_call_async", slow)
    assert client.post(f"/api/session/{SID}/compact").status_code == 200
    assert said(reopen().history) == [*EVERYTHING, "meanwhile"]
    assert context(reopen())[-1] == "meanwhile"
