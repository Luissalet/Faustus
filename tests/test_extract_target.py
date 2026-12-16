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
    assert "do not flatten" in note and "NAME-VERSION" in note
    missing = audit_addendum(f"Extract the source to {tmp_path / 'nope'} please")
    assert "does not exist yet" in missing
    assert audit_addendum("Fix the failing test.") == ""

def test_targets_keep_dots_quotes_and_sentence_bounds():
    assert extraction_targets("Extract archive.tar.gz into /work and build.") == ["/work"]
    assert extraction_targets("Extract source to /work/v2.3.") == ["/work/v2.3"]
    assert extraction_targets("Unzip source into `/opt/build.with.dots` now") == ["/opt/build.with.dots"]
    assert extraction_targets(r"Unpack source into C:\release.v2\build, then run") == [r"C:\release.v2\build"]
    assert extraction_targets("Extract the logs. Then copy the report to /tmp/out.") == []


def test_partial_count_is_marked(tmp_path, monkeypatch):
    import src.extract_target as et
    for i in range(3):
        (tmp_path / f"f{i}").write_text("x")
    monkeypatch.setattr(et, "MAX_WALK", 2)
    assert "at least 3 files" in et.audit_addendum(f"Extract it into {tmp_path} please")