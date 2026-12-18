"""An import of an unchanged place found among the project's tests is named beside it, as a pointer and nothing more."""
import subprocess

import pytest

from src import unchanged_siblings as us

READER = "def command_line(settings):\n    return [settings['OPTIONS'].get('short', settings['NAME'])]\n"
WRITER = "def connect(settings):\n    kwargs = {}\n    kwargs['short'] = settings['NAME']\n    return kwargs\n"
PLACE = "lib/shop/reader.py"
PAIR = (PLACE, 2, "lib/shop/writer.py", 3, "earlier")


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _project(root, tests, extra=None):
    """A tracked project with the unchanged place at lib/shop/reader.py and the given test files."""
    _write(root, {"lib/shop/__init__.py": "", PLACE: READER, "lib/shop/writer.py": WRITER, **(extra or {}), **tests})
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return str(root)


@pytest.mark.parametrize("statement", [
    "from shop import reader",
    "from shop import reader as r",                      # whatever it is bound to
    "from shop.reader import command_line",
    "from shop.reader import command_line as run",
    "import shop.reader",
    "import shop.reader as r",
    "from lib.shop import reader",                       # by the whole path from the project
    "import os, shop.reader",
    "try:\n    from shop import reader\nexcept ImportError:\n    reader = None",
    "def helper():\n    from shop.reader import command_line\n    return command_line",
])
def test_an_import_that_leads_to_the_file_is_shown_with_its_line(tmp_path, statement):
    root = _project(tmp_path, {"tests/test_orders.py": "import os\n\n" + statement + "\n"})
    links = us.test_links(root, [PAIR])
    line = 3 + statement.split("\n").index(next(l for l in statement.split("\n") if "shop" in l))
    assert links == {PLACE: ("tests/test_orders.py", line)}


def test_a_relative_import_is_resolved_from_where_the_test_is(tmp_path):
    root = _project(tmp_path, {
        "lib/shop/tests/__init__.py": "",
        "lib/shop/tests/test_near.py": "from ..reader import command_line\n",
    })
    assert us.test_links(root, [PAIR]) == {PLACE: ("lib/shop/tests/test_near.py", 1)}
    other = tmp_path / "second"
    root = _project(other, {"lib/shop/tests/test_near.py": "from .. import reader\n"})
    assert us.test_links(root, [PAIR]) == {PLACE: ("lib/shop/tests/test_near.py", 1)}
    third = tmp_path / "third"
    root = _project(third, {
        "lib/shop/tests/test_near.py": "from . import reader\nfrom ...shop2 import reader as other\nfrom ..... import reader\n",
        "tests/test_far.py": "from .reader import command_line\n",        # a reader beside that test, not this one
        # climbing out of every folder of the project names nothing under it, whatever follows the dots
        "tests/test_consumer.py": "from ..lib.shop import reader\nfrom ..lib.shop.reader import command_line\n",
        "lib/test_up.py": "from ..lib.shop import reader\n",
        "test_top.py": "from .lib.shop import reader\nfrom . import lib\n",
    })
    assert us.test_links(root, [PAIR]) == {}
    assert us._imports(us.ast.parse("from ..pkg.support import logging\n"), ["tests"]) == []
    assert us._imports(us.ast.parse("from ..support import logging\n"), ["pkg", "tests"]) == [
        ("pkg.support", 1, True), ("pkg.support.logging", 1, True)]


def test_two_modules_of_the_same_name_are_told_apart_by_their_path(tmp_path):
    root = _project(tmp_path, {
        "tests/test_a.py": "from shop import reader\nimport shop.reader\nfrom shop.reader import command_line\n",
        "tests/test_b.py": "from other.shop import reader\nimport reader\n",
    }, extra={"other/shop/__init__.py": "", "other/shop/reader.py": READER, "tools/reader.py": READER})
    # `shop.reader` could be either package's module and `reader` any of three: neither name is used
    assert us.test_links(root, [PAIR]) == {}
    assert us._import_names(PLACE, ["lib/shop/reader.py", "other/shop/reader.py", "tools/reader.py"]) == ["lib.shop.reader"]
    # the name that leads to one file only still shows the import, and only for that file
    _write(tmp_path, {"tests/test_c.py": "from lib.shop import reader\n"})
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "more")
    assert us.test_links(root, [PAIR]) == {PLACE: ("tests/test_c.py", 1)}
    theirs = ("other/shop/reader.py", 2, "lib/shop/writer.py", 3, "earlier")
    assert us.test_links(root, [theirs]) == {"other/shop/reader.py": ("tests/test_b.py", 1)}


