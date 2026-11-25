"""A test run must not touch the checkout's own database or its migration copies.

`tests/conftest.py` takes a metadata-only snapshot of `data/app.db` (and its
`-wal` and `-shm`) and of `backups/pre-migration` when the session starts
(`tests/_checkout_guard.py`; the database is never opened). This test fails
when, by the time it runs, a copy has appeared in that folder, one of those
files has changed, or this process has opened the database; the same conftest
repeats the comparison when the session ends and fails the run, so a test that
runs after this one is caught too.

If it fails while you were also using the Faustus that runs from this checkout,
that instance writing its own app.db or migrating is the other possible cause.
"""
import os
import sqlite3
import subprocess
import sys

import pytest

from tests import _checkout_guard

ROOT = _checkout_guard.ROOT


def test_the_checkout_database_and_its_migration_copies_are_unchanged():
    assert _checkout_guard.changes() == []


@pytest.fixture()
def watched(tmp_path, monkeypatch):
    """The guard pointed at a throwaway data folder, with a fresh start state."""
    data = tmp_path / "data"
    data.mkdir()
    copies = tmp_path / "backups" / "pre-migration"
    copies.mkdir(parents=True)
    monkeypatch.setattr(_checkout_guard, "DB_FILE", str(data / "app.db"))
    monkeypatch.setattr(_checkout_guard, "COPIES_DIR", str(copies))
    monkeypatch.setattr(_checkout_guard, "_start", None)
    monkeypatch.setattr(_checkout_guard, "_opened", [])
    return data / "app.db", copies


def test_the_guard_names_a_new_copy_and_a_changed_database(watched):
    """The guard itself: without this, a guard that never fires would pass."""
    db, copies = watched
    db.write_bytes(b"one")
    _checkout_guard._opened.clear()  # the test's own setup, not the code under watch
    _checkout_guard.start()
    assert _checkout_guard.changes() == []

    (copies / "app.1.pre-migration.db").write_bytes(b"x")
    db.write_bytes(b"two!")  # the guard also reports that this process opened it
    found = _checkout_guard.changes()
    assert any("1 new file(s)" in line and "app.1.pre-migration.db" in line for line in found)
    assert any("app.db changed" in line for line in found)


def test_a_committed_write_that_only_reached_the_wal_is_seen(watched):
    """With WAL on, a committed row sits in `app.db-wal` until a checkpoint: the
    main file keeps its date and size, so only the sidecar shows the write."""
    db, _ = watched
    conn = sqlite3.connect(str(db))  # opened before the guard starts: not an open to report
    try:
        _checkout_guard._opened.clear()  # the connect above is the test's own setup
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # WAL emptied, main file complete
        main_before = os.stat(db)
        _checkout_guard.start()
        assert _checkout_guard.changes() == []

        conn.execute("INSERT INTO t VALUES ('committed, not checkpointed')")
        conn.commit()

        main_after = os.stat(db)
        assert (main_after.st_mtime_ns, main_after.st_size) == (main_before.st_mtime_ns, main_before.st_size), \
            "the point of this case: the main file did not change"
        found = _checkout_guard.changes()
        assert len(found) == 1 and "app.db-wal changed" in found[0], found
    finally:
        conn.close()


def test_an_open_that_changes_nothing_on_disk_is_seen(watched):
    db, _ = watched
    db.write_bytes(b"")
    _checkout_guard._opened.clear()  # the test's own setup, not the code under watch
    _checkout_guard.start()
    assert _checkout_guard.changes() == []

    sqlite3.connect(str(db)).close()  # reads and writes nothing
    with open(db, "rb"):
        pass

    found = _checkout_guard.changes()
    assert len(found) == 1 and "opened the checkout's database" in found[0], found
    assert "sqlite3.connect" in found[0] and "open " in found[0]


def test_other_files_are_not_mistaken_for_the_database(watched):
    db, _ = watched
    _checkout_guard.start()
    other = db.parent / "other.db"
    sqlite3.connect(str(other)).close()
    assert _checkout_guard.changes() == []


# ── which files a DATABASE_URL can open ────────────────────────────────────

CHECKOUT = os.path.abspath(os.path.join(os.sep, "checkout"))
DATA_APP_DB = os.path.join(CHECKOUT, "data", "app.db")


def _files(url, cwd=None):
    return [os.path.normcase(os.path.abspath(p)) for p in
            _checkout_guard.sqlite_url_files(url, CHECKOUT, cwd or os.path.join(CHECKOUT, "elsewhere"))]


