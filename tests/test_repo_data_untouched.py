"""A test run must not touch the checkout's own database or its migration copies.

`tests/conftest.py` takes a metadata-only snapshot of `data/app.db` and of
`backups/pre-migration` when the session starts (`tests/_checkout_guard.py`; the
database is never opened). This test fails when, by the time it runs, a copy has
appeared in that folder or the database file has changed; the same conftest
repeats the comparison when the session ends and fails the run, so a test that
runs after this one is caught too.

If it fails while you were also using the Faustus that runs from this checkout,
that instance writing its own app.db or migrating is the other possible cause.
"""
from tests import _checkout_guard


def test_the_checkout_database_and_its_migration_copies_are_unchanged():
    assert _checkout_guard.changes() == []


def test_the_guard_names_a_new_copy_and_a_changed_database(tmp_path, monkeypatch):
    """The guard itself: without this, a guard that never fires would pass."""
    copies = tmp_path / "backups" / "pre-migration"
    copies.mkdir(parents=True)
    db = tmp_path / "data" / "app.db"
    db.parent.mkdir()
    db.write_bytes(b"one")
    monkeypatch.setattr(_checkout_guard, "COPIES_DIR", str(copies))
    monkeypatch.setattr(_checkout_guard, "DB_FILE", str(db))
    monkeypatch.setattr(_checkout_guard, "_start", None)
    _checkout_guard.start()
    assert _checkout_guard.changes() == []

    (copies / "app.1.pre-migration.db").write_bytes(b"x")
    db.write_bytes(b"two!")
    found = _checkout_guard.changes()
    assert any("1 new file(s)" in line and "app.1.pre-migration.db" in line for line in found)
    assert any("app.db changed" in line for line in found)