def test_a_package_and_a_module_answering_to_the_same_name_are_not_told_apart(tmp_path):
    root = _project(tmp_path, {"tests/test_a.py": "from shop import reader\n"},
                    extra={"vendor/shop/reader/__init__.py": ""})
    assert us.test_links(root, [PAIR]) == {}
    package = ("lib/shop/__init__.py", 1, "lib/shop/writer.py", 3, "earlier")
    second = tmp_path / "second"
    root = _project(second, {"tests/test_a.py": "import shop\n", "tests/test_b.py": "import shop.reader\n",
                             "tests/test_c.py": "import os\nimport lib.shop as shop\n"})
    assert us.test_links(root, [package]) == {"lib/shop/__init__.py": ("tests/test_c.py", 2)}    # the package itself, by its path


def test_one_bare_word_counts_only_for_a_file_at_the_top_of_the_project(tmp_path):
    """`import reader` may be an installed package of that name as well as
    `lib/shop/reader.py`: nothing here can see what is installed."""
    root = _project(tmp_path, {"tests/test_a.py": "import reader\nfrom reader import command_line\nimport shop\n"},
                    extra={"settings.py": "NAME = 'x'\n", "tests/test_top.py": "import os\nimport settings\n"})
    assert us.test_links(root, [PAIR]) == {}
    assert us._import_names(PLACE, ["lib/shop/reader.py"]) == ["lib.shop.reader", "shop.reader"]
    top = ("settings.py", 1, "lib/shop/writer.py", 3, "earlier")
    assert us.test_links(root, [top]) == {"settings.py": ("tests/test_top.py", 2)}
    assert us._import_names("lib/my-tools/reader.py", ["lib/my-tools/reader.py"]) == []        # not a path a dotted name can spell


def test_text_that_only_mentions_the_import_is_not_one(tmp_path):
    mentions = (
        '"""Run with: from shop import reader"""\n'
        "# from shop import reader\n"
        "import importlib\n"
        "HOW = 'import shop.reader'\n"
        "module = importlib.import_module('shop.reader')\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from shop.reader import command_line\n"
        "import typing\n"
        "if typing.TYPE_CHECKING:\n"
        "    import shop.reader\n"
        "def test_reader():\n"
        "    shop = object()\n"
        "    assert shop.reader\n"
    )
    root = _project(tmp_path, {"tests/test_mentions.py": mentions})
    assert us.test_links(root, [PAIR]) == {}
    second = tmp_path / "second"
    kept = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import os\nelse:\n    from shop import reader\n"
    root = _project(second, {"tests/test_else.py": kept})
    assert us.test_links(root, [PAIR]) == {PLACE: ("tests/test_else.py", 5)}       # the branch that runs


@pytest.mark.parametrize("source, line", [
    # the flag negated: its body runs, its else is for types
    ("from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    from shop import reader\nelse:\n    import os\n", 3),
    ("from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    import os\nelse:\n    from shop import reader\n", None),
    # the flag under another name
    ("from typing import TYPE_CHECKING as TC\nif TC:\n    from shop.reader import command_line\n", None),
    ("from typing import TYPE_CHECKING as TC\nif not TC:\n    import shop.reader\n", 3),
    ("from typing_extensions import TYPE_CHECKING as TC\nif TC:\n    import os\nelse:\n    import shop.reader\n", 5),
    ("import typing as t\nif not t.TYPE_CHECKING:\n    import os\nelse:\n    import shop.reader\n", None),
    # a name that only looks like an alias of it is an ordinary condition
    ("from settings import FAST as TC\nif TC:\n    from shop import reader\n", 3),
    # the flag mixed with anything else decides nothing: the statement is there, and is shown as found
    ("import sys\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING or sys.flags.dev_mode:\n    from shop import reader\n", 4),
    ("import sys\nfrom typing import TYPE_CHECKING\nif sys.version_info >= (3, 9) and not TYPE_CHECKING:\n    import os\nelse:\n    from shop import reader\n", 6),
    # nested: an ordinary branch inside the branch that runs
    ("from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    try:\n        from shop import reader\n    except ImportError:\n        reader = None\n", 4),
])
def test_the_type_checking_flag_is_read_only_where_it_decides(tmp_path, source, line):
    root = _project(tmp_path, {"tests/test_flag.py": source})
    assert us.test_links(root, [PAIR]) == ({PLACE: ("tests/test_flag.py", line)} if line else {})