@pytest.mark.parametrize("url", [
    "sqlite:///" + DATA_APP_DB.replace(os.sep, "/"),
    "sqlite+pysqlite:///" + DATA_APP_DB.replace(os.sep, "/"),  # the case that got through
    "sqlite+aiosqlite:///" + DATA_APP_DB.replace(os.sep, "/"),
    "sqlite:///data/app.db",
    "sqlite:///./data/app.db",
    "sqlite:///data/../data/app.db?timeout=5",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?uri=true",
    "sqlite:///file:///" + DATA_APP_DB.replace(os.sep, "/").lstrip("/") + "?uri=true",
    "sqlite:///file://localhost/" + DATA_APP_DB.replace(os.sep, "/").lstrip("/") + "?uri=true&mode=rwc",
    "sqlite:///file:data/app.db?uri=true",  # a relative URI path, from the working folder
])
def test_every_url_that_opens_the_checkouts_database_is_resolved_to_it(url):
    cwd = CHECKOUT if "file:data/" in url else None
    assert os.path.normcase(DATA_APP_DB) in _files(url, cwd), (url, _files(url, cwd))


@pytest.mark.parametrize("url", [
    "sqlite:///:memory:",
    "sqlite://",
    "sqlite+pysqlite:///:memory:",
    "sqlite:///file::memory:?cache=shared&uri=true",
    "sqlite:///file:app?mode=memory&cache=shared&uri=true",
    "postgresql://user:pw@localhost/app",
    "not a url",
    "",
])
def test_urls_that_open_no_file_resolve_to_nothing(url):
    assert _files(url) == []


# `mode=memory` / `file::memory:` mean a memory database only when SQLite reads the
# name as a URI (`uri=true`); read literally they are part of a file name that opens
# the file (the application treats `file:` names as literal unless `uri=true`).
LITERAL_READS_THE_FILE = [
    "sqlite:///file:fixture/../data/app.db?mode=memory",
    "sqlite:///file:fixture/../data/app.db?mode=memory&uri=false",
    "sqlite:///file:fixture/../data/app.db?uri=false&mode=memory&cache=shared",
    "sqlite:///file:data/app.db?mode=memory&uri=0",
    # the driver reads the key `uri` exactly: `URI=true` is ignored and the name stays literal
    "sqlite:///file:fixture/../data/app.db?mode=memory&URI=true",
    "sqlite:///file:fixture/../data/app.db?mode=memory&Uri=1",
    # an uppercase scheme is not a SQLite URI, whatever `uri` says
    "sqlite:///FILE:fixture/../data/app.db?mode=memory&uri=true",
    # a value the driver cannot read as a bool does not make it a URI
    "sqlite:///file:fixture/../data/app.db?mode=memory&uri=maybe",
]

# Read as a URI, SQLite applies `mode` only with the key and the value exactly
# `mode` and `memory`; anything else opens the file named by the URI.
URI_THAT_STILL_OPENS_THE_FILE = [
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?MODE=memory&uri=true",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?Mode=memory&uri=true",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?mode=Memory&uri=true",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?mode=MEMORY&uri=true",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?mode=memory&mode=rwc&uri=true",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?mode=rwc&mode=memory&uri=true",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?mode=rwc&uri=true",
    "sqlite:///file:" + DATA_APP_DB.replace(os.sep, "/") + "?cache=shared&uri=true",
    "sqlite:///file:fixture/../data/app.db?MODE=memory&uri=true",
]


@pytest.mark.parametrize("url", URI_THAT_STILL_OPENS_THE_FILE)
def test_read_as_a_uri_a_mode_that_sqlite_does_not_apply_still_opens_the_file(url):
    assert os.path.normcase(DATA_APP_DB) in _files(url, CHECKOUT), (url, _files(url, CHECKOUT))


@pytest.mark.parametrize("url", LITERAL_READS_THE_FILE)
def test_a_file_name_read_literally_is_not_taken_for_a_memory_database(url):
    assert os.path.normcase(DATA_APP_DB) in _files(url, CHECKOUT), (url, _files(url, CHECKOUT))


