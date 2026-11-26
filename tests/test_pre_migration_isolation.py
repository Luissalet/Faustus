"""The copy taken before a schema migration goes next to the data folder in use.

It used to be computed from the app root (the checkout), whatever database was
being migrated: every test that started a throwaway database (a subprocess that
imports `core.database` with its own DATABASE_URL, a test that reloads it) left
its copy in the checkout's own `backups/pre-migration`, next to the copies of the
real database. Nothing in a test run may add a file there.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from src import migrations
from src.runtime_paths import get_app_root

REPO_ROOT = Path(get_app_root())
REPO_PRE_MIGRATION = REPO_ROOT / "backups" / "pre-migration"


def _names(folder: Path) -> set:
    return {p.name for p in folder.iterdir()} if folder.is_dir() else set()


@pytest.fixture()
def no_backup_override(monkeypatch):
    monkeypatch.delenv("ODYSSEUS_BACKUP_DIR", raising=False)
    monkeypatch.delenv("FAUSTUS_BACKUP_DIR", raising=False)


def test_the_copy_folder_sits_beside_the_data_folder_of_the_database(tmp_path, no_backup_override):
    db_path = tmp_path / "instance" / "data" / "app.db"
    assert migrations._pre_migration_dir(db_path) == tmp_path / "instance" / "backups" / "pre-migration"


def test_a_backup_folder_named_by_the_caller_still_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("FAUSTUS_BACKUP_DIR", str(tmp_path / "chosen"))
    db_path = tmp_path / "data" / "app.db"
    assert migrations._pre_migration_dir(db_path) == tmp_path / "chosen" / "pre-migration"


def test_a_migration_of_a_database_outside_the_checkout_leaves_the_checkout_alone(
        tmp_path, no_backup_override):
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "app.db"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE widgets (id INTEGER PRIMARY KEY)"))
        before = _names(REPO_PRE_MIGRATION)

        result = migrations.run(engine, [("noop", lambda: None)], name="isolation")

        assert Path(result["backup"]).parent == tmp_path / "backups" / "pre-migration"
        assert Path(result["backup"]).is_file()
        assert _names(REPO_PRE_MIGRATION) == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("initial_state", ["new", "legacy-no-history", "pending-with-history"])
def test_starting_the_app_database_in_another_process_leaves_the_checkout_alone(
        tmp_path, no_backup_override, initial_state):
    """Importing core.database exercises init_db without starting a server."""
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "app.db"
    url = f"sqlite:///{db_path.as_posix()}"
    previous_versions = [("old",)] if initial_state == "pending-with-history" else []
    if initial_state != "new":
        seed = create_engine(url)
        try:
            with seed.begin() as conn:
                conn.execute(text("CREATE TABLE widgets (id INTEGER PRIMARY KEY, name TEXT)"))
                conn.execute(text("INSERT INTO widgets VALUES (1, 'legacy data')"))
            if previous_versions:
                migrations.ensure_table(seed)
                with seed.begin() as conn:
                    conn.execute(text(
                        "INSERT INTO schema_migrations (version, checksum, applied_at, steps) VALUES "
                        "('old', :checksum, '2000-01-01T00:00:00+00:00', 1)"
                    ), {"checksum": migrations.checksum_of([("old_step", lambda: None)])})
        finally:
            seed.dispose()

    env = {
        **os.environ,
        "DATABASE_URL": url,
        "FAUSTUS_DIR": str(data),
        "ODYSSEUS_DATA_DIR": str(data),
        "PYTHONPATH": str(REPO_ROOT),
    }
    before = _names(REPO_PRE_MIGRATION)

    done = subprocess.run(
        [sys.executable, "-c", "import core.database"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=110,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert _names(REPO_PRE_MIGRATION) == before
    backup_dir = tmp_path / "backups" / "pre-migration"
    if initial_state == "new":
        assert not backup_dir.exists()
    else:
        backup, = backup_dir.glob("app.*.pre-migration.db")
        with closing(sqlite3.connect(backup)) as saved:
            assert saved.execute("SELECT name FROM widgets").fetchall() == [("legacy data",)]
            assert saved.execute("SELECT version FROM schema_migrations").fetchall() == previous_versions

    assert db_path.is_file()
    with closing(sqlite3.connect(db_path)) as live:
        applied = live.execute(
            "SELECT steps FROM schema_migrations ORDER BY applied_at DESC"
        ).fetchall()
        assert len(applied) == len(previous_versions) + 1
        assert applied[0][0] > 1
        if initial_state != "new":
            assert live.execute("SELECT name FROM widgets").fetchall() == [("legacy data",)]