def test_a_file_named_as_a_test_goes_before_a_helper_kept_among_the_tests(tmp_path):
    root = _project(tmp_path, {
        "lib/shop/tests/helper.py": "from shop import reader\n",          # nearest, and not a test
        "lib/shop/conftest.py": "from shop import reader\n",
        "tests/conftest.py": "from shop import reader\n",
        "tests/far/away/test_orders_flow.py": "import os\nfrom shop import reader\n",
        "tests/far/away/checks_test.py": "import os\nimport sys\nfrom shop import reader\n",
    })
    assert us.test_links(root, [PAIR]) == {PLACE: ("tests/far/away/checks_test.py", 3)}     # either naming of a test; the shorter path first
    assert us.test_links(root, [PAIR], modified_paths=["tests/far/away/checks_test.py"]) == {
        PLACE: ("tests/far/away/test_orders_flow.py", 2)}
    second = tmp_path / "second"
    root = _project(second, {"tests/conftest.py": "import os\nfrom shop import reader\n", "tests/test_other.py": "import os\n"})
    assert us.test_links(root, [PAIR]) == {PLACE: ("tests/conftest.py", 2)}                  # shown as what it is: a file among the tests


@pytest.mark.parametrize("filename", ["test_reader.py", "reader_test.py", "test_reader_streams.py",
                                      "async_reader_test.py"])
def test_module_name_beats_an_incidental_import_with_one_read_left(tmp_path, monkeypatch, filename):
    suite = "tests/flows/" + filename
    root = _project(tmp_path, {
        "lib/shop/test_debt.py": "def helper():\n    from shop import reader\n",
        "lib/shop/test_breaders.py": "from shop import reader\n",
        suite: "from shop import reader\n\ndef test_read():\n    pass\n",
    })
    monkeypatch.setattr(us, "MAX_TESTS_READ", 1)
    assert us.test_links(root, [PAIR]) == {PLACE: (suite, 1)}


def test_name_helps_find_an_import_but_never_supplies_one(tmp_path):
    root = _project(tmp_path, {
        "tests/test_reader.py": "from other import reader\n",
        "lib/shop/test_reader_errors.py": "from . import reader\n",
        "tests/test_reader_errors.py": "import shop.reader\n",
    })
    assert us.test_links(root, [PAIR]) == {PLACE: ("lib/shop/test_reader_errors.py", 1)}
    assert us.test_links(root, [PAIR], modified_paths=["lib/shop/test_reader_errors.py"]) == {
        PLACE: ("tests/test_reader_errors.py", 1)}


def test_each_module_gets_its_own_test_when_one_imports_both(tmp_path):
    writer = "lib/shop/writer.py"
    other = (writer, 3, "lib/shop/transport.py", 4, "earlier")
    root = _project(tmp_path, {
        "lib/shop/test_reader.py": "from shop import reader, writer\n",
        "tests/test_writer.py": "import shop.writer\n",
    })
    for pairs in ([PAIR, other], [other, PAIR]):
        assert us.test_links(root, pairs) == {
            PLACE: ("lib/shop/test_reader.py", 1), writer: ("tests/test_writer.py", 1)}


