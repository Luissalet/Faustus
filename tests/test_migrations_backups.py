"""Pre-migration copies are only created when work is due."""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from src import migrations


@pytest.fixture()
def migration_database(tmp_path, monkeypatch):
    monkeypatch.delenv("ODYSSEUS_BACKUP_DIR", raising=False)
    monkeypatch.delenv("FAUSTUS_BACKUP_DIR", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    engine = create_engine(f"sqlite:///{(data_dir / 'app.db').as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE widgets (id INTEGER PRIMARY KEY)"))
        yield engine, tmp_path / "backups" / "pre-migration"
    finally:
        engine.dispose()


def test_empty_plan_leaves_the_database_and_backup_directory_untouched(migration_database):
    engine, backup_dir = migration_database

    result = migrations.run(engine, [])

    assert not backup_dir.exists()
    assert result["ok"] and not result["applied"]
    with engine.connect() as conn:
        tables = conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))
        assert tables.scalars().all() == ["widgets"]


def test_pending_plan_creates_one_copy_and_noop_runs_keep_it(migration_database):
    engine, backup_dir = migration_database

    def add_color():
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE widgets ADD COLUMN color TEXT"))

    steps = [("add_color", add_color)]
    result = migrations.run(engine, steps)

    backup = Path(result["backup"])
    assert list(backup_dir.iterdir()) == [backup]
    assert backup.match("app.*.pre-migration.db")
    saved = create_engine(f"sqlite:///{backup.as_posix()}")
    try:
        with saved.connect() as conn:
            columns = conn.execute(text("PRAGMA table_info(widgets)"))
            assert [column[1] for column in columns] == ["id"]
    finally:
        saved.dispose()

    before = backup.read_bytes()
    assert not migrations.run(engine, steps)["applied"]
    assert not migrations.run(engine, [])["applied"]
    assert list(backup_dir.iterdir()) == [backup]
    assert backup.read_bytes() == before
    assert migrations.last_applied(engine)["version"] == result["version"]
