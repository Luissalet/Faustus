import subprocess

from src.example_constants import audit_addendum, example_constant_hits, example_only_numbers

REQUEST = "Write a converter.\nExample output: 12000 units.\nUse the input's units."


def test_example_numbers_exclude_those_stated_elsewhere():
    assert example_only_numbers(REQUEST) == {12000}
    for separator in [". ", "\n", "\n\n"]:
        assert not example_only_numbers("Example output: 12000" + separator + "Use a scale of 12000.")
    assert not example_only_numbers("Always round to the nearest 10000.")


def test_code_overlap_excludes_data_and_omits_line_contents(tmp_path):
    (tmp_path / "convert.js").write_text("const rate = 12000; // private detail\n")
    (tmp_path / "out.json").write_text('{"rate": 12000}')
    (tmp_path / "notes.js").write_text("const count = 64;\n")
    hits = example_constant_hits(str(tmp_path), ["convert.js", "out.json", "notes.js"],
                                 example_only_numbers(REQUEST))
    assert hits == [("convert.js", 1, 12000)]
    note = audit_addendum(hits)
    assert "convert.js:1" in note and "private detail" not in note
    assert audit_addendum([]) == ""


def test_constant_already_in_the_original_file_is_not_named(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    src = tmp_path / "loader.py"
    src.write_text("RATE = 0x2ee0\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "loader.py"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "-m", "init"], check=True)
    src.write_text("RATE = 12000\nCAP = RATE + 16\n")
    assert not example_constant_hits(str(tmp_path), ["loader.py"], example_only_numbers(REQUEST))