@pytest.mark.parametrize("url", [
    "sqlite:///file:fixture/../data/app.db?mode=memory&uri=true",
    "sqlite:///file:fixture/../data/app.db?uri=true&mode=memory",
    "sqlite:///file:data/app.db?mode=memory&uri=1",
    "sqlite:///file:data/app.db?mode=memory&uri=TRUE",  # the value is read as a bool whatever its case
    "sqlite:///file:data/app.db?mode=memory&uri=y",
    "sqlite:///file:data/app.db?mode=memory&uri=t",
    "sqlite:///file:data/app.db?mode=memory&uri=on",
    "sqlite:///file::memory:?uri=true",
    "sqlite:///file::memory:?cache=shared&uri=true",
    "sqlite:///file::memory:#fragment?uri=true",
    "sqlite:///file:%3Amemory%3A?uri=true",  # the same name, percent-escaped
    "sqlite:///file::memory%3A?uri=true",
])
def test_read_as_a_uri_mode_memory_opens_no_file(url):
    assert _files(url, CHECKOUT) == []


# SQLite treats only the whole name `:memory:` as the special one; a longer path that
# starts with it is an ordinary file name (and `/../` climbs out of the odd first part).
LONGER_THAN_THE_SPECIAL_NAME = [
    "sqlite:///file::memory:/../data/app.db?uri=true",
    "sqlite:///file::memory:/../data/app.db?uri=true&cache=shared",
    "sqlite:///file::memory:/../data/app.db?uri=1&mode=rwc",
]


@pytest.mark.parametrize("url", LONGER_THAN_THE_SPECIAL_NAME)
def test_a_longer_name_that_starts_like_the_memory_one_still_opens_its_file(url):
    assert os.path.normcase(DATA_APP_DB) in _files(url, CHECKOUT), (url, _files(url, CHECKOUT))


@pytest.mark.parametrize("url", [
    "sqlite:///file::memory:algo?uri=true",
    "sqlite:///file::memory:.db?uri=true",
    "sqlite:///file::memory:/y.db?uri=true",
    "sqlite:///file::memory:%2Fz.db?uri=true",
    "sqlite:///:memory:algo",
    "sqlite:///:memory:/../data/app.db",
])
def test_a_name_that_only_starts_like_the_memory_one_is_never_taken_for_it(url):
    assert _files(url, CHECKOUT) != [], url


def test_a_database_elsewhere_resolves_elsewhere():
    elsewhere = os.path.abspath(os.path.join(os.sep, "tmp", "x", "app.db")).replace(os.sep, "/")
    assert _files("sqlite+pysqlite:///" + elsewhere) == [os.path.normcase(os.path.abspath(elsewhere))]


@pytest.mark.parametrize("form", ["pysqlite", "literal_mode_memory", "literal_uri_false",
                                  "uppercase_uri_key", "uppercase_mode_key", "memory_prefix_path"])
def test_a_session_started_with_a_url_into_the_checkouts_data_does_not_open_it(form, tmp_path):
    """The regression, end to end: a pytest run given a DATABASE_URL that points at
    the checkout's own data/app.db (the `sqlite+pysqlite` form used to get through)
    must neither create nor open it. conftest imports core.database while loading,
    which is where a surviving URL opens the file."""
    target = os.path.join(ROOT, "data", "app.db")
    existed = os.path.exists(target)
    env = {k: v for k, v in os.environ.items() if k not in ("ODYSSEUS_DATA_DIR", "FAUSTUS_BACKUP_DIR", "ODYSSEUS_BACKUP_DIR")}
    env["DATABASE_URL"] = {
        "pysqlite": "sqlite+pysqlite:///" + target.replace(os.sep, "/"),
        # the file name read literally, from the working folder (the checkout)
        "literal_mode_memory": "sqlite:///file:fixture/../data/app.db?mode=memory",
        "literal_uri_false": "sqlite:///file:fixture/../data/app.db?mode=memory&uri=false",
        "uppercase_uri_key": "sqlite:///file:fixture/../data/app.db?mode=memory&URI=true",
        "memory_prefix_path": "sqlite:///file::memory:/../data/app.db?uri=true",
        "uppercase_mode_key": "sqlite:///file:" + target.replace(os.sep, "/") + "?MODE=memory&uri=true",
    }[form]
    env["FAUSTUS_DIR"] = str(tmp_path)

    done = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_repo_data_untouched.py", "-q", "-p", "no:cacheprovider",
         "-k", "the_guard_names_a_new_copy"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=110)

    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]
    assert os.path.exists(target) == existed, "the child session created the checkout's own database"
