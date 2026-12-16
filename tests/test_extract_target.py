from src.extract_target import audit_addendum, extraction_targets

REQUEST = ("Build pMARS from source with no X server. Since koth.org is unreliable, get the source from Debian "
           "packages instead. Extract the source to `/app` and build without X11 support. Install the binary to "
           "`/usr/local/bin/pmars`.")


def test_targets_come_from_extract_phrases_only():
    assert extraction_targets(REQUEST) == ["/app"]
    assert extraction_targets("Unpack the archive into /srv/data/ and run it.") == ["/srv/data"]
    assert extraction_targets("Install the binary to /usr/local/bin/pmars.") == []


def test_addendum_lists_what_the_folder_holds(tmp_path):
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "pmars").write_text("x")
    (tmp_path / "pmars_0.9.4.orig.tar.gz").write_text("x")
    note = audit_addendum(f"Extract the source to {tmp_path} and build it.")
    assert note.startswith("\n9.") and "build/" in note and "pmars_0.9.4.orig.tar.gz" in note
    assert "(2 files in total)" in note and "complete extracted tree" in note
    missing = audit_addendum(f"Extract the source to {tmp_path / 'nope'} please")
    assert "does not exist yet" in missing
    assert audit_addendum("Fix the failing test.") == ""