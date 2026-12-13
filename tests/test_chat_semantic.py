"""Transcript search by person and by meaning (src/chat_semantic.py), with a fake embedder."""
from datetime import datetime, timedelta

from src import chat_semantic
from src.session_search import search_session_messages
from src.tool_execution import _search_time_bounds
from src.tool_schemas import function_call_to_tool_block
from tests.test_session_search import _add_message, _add_session, _db

# A toy vector space: each topic is one axis, a text lands on the axes of the words it contains.
TOPICS = {"dinero": ("presupuesto", "gasto", "euros", "coste", "dinero"),
          "viaje": ("viaje", "vuelo", "hotel", "maleta"),
          "salud": ("médico", "cita", "salud")}


def fake_embed(texts, kind):
    vecs = []
    for t in texts:
        low = t.lower()
        vecs.append([float(sum(w in low for w in words)) or 0.001 for words in TOPICS.values()])
    return {"ok": True, "model": "toy", "dim": len(TOPICS), "vectors": vecs}


def _seed(db):
    base = datetime(2026, 11, 1, 10, 0)
    _add_session(db, "a", owner="alice", name="Plan con Marta")
    _add_session(db, "b", owner="alice", name="Otra cosa")
    _add_session(db, "c", owner="bob", name="Ajeno")
    _add_message(db, "a", "a1", "user", "Marta dice que el presupuesto del viaje se pasa de euros", base)
    _add_message(db, "a", "a2", "assistant", "Reservamos el hotel y el vuelo para Marta", base + timedelta(hours=1))
    _add_message(db, "b", "b1", "user", "Cuánto dinero llevamos gastado este mes en total", base + timedelta(days=1))
    _add_message(db, "b", "b2", "user", "Pedir cita con el médico la semana que viene", base + timedelta(days=2))
    _add_message(db, "c", "c1", "user", "El coste del gasto de bob en euros", base)
    db.commit()


def test_meaning_lane_finds_other_words_and_keeps_owner_and_person_scope(tmp_path, monkeypatch):
    db = _db(with_fts=True)
    path = str(tmp_path / "sem.sqlite3")
    monkeypatch.setattr(chat_semantic, "_family_embed", fake_embed)
    monkeypatch.setattr(chat_semantic, "_db_path", lambda: path)
    try:
        _seed(db)
        # No message says «coste»: the literal lane finds nothing for alice...
        assert search_session_messages("coste", owner="alice", db=db) == []
        # ...the meaning lane finds her money messages, never bob's.
        hits = [r.message_id for r in search_session_messages("coste", owner="alice", db=db, semantic="only")]
        assert set(hits) >= {"a1", "b1"} and "c1" not in hits and "b2" not in hits
        assert chat_semantic.status(path)["vectors"] == 5
        # auto: words first, meaning added when the words find little.
        auto = [r.message_id for r in search_session_messages("coste", owner="alice", db=db, semantic="auto")]
        assert set(auto) >= {"a1", "b1"}
        # Person scope: only conversations that name Marta.
        marta = [r.message_id for r in search_session_messages("coste", owner="alice", db=db, semantic="only",
                                                              person="Marta")]
        assert marta and set(marta) <= {"a1", "a2"}
        literal_marta = [r.message_id for r in search_session_messages("hotel", owner="alice", db=db, person="marta|Ana")]
        assert literal_marta == ["a2"]
        assert search_session_messages("hotel", owner="alice", db=db, person="Nadie") == []
        # The window still applies to the meaning lane.
        late = [r.message_id for r in search_session_messages("coste", owner="alice", db=db, semantic="only",
                                                             after="2026-11-01T12:00")]
        assert "a1" not in late
    finally:
        db.close()


def test_without_an_embedder_the_lane_answers_nothing_and_says_why(tmp_path, monkeypatch):
    db = _db(with_fts=False)
    monkeypatch.setattr(chat_semantic, "_family_embed", lambda texts, kind: {"ok": False, "error": "hub unreachable"})
    monkeypatch.setattr(chat_semantic, "_db_path", lambda: str(tmp_path / "s.sqlite3"))
    try:
        _seed(db)
        assert search_session_messages("coste", owner="alice", db=db, semantic="only") == []
        assert "hub unreachable" in chat_semantic.last_error
        # literal answers are unchanged in auto mode
        assert [r.message_id for r in search_session_messages("hotel", owner="alice", db=db, semantic="auto")] == ["a2"]
    finally:
        db.close()


def test_native_call_keeps_bounds_person_and_mode():
    block = function_call_to_tool_block("search_chats", '{"query": "hotel", "after": "2026-10-01", '
                                                       '"person": "Marta", "mode": "semantic"}')
    assert _search_time_bounds(block.content) == {"after": "2026-10-01", "person": "Marta", "mode": "semantic"}
