import pytest

from src.extract_target import audit_addendum, extraction_targets


@pytest.mark.parametrize("request_text", [
    "Install the binary to /usr/bin.", "Do not extract into /private.",
    "Extract the logs. Then copy the report to /tmp/out.",
])
def test_unrelated_or_negative_phrases_do_not_trigger(request_text):
    assert extraction_targets(request_text) == []


def test_targets_keep_dots_and_quotes():
    assert extraction_targets("Extract archive.tar.gz into /work and build.") == ["/work"]
    assert extraction_targets("Extract source to /work/v2.3.") == ["/work/v2.3"]
    assert extraction_targets("Unzip source into `/opt/build.with.dots` now") == ["/opt/build.with.dots"]
    assert extraction_targets(r"Unpack source into C:\release.v2\build, then run") == [r"C:\release.v2\build"]


@pytest.mark.parametrize("layout", ["strip the top directory", "keep all directories", "select only the index"])
def test_observe_destination_without_imposing_layout(tmp_path, layout):
    target = tmp_path / "public"
    target.mkdir()
    (target / "index.html").write_text("welcome")
    (target / "css").mkdir()
    note = audit_addendum(f"Extract the website to `public` and {layout}.", str(tmp_path))
    assert "index.html" in note and "css'/" in note
    assert "do not flatten" not in note


def test_missing_outside_and_bounded_listings(tmp_path, monkeypatch):
    (tmp_path / "work").mkdir()
    for i in range(3):
        (tmp_path / "work" / f"item{i}").write_text("x")
    monkeypatch.setattr("src.extract_target.MAX_LISTED", 2)
    assert "..." in audit_addendum("Extract it into `work`.", str(tmp_path))
    assert "not found" in audit_addendum("Descomprime en `new`.", str(tmp_path))
    assert not audit_addendum("Extract it into `../`.", str(tmp_path))
