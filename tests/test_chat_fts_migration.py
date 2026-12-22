"""The transcript index is built and kept in step without reading all of it for each message."""
import sqlite3
import time

import pytest

import core.database as db

OLD_TRIGGERS = """
CREATE TRIGGER chat_messages_fts_ai AFTER INSERT ON chat_messages BEGIN
  INSERT INTO chat_messages_fts(content, message_id, session_id, role) VALUES (new.content, new.id, new.session_id, new.role); END;
CREATE TRIGGER chat_messages_fts_au AFTER UPDATE ON chat_messages BEGIN
  DELETE FROM chat_messages_fts WHERE message_id = old.id;
  INSERT INTO chat_messages_fts(content, message_id, session_id, role) VALUES (new.content, new.id, new.session_id, new.role); END;
"""


@pytest.fixture
def base(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    monkeypatch.setattr(db, "DATABASE_URL", f"sqlite:///{path}")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE chat_messages (id VARCHAR PRIMARY KEY, session_id VARCHAR, role VARCHAR, content TEXT, metadata TEXT);
        CREATE VIRTUAL TABLE chat_messages_fts USING fts5(content, message_id UNINDEXED, session_id UNINDEXED, role UNINDEXED);
    """ + OLD_TRIGGERS)
    yield conn
    conn.close()


def found(conn, word):
    return sorted(r[0] for r in conn.execute("SELECT message_id FROM chat_messages_fts WHERE chat_messages_fts MATCH ?", (word,)))


def in_step(conn):
    return (conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone() == conn.execute("SELECT COUNT(*) FROM chat_messages_fts").fetchone()
            and not conn.execute("SELECT 1 FROM chat_messages m LEFT JOIN chat_messages_fts_ids i ON i.message_id = m.id "
                                 "LEFT JOIN chat_messages_fts f ON f.rowid = i.rid AND f.message_id = m.id WHERE f.rowid IS NULL").fetchall())


def test_a_big_index_is_checked_in_one_pass_and_repaired(base):
    filler = "palabra " * 400
    base.executemany("INSERT INTO chat_messages VALUES (?, 's', 'user', ?, NULL)",
                     ((f"m{n}", f"{filler} unica{n}") for n in range(6000)))
    base.execute("DROP TRIGGER chat_messages_fts_ai")
    base.execute("INSERT INTO chat_messages VALUES ('late', 's', 'user', 'perdido', NULL)")            # never indexed
    base.execute("INSERT INTO chat_messages_fts(content, message_id) VALUES ('repetido', 'm1')")        # indexed twice
    base.execute("INSERT INTO chat_messages_fts(content, message_id) VALUES ('huerfano', 'gone')")      # its message is gone
    base.commit()
    started = time.perf_counter()
    db._migrate_chat_messages_fts()
    assert time.perf_counter() - started < 6, "one pass over the index, not one per message"
    assert found(base, "perdido") == ["late"] and found(base, "unica4321") == ["m4321"]
    assert found(base, "repetido") == [] and found(base, "huerfano") == []
    assert in_step(base)
    db._migrate_chat_messages_fts()
    assert in_step(base)


@pytest.mark.parametrize("step", ["_index_chat_messages", "_scrub_legacy_chat_message_fts_media"])
def test_a_failure_half_way_leaves_the_index_of_before_working(base, monkeypatch, step):
    base.execute("INSERT INTO chat_messages VALUES ('a', 's', 'user', 'manzana', NULL)")
    base.commit()
    real = getattr(db, step)

    def fails(*args):
        real(*args)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(db, step, fails)
    db._migrate_chat_messages_fts()
    base.execute("INSERT INTO chat_messages VALUES ('b', 's', 'user', 'pera', NULL)")
    base.commit()
    assert found(base, "manzana") == ["a"] and found(base, "pera") == ["b"]
    monkeypatch.setattr(db, step, real)
    db._migrate_chat_messages_fts()
    assert in_step(base)


def test_the_triggers_follow_every_change(base):
    db._migrate_chat_messages_fts()
    base.execute("INSERT INTO chat_messages VALUES ('a', 's', 'user', 'manzana', NULL)")
    base.execute("INSERT INTO chat_messages VALUES ('b', 's', 'user', 'data:image/png;base64,AAAA', NULL)")
    assert found(base, "manzana") == ["a"] and found(base, "omitted") == ["b"]
    base.execute("UPDATE chat_messages SET metadata = '{}' WHERE id = 'a'")
    base.execute("UPDATE chat_messages SET content = 'pera' WHERE id = 'a'")
    assert found(base, "manzana") == [] and found(base, "pera") == ["a"]
    base.execute("INSERT OR REPLACE INTO chat_messages VALUES ('a', 's', 'user', 'ciruela', NULL)")
    assert found(base, "pera") == [] and found(base, "ciruela") == ["a"]
    base.execute("DELETE FROM chat_messages WHERE id = 'a'")
    assert found(base, "ciruela") == [] and in_step(base)
    base.commit()
