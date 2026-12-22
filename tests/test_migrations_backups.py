"""Pre-migration copies are only created when work is due, and do not pile up."""
from __future__ import annotations

import time
from collections import namedtuple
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


def test_old_copies_go_away_and_the_last_two_and_the_recent_ones_stay(migration_database):
    engine, backup_dir = migration_database
    backup_dir.mkdir(parents=True)
    now = int(time.time() * 1000)
    day = 86_400_000
    made = {name: backup_dir / f"app.{now - days * day}.pre-migration.db" for name, days in (("month", 30), ("week", 7), ("today", 0.5))}
    others = [backup_dir / f"other.{now - 30 * day}.pre-migration.db", backup_dir / "app.mine.db"]
    for path in (*made.values(), *others):
        path.write_bytes(b"copy")

    def fails():
        raise RuntimeError("no")

    with pytest.raises(migrations.MigrationFailed):
        migrations.run(engine, [("fails", fails)])
    assert made["month"].exists(), "nothing goes away until a migration has finished"

    latest = Path(migrations.run(engine, [("nothing", lambda: None)])["backup"])
    assert latest.exists() and made["today"].exists() and all(path.exists() for path in others)
    assert not made["month"].exists() and not made["week"].exists()


def test_a_disk_without_room_for_the_copy_does_not_leave_half_of_one(migration_database, monkeypatch):
    engine, backup_dir = migration_database
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(migrations.shutil, "disk_usage", lambda path: usage(10, 10, 0))
    result = migrations.run(engine, [("nothing", lambda: None)])
    assert result["applied"] and result["backup"] is None and list(backup_dir.iterdir()) == []

    monkeypatch.setattr(migrations.shutil, "disk_usage", lambda path: usage(10**12, 0, 10**12))

    def cut(src, dst):
        dst.write_bytes(b"half")
        raise OSError("disk is full")

    (backup_dir / "app.1.pre-migration.part").write_bytes(b"left by a power cut")
    monkeypatch.setattr(migrations, "_wal_safe_copy", cut)
    assert migrations.run(engine, [("something else", lambda: None)])["backup"] is None
    assert list(backup_dir.iterdir()) == []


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
