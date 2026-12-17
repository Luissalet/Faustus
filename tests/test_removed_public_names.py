import subprocess

from src.removed_public_names import audit_addendum, removed_public_names


def _repo(tmp_path, files):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"],
        check=True,
    )


BASE = (
    "from app import utils\n\n"
    "EXPORT_FORMATS = utils.get_formats()\n"
    "_cache = {}\n\n"
    "def helper():\n    return 1\n\n"
    "class Message:\n    def level_tag(self):\n        return EXPORT_FORMATS.get(1, '')\n"
)


def test_a_deleted_module_constant_is_reported(tmp_path):
    _repo(tmp_path, {"base.py": BASE})
    (tmp_path / "base.py").write_text(
        BASE.replace("EXPORT_FORMATS = utils.get_formats()\n", "").replace("EXPORT_FORMATS.get", "utils.get_formats().get"),
        encoding="utf-8",
    )
    removed = removed_public_names(str(tmp_path))
    assert removed == [("base.py", "EXPORT_FORMATS")]
    note = audit_addendum(removed)
    assert "`EXPORT_FORMATS` (base.py)" in note


def test_rewritten_or_private_names_are_not_reported(tmp_path):
    _repo(tmp_path, {"base.py": BASE, "ui.js": "export function render() {}\nexport const SIZE = 1\n"})
    changed = (
        BASE.replace("EXPORT_FORMATS = utils.get_formats()", "EXPORT_FORMATS = dict(utils.get_formats())")
        .replace("_cache = {}\n", "")
        .replace("def helper():\n    return 1", "def helper():\n    return 2")
    )
    (tmp_path / "base.py").write_text(changed, encoding="utf-8")
    (tmp_path / "ui.js").write_text("export function render() { return 1 }\n", encoding="utf-8")
    assert removed_public_names(str(tmp_path)) == [("ui.js", "SIZE")]


def test_outside_a_git_work_tree_nothing_is_reported(tmp_path):
    (tmp_path / "a.py").write_text("X = 1\n", encoding="utf-8")
    assert removed_public_names(str(tmp_path)) == []
    assert removed_public_names("") == []
    assert audit_addendum([]) == ""


def test_helpers_removed_from_test_files_are_not_reported(tmp_path):
    (tmp_path / "tests").mkdir()
    _repo(tmp_path, {"tests/base.py": "class temporary_formats:\n    pass\n", "test_x.py": "HELPER = 1\n"})
    (tmp_path / "tests" / "base.py").write_text("", encoding="utf-8")
    (tmp_path / "test_x.py").write_text("", encoding="utf-8")
    assert removed_public_names(str(tmp_path)) == []