def test_switching_files_never_attaches_inputs_of_the_previous_file(tmp_path, monkeypatch):
    writer = "lib/shop/writer.py"
    other = (writer, 3, "lib/shop/transport.py", 4, "earlier")
    found = us._Findings()
    found.extend([PAIR, other])
    found.lookups[other] = ("connect", (), "short", "expanded")
    root = _project(tmp_path, {
        "lib/shop/test_reader.py": "from shop import reader, writer\ndef test_old():\n    writer.connect({'short': 1})\n",
        "tests/test_writer.py": "import shop.writer\ndef test_new():\n    shop.writer.connect({'expanded': 2})\n",
    })
    with monkeypatch.context() as cap:
        cap.setattr(us, "MAX_TESTS_READ", 1)
        first = us.test_links(root, found)
        assert first[writer][0] == "lib/shop/test_reader.py" and "earlier key at line 3" in first.inputs[other]
    best = us.test_links(root, found)
    assert best[writer][0] == "tests/test_writer.py" and "replacement key at line 3" in best.inputs[other]
    assert "earlier key at line" not in best.inputs[other]

    # Expire after the better import is found, just before checking its inputs.
    clock = [0.0]
    original = us._imports

    def imports(tree, dirs):
        if dirs == ["tests"]:
            clock[0] = 10.0
        return original(tree, dirs)

    monkeypatch.setattr(us, "_imports", imports)
    monkeypatch.setattr(us.time, "monotonic", lambda: clock[0])
    expired = us.test_links(root, found)
    assert expired[writer] == best[writer] and other not in expired.inputs


def test_exact_name_precedes_a_qualified_name_but_the_latter_is_a_fallback(tmp_path, monkeypatch):
    root = _project(tmp_path, {
        "lib/shop/test_reader_options.py": "from . import reader\n",
        "tests/test_reader.py": "from shop import reader\n",
    })
    monkeypatch.setattr(us, "MAX_TESTS_READ", 1)
    assert us.test_links(root, [PAIR]) == {PLACE: ("tests/test_reader.py", 1)}
    assert us.test_links(root, [PAIR], modified_paths=["tests/test_reader.py"]) == {
        PLACE: ("lib/shop/test_reader_options.py", 1)}


def test_only_a_test_the_project_tracks_and_the_request_left_alone_counts(tmp_path):
    root = _project(tmp_path, {"tests/test_tracked.py": "from shop import reader\n", "lib/shop/helpers.py": "from shop import reader\n"})
    _write(tmp_path, {"tests/test_written_now.py": "from shop import reader\n"})                  # not tracked
    assert us.test_links(root, [PAIR]) == {PLACE: ("tests/test_tracked.py", 1)}                    # not helpers.py: not a test
    assert us.test_links(root, [PAIR], modified_paths=["tests/test_tracked.py"]) == {}
    assert us.test_links(root, [PAIR], modified_paths=["tests\\test_tracked.py"]) == {}


def test_nothing_is_said_when_nothing_is_shown(tmp_path):
    root = _project(tmp_path, {"tests/test_other.py": "from shop import writer\nimport shop\n",
                               "tests/test_broken.py": "from shop import reader\ndef broken(:\n"})
    assert us.test_links(root, [PAIR]) == {}
    assert us.test_links(root, []) == {} and us.test_links("", [PAIR]) == {}
    assert us.test_links(root, [("web/app.ts", 2, "web/api.ts", 3, "earlier")]) == {}      # not a language read here
    assert us.test_links(str(tmp_path / "missing"), [PAIR]) == {}
    plain = tmp_path / "plain"
    _write(plain, {PLACE: READER, "tests/test_a.py": "from lib.shop import reader\n"})       # no repository: nothing is tracked
    assert us.test_links(str(plain), [PAIR]) == {}
    for note in (us.audit_addendum([PAIR], {}), us.edit_note([PAIR], {}), us.edit_note([PAIR], {"lib/shop/other.py": ("tests/t.py", 1)})):
        assert "import statement" not in note and "among the tests" not in note and "among the project's tests" not in note
    assert us.audit_addendum([PAIR], {}) == us.audit_addendum([PAIR]) and us.edit_note([PAIR], None) == us.edit_note([PAIR])


