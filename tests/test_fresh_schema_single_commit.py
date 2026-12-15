"""A brand-new database gets its whole schema in one transaction.

sqlite3 runs DDL outside any transaction, so creating ~240 tables and indexes
on a new file used to commit (and fsync) each statement on its own: most of a
fresh start. These tests pin the single-transaction path and check it builds
the same schema as the per-statement one.
"""
import sqlite3

from sqlalchemy import create_engine, event

import core.database as db
import routes.email_helpers as email_helpers


def _schema(path):
    conn = sqlite3.connect(path)
    try:
        return sorted(conn.execute(
            "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall())
    finally:
        conn.close()


def _count_commits(engine):
    commits = []
    event.listen(engine, "commit", lambda conn: commits.append(1))
    return commits


def test_new_database_schema_is_created_with_one_commit(tmp_path, monkeypatch):
    fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    commits = _count_commits(fresh)
    monkeypatch.setattr(db, "engine", fresh)
    db._create_all(True)
    assert len(commits) == 1

    reference = create_engine(f"sqlite:///{tmp_path / 'reference.db'}")
    db.Base.metadata.create_all(bind=reference)
    assert _schema(tmp_path / "fresh.db") == _schema(tmp_path / "reference.db")
    assert sqlite3.connect(tmp_path / "fresh.db").execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_existing_database_keeps_the_incremental_path(tmp_path, monkeypatch):
    path = tmp_path / "existing.db"
    existing = create_engine(f"sqlite:///{path}")
    db.Base.metadata.create_all(bind=existing)
    dropped = sorted(db.Base.metadata.tables)[0]
    with existing.begin() as conn:
        conn.exec_driver_sql(f"DROP TABLE {dropped}")
    monkeypatch.setattr(db, "engine", existing)
    db._create_all(False)
    names = {name for _, name in _schema(path)}
    assert set(db.Base.metadata.tables) <= names


def test_scheduled_email_store_is_complete_on_a_new_file(tmp_path, monkeypatch):
    path = tmp_path / "scheduled_emails.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", path)
    email_helpers._init_scheduled_db()
    tables = {name for kind, name in _schema(path) if kind == "table"}
    assert {"scheduled_emails", "email_summaries", "email_tags"} <= tables
    # A second start on the same file is a no-op that keeps the schema.
    before = _schema(path)
    email_helpers._init_scheduled_db()
    assert _schema(path) == before
