"""The copy taken before a schema migration goes next to the data folder in use.

It used to be computed from the app root (the checkout), whatever database was
being migrated: every test that started a throwaway database (a subprocess that
imports `core.database` with its own DATABASE_URL, a test that reloads it) left
its copy in the checkout's own `backups/pre-migration`, next to the copies of the
real database. Nothing in a test run may add a file there.
"""
from __future__ import annotations

import os
import subprocess
import sys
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


def test_starting_the_app_database_in_another_process_leaves_the_checkout_alone(tmp_path):
    """The path that actually leaked: `import core.database` runs init_db() and
    its migrations against whatever DATABASE_URL the process was given."""
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "app.db"
    env = {k: v for k, v in os.environ.items()
           if k not in ("ODYSSEUS_BACKUP_DIR", "FAUSTUS_BACKUP_DIR")}
    env.update({
        "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
        "ODYSSEUS_DATA_DIR": str(data),
        "PYTHONPATH": str(REPO_ROOT),
    })
    before = _names(REPO_PRE_MIGRATION)

    done = subprocess.run(
        [sys.executable, "-c", "import core.database"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=110,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert _names(REPO_PRE_MIGRATION) == before
    assert _names(tmp_path / "backups" / "pre-migration"), \
        "the process migrated its database, so its copy belongs beside that database"