def test_the_look_is_bounded_and_nothing_is_imported_or_run(tmp_path, monkeypatch):
    side_effect = tmp_path / "ran.txt"
    loud = f"open({str(side_effect)!r}, 'w').write('ran')\nfrom shop import reader\n"
    root = _project(tmp_path, {
        "tests/test_loud.py": loud,
        "lib/shop/test_reader.py": "from shop.reader import command_line\n",
        "tests/deep/more/test_big.py": "from shop import reader\n" + "# padding\n" * 4000,
    })
    assert us.test_links(root, [PAIR]) == {PLACE: ("lib/shop/test_reader.py", 1)}     # the nearest one, named after the module
    assert not side_effect.exists()                                                  # read, never imported or run
    monkeypatch.setattr(us, "MAX_TESTS_READ", 1)
    assert us.test_links(root, [("lib/shop/writer.py", 3, PLACE, 2, "earlier")]) == {}   # one file read, no import of it there
    monkeypatch.setattr(us, "MAX_TESTS_READ", 300)
    assert us.test_links(root, [PAIR], timeout=0.0) in ({}, {PLACE: ("lib/shop/test_reader.py", 1)})   # at most the first file
    monkeypatch.setattr(us.time, "monotonic", iter([0.0] + [10.0] * 50).__next__)
    assert us.test_links(root, [PAIR]) == {}                                         # out of time before any file
    monkeypatch.undo()
    monkeypatch.setattr(us, "MAX_TEST_BYTES", 200)
    _git(tmp_path, "rm", "-q", "--cached", "lib/shop/test_reader.py", "tests/test_loud.py")
    assert us.test_links(root, [PAIR]) == {}                                         # the only one left is not read whole
    monkeypatch.undo()
    assert us.test_links(root, [PAIR]) == {PLACE: ("tests/deep/more/test_big.py", 1)}
    monkeypatch.setattr(us, "MAX_LISTED", 3)
    assert us.test_links(root, [PAIR]) == {}                                         # too many files to tell modules apart cheaply


def test_the_pointer_goes_in_the_note_that_was_being_given_and_orders_nothing(tmp_path):
    root = _project(tmp_path, {"tests/test_orders.py": "import os\nfrom shop import reader\n"})
    links = us.test_links(root, [PAIR])
    for note in (us.audit_addendum([PAIR], links), us.edit_note([PAIR], links)):
        assert ("`lib/shop/reader.py` line 2 (with `lib/shop/writer.py` line 3; only what was replaced appears in that "
                "statement; an import statement naming this module was found among the project's tests, in "
                "`tests/test_orders.py` line 2)") in note
        assert "An import statement found among the tests is somewhere to look for what is expected of that place." in note
        assert "It was read from the file's text, not run: it does not show that the place is exercised, that this behaviour is covered, or that anything there must change." in note
        for claim in ("imports this module", "is tested", "covers", "the test for"):
            assert claim not in note, claim                                                          # found, not resolved or run
        assert "Does that place share the change, or must it keep its behaviour?" in note          # the same question as before
        for order in ("change it too", "update it", "apply the same", "run this test", "you must", "fix"):
            assert order not in note.lower(), order
        assert "command_line" not in note and "short" not in note                                   # places, never contents
    assert us.audit_addendum([], links) == "" and us.edit_note([], links) == ""                     # never a note of its own


def test_the_edit_note_carries_it_and_still_comes_once(tmp_path):
    import src.agent_loop as al
    from src import run_footprint

    root = _project(tmp_path, {"tests/test_orders.py": "from shop.reader import command_line\n"})

    class Ledger:
        def __init__(self):
            self.search_lines = {}
            us.observe(self.search_lines, "grep", "", "\n".join([
                "lib/shop/writer.py:3:    kwargs['short'] = settings['NAME']",
                "lib/shop/reader.py:2:    return [settings['OPTIONS'].get('short', settings['NAME'])]"]), False)
            self.notes = []

    run_footprint.remember("sib-link", root)
    path = tmp_path / "lib/shop/writer.py"
    path.write_text(path.read_text(encoding="utf-8").replace("kwargs['short']", "kwargs['long_name']"), encoding="utf-8")
    ledger = Ledger()
    event = {"ok": True, "kind": "mutation", "paths": ["lib/shop/writer.py"]}
    note = al._sibling_edit_note(ledger, event, root, "sib-link")
    assert "`lib/shop/reader.py` line 2" in note and "among the project's tests, in `tests/test_orders.py` line 1" in note
    assert al._sibling_edit_note(ledger, event, root, "sib-link") == ""                 # once per place, with or without a test
