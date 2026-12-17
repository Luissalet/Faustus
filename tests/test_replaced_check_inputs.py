"""An existing check whose value was replaced, not added to, is named at the audit."""
import subprocess

import pytest

from src import replaced_check_inputs as rci

READER = """def load(path):
    if path.endswith(".v1"):
        return open_v1(path)
    return open_v2(path)
"""
TESTS = """from app.reader import load


def test_load_reads_a_saved_file():
    doc = load("sample.v1")
    assert doc.pages == 3
"""


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "app" / "reader.py").write_text(READER, encoding="utf-8")
    (tmp_path / "tests" / "test_reader.py").write_text(TESTS, encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
    return tmp_path


def _edit(repo, name, old, new):
    path = repo / name
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def test_the_only_check_of_the_earlier_input_was_replaced(repo):
    _edit(repo, "app/reader.py", '    if path.endswith(".v1"):\n        return open_v1(path)\n', "")
    _edit(repo, "tests/test_reader.py", '"sample.v1"', '"sample.v2"')
    found = rci.replaced_inputs(str(repo))
    assert found == [("tests/test_reader.py", '"sample.v1"', '"sample.v2"')]
    note = rci.audit_addendum(found)
    assert '`"sample.v1"` became `"sample.v2"`' in note and "tests/test_reader.py" in note
    # it asks; it does not side with keeping or with dropping
    assert "whether the request changes it" in note
    assert "Where the request changes it, check that the earlier value is now handled the way the request says" in note
    for order in ("restore", "revert", "must keep", "do not remove", "undo"):
        assert order not in note.lower()


@pytest.mark.parametrize("edit", [
    # a check was only added
    lambda r: _edit(r, "tests/test_reader.py", "    assert doc.pages == 3\n",
                    "    assert doc.pages == 3\n\n\ndef test_load_reads_the_new_format():\n    assert load(\"sample.v2\")\n"),
    # a local name changed, no value did
    lambda r: _edit(r, "tests/test_reader.py", "doc", "document"),
    # both values are exercised
    lambda r: _edit(r, "tests/test_reader.py", '    doc = load("sample.v1")\n',
                    '    doc = load("sample.v2")\n    assert load("sample.v1")\n'),
])
def test_additions_renames_and_both_values_are_silent(repo, edit):
    _edit(repo, "app/reader.py", "return open_v2(path)", "return open_v2(path, strict=True)")
    edit(repo)
    assert rci.replaced_inputs(str(repo)) == []


def test_a_change_to_checks_alone_or_outside_git_is_silent(repo, tmp_path_factory):
    _edit(repo, "tests/test_reader.py", '"sample.v1"', '"sample.v2"')
    assert rci.replaced_inputs(str(repo)) == []            # no implementation moved
    assert rci.replaced_inputs(str(tmp_path_factory.mktemp("plain"))) == []
    assert rci.replaced_inputs("") == [] and rci.audit_addendum([]) == ""


def test_long_values_are_not_echoed(repo):
    _edit(repo, "app/reader.py", "return open_v2(path)", "return open_v2(path, strict=True)")
    _edit(repo, "tests/test_reader.py", '"sample.v1"', '"' + "k" * 60 + '"')
    assert rci.replaced_inputs(str(repo)) == []


def test_keys_of_a_mapping_replaced_one_by_one():
    diff = """diff --git a/pkg/client.py b/pkg/client.py
--- a/pkg/client.py
+++ b/pkg/client.py
@@ -3 +3 @@
-    name = options.get('short', default)
+    name = options.get('long_name', default)
diff --git a/tests/test_client.py b/tests/test_client.py
--- a/tests/test_client.py
+++ b/tests/test_client.py
@@ -10 +10 @@
-            'short': 'value-a',
+            'long_name': 'value-a',
@@ -12 +12 @@
-            'key': 'value-b',
+            'secret_key': 'value-b',
"""
    pairs, other = rci._pairs_in_diff(diff)
    assert other is True
    assert pairs == [("tests/test_client.py", "'short'", "'long_name'"), ("tests/test_client.py", "'key'", "'secret_key'")]
