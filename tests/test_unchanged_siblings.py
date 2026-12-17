"""What a request's own search showed beside the lines it replaced, and left unchanged, is asked about at the audit."""
import subprocess

import pytest

from src import unchanged_siblings as us

WRITER = """def connect(settings):
    kwargs = {}
    kwargs['short'] = settings['NAME']
    kwargs['timeout'] = settings.http_timeout
    return driver.connect(**kwargs)
"""
READER = """def command_line(settings):
    name = settings['OPTIONS'].get('short', settings['NAME'])
    session.timeout = policy.idle
    return [name]
"""
OTHER = """from adapters.b import load_config

def start():
    return load_config()
"""
SEARCH = "\n".join([
    "pkg/writer.py:3:    kwargs['short'] = settings['NAME']",
    "pkg/reader.py:2:    name = settings['OPTIONS'].get('short', settings['NAME'])",
])


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "writer.py").write_text(WRITER, encoding="utf-8")
    (tmp_path / "pkg" / "reader.py").write_text(READER, encoding="utf-8")
    (tmp_path / "pkg" / "other.py").write_text(OTHER, encoding="utf-8")
    (tmp_path / "tests" / "test_reader.py").write_text("NAME = settings['OPTIONS'].get('short', settings['NAME'])\n",
                                                        encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _edit(repo, name, old, new):
    path = repo / name
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def _seen(output, tool="grep", command="", shell=False):
    seen = {}
    us.observe(seen, tool, command, output, shell)
    return seen


def test_the_other_place_the_search_showed_is_asked_about(repo):
    _edit(repo, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    own = ["pkg/writer.py"]
    found = us.unchanged_siblings(str(repo), own, own, _seen(SEARCH))
    assert found == [("pkg/reader.py", 2, "pkg/writer.py", 3, "earlier")]
    note = us.audit_addendum(found)
    assert "`pkg/reader.py` line 2 (with `pkg/writer.py` line 3; only what was replaced appears in that statement)" in note
    assert "Settle each pair on its own" in note
    assert "short" not in note and "NAME" not in note                # places, never the pattern or the values
    assert "Does that place share the change, or must it keep its behaviour?" in note
    assert "reading or" in note and "compiling is not a check" in note
    assert "exercise an input that tells the requested behaviour from the previous one" in note
    assert "a check that would also have passed before shows only compatibility" in note
    assert "If the two places have separate contracts, name the evidence for that boundary" in note
    assert "tracing where the values it handles come from and where they go, not by what they are called" in note
    for order in ("change it too", "update it", "must be changed", "apply the same"):
        assert order not in note.lower()
    assert us.audit_addendum([]) == ""


def test_the_same_word_on_two_objects_is_not_a_link(repo):
    _edit(repo, "pkg/writer.py", "kwargs['timeout'] = settings.http_timeout", "kwargs['limit'] = settings.http_timeout")
    search = "pkg/writer.py:4:    kwargs['timeout'] = settings.http_timeout\npkg/reader.py:3:    session.timeout = policy.idle"
    assert us.unchanged_siblings(str(repo), ["pkg/writer.py"], ["pkg/writer.py"], _seen(search)) == []


def test_the_same_function_name_from_two_modules_is_not_a_link(repo):
    (repo / "pkg" / "writer.py").write_text("from adapters.a import load_config\n" + WRITER, encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "import")
    _edit(repo, "pkg/writer.py", "from adapters.a import load_config", "from adapters.a import read_config")
    search = "pkg/writer.py:1:from adapters.a import load_config\npkg/other.py:1:from adapters.b import load_config"
    assert us.unchanged_siblings(str(repo), ["pkg/writer.py"], ["pkg/writer.py"], _seen(search)) == []


def test_silent_when_the_other_place_changed_too_is_a_check_or_was_never_searched(repo):
    _edit(repo, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    own = ["pkg/writer.py"]
    both = ["pkg/writer.py", "pkg/reader.py"]
    assert us.unchanged_siblings(str(repo), both, both, _seen(SEARCH)) == []          # the request touched it
    in_test = SEARCH.replace("pkg/reader.py:2:    name", "tests/test_reader.py:1:NAME")
    assert us.unchanged_siblings(str(repo), own, own, _seen(in_test)) == []           # a check, not a consumer
    assert us.unchanged_siblings(str(repo), own, own, {}) == []                       # nothing was searched
    assert us.unchanged_siblings(str(repo), None, own, _seen(SEARCH)) == []           # not known to be this request's
    assert us.unchanged_siblings("", own, own, _seen(SEARCH)) == []


def test_a_line_that_was_only_deleted_or_not_shown_by_the_search_anchors_nothing(repo):
    _edit(repo, "pkg/writer.py", "    kwargs['short'] = settings['NAME']\n", "")
    own = ["pkg/writer.py"]
    assert us.unchanged_siblings(str(repo), own, own, _seen(SEARCH)) == []            # nothing replaced it
    _git(repo, "checkout", "-q", "--", "pkg/writer.py")
    _edit(repo, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    only_reader = SEARCH.splitlines()[1]
    assert us.unchanged_siblings(str(repo), own, own, _seen(only_reader)) == []       # the changed line was not a hit


def test_only_searches_are_kept_and_paths_are_made_relative():
    root = "/work/project"
    rel = lambda p: p[len(root) + 1:] if p.startswith(root + "/") else p
    seen = {}
    us.observe(seen, "grep", "", f"{root}/pkg/a.py:7:    x = cfg['k']\n", False, rel)
    us.observe(seen, "bash", "cd pkg && grep -rn \"cfg\\['k'\\]\" . | head", "./b.py:3:    y = cfg['k']\n", True, rel)
    us.observe(seen, "bash", "cat notes.txt", "pkg/c.py:1:not a search\n", True, rel)
    us.observe(seen, "read_file", "", "pkg/d.py:1:not a search\n", False, rel)
    assert seen == {"pkg/a.py": {"x = cfg['k']": 7}, "b.py": {"y = cfg['k']": 3}}


def test_the_ledger_keeps_a_shell_search_given_as_plain_text(tmp_path):
    from src.agent_harness import TurnLedger
    ledger = TurnLedger(workspace=str(tmp_path), user_text="Rename the option.")
    out = "pkg/writer.py:3:    kwargs['short'] = settings['NAME']\n"
    ledger.record("bash", "sed -n 1,5p pkg/writer.py; grep -rn \"'short'\" pkg/ | head -40", {"output": out, "exit_code": 0}, 1)
    assert ledger.search_lines == {"pkg/writer.py": {"kwargs['short'] = settings['NAME']": 3}}


def test_the_question_comes_with_the_edit_itself_once_per_place(repo):
    import src.agent_loop as al
    from src import run_footprint

    class Ledger:
        def __init__(self):
            self.search_lines = _seen(SEARCH)
            self.notes = []
    run_footprint.remember("sib-edit", str(repo))
    _edit(repo, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    ledger = Ledger()
    event = {"ok": True, "kind": "mutation", "paths": ["pkg/writer.py"]}
    note = al._sibling_edit_note(ledger, event, str(repo), "sib-edit")
    assert "`pkg/reader.py` line 2" in note and "tied to the line this edit replaced" in note
    assert "short" not in note and "exercise an input that tells the requested behaviour from the previous one" in note
    assert al._sibling_edit_note(ledger, event, str(repo), "sib-edit") == ""                # once per place
    fresh = Ledger()
    assert al._sibling_edit_note(fresh, dict(event, ok=False), str(repo), "sib-edit") == ""
    assert al._sibling_edit_note(fresh, dict(event, paths=["pkg/other.py"]), str(repo), "sib-edit") == ""
    assert al._sibling_edit_note(fresh, event, str(repo), "sib-unknown") == ""               # start not known


def test_each_pair_is_reported_once_and_a_later_edit_still_shows_its_own(repo):
    reader = (repo / "pkg" / "reader.py").read_text(encoding="utf-8")
    (repo / "pkg" / "reader.py").write_text(
        reader.replace("    return [name]", "    zone = settings['OPTIONS'].get('area', settings['ZONE'])\n    return [name, zone]"),
        encoding="utf-8")
    writer = (repo / "pkg" / "writer.py").read_text(encoding="utf-8")
    (repo / "pkg" / "writer.py").write_text(
        writer.replace("    return driver", "    kwargs['area'] = settings['ZONE']\n    return driver"), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "second option")
    search = SEARCH + "\n" + "\n".join([
        "pkg/writer.py:5:    kwargs['area'] = settings['ZONE']",
        "pkg/reader.py:4:    zone = settings['OPTIONS'].get('area', settings['ZONE'])",
    ])
    own = ["pkg/writer.py"]
    _edit(repo, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    first = us.unchanged_siblings(str(repo), own, own, _seen(search))
    assert first == [("pkg/reader.py", 2, "pkg/writer.py", 3, "earlier")]
    marks = [us.mark(pair) for pair in first]
    _edit(repo, "pkg/writer.py", "kwargs['area']", "kwargs['region']")
    second = us.unchanged_siblings(str(repo), own, own, _seen(search), shown=marks)
    assert second == [("pkg/reader.py", 4, "pkg/writer.py", 5, "earlier")]  # the new pair, not the one already shown


def test_a_printed_path_outside_the_workspace_is_never_read(repo, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.py"
    outside.write_text("name = settings['OPTIONS'].get('short', settings['NAME'])\n", encoding="utf-8")
    _edit(repo, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    escaping = "../" * 12 + str(outside).replace("\\", "/").lstrip("/").split(":", 1)[-1].lstrip("/")
    search = "\n".join([
        "pkg/writer.py:3:    kwargs['short'] = settings['NAME']",
        f"{escaping}:1:name = settings['OPTIONS'].get('short', settings['NAME'])",
    ])
    assert us.unchanged_siblings(str(repo), ["pkg/writer.py"], ["pkg/writer.py"], _seen(search)) == []


def test_each_pair_says_what_the_unchanged_line_already_reads(repo):
    # One reader already accepts the new name next to the earlier one; the other knows only the earlier one.
    reader = (repo / "pkg" / "reader.py").read_text(encoding="utf-8")
    (repo / "pkg" / "reader.py").write_text(
        reader.replace("    return [name]",
                       "    zone = settings['OPTIONS'].get('region', settings['OPTIONS'].get('area', settings['ZONE']))\n"
                       "    return [name, zone]"), encoding="utf-8")
    writer = (repo / "pkg" / "writer.py").read_text(encoding="utf-8")
    (repo / "pkg" / "writer.py").write_text(
        writer.replace("    return driver", "    kwargs['area'] = settings['ZONE']\n    return driver"), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "second option")
    search = SEARCH + "\n" + "\n".join([
        "pkg/writer.py:5:    kwargs['area'] = settings['ZONE']",
        "pkg/reader.py:4:    zone = settings['OPTIONS'].get('region', settings['OPTIONS'].get('area', settings['ZONE']))",
    ])
    _edit(repo, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    _edit(repo, "pkg/writer.py", "kwargs['area']", "kwargs['region']")
    own = ["pkg/writer.py"]
    found = us.unchanged_siblings(str(repo), own, own, _seen(search))
    assert found == [("pkg/reader.py", 2, "pkg/writer.py", 3, "earlier"), ("pkg/reader.py", 4, "pkg/writer.py", 5, "new")]
    note = us.audit_addendum(found)
    assert "line 2 (with `pkg/writer.py` line 3; only what was replaced appears in that statement)" in note
    assert "line 4 (with `pkg/writer.py` line 5; what the replacement brought already appears in that statement)" in note
    assert len({us.mark(pair) for pair in found}) == 2


def test_a_statement_wrapped_over_several_lines_is_read_whole_and_alone(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "writer.py").write_text(WRITER, encoding="utf-8")
    reader = (
        "def command_line(settings):\n"
        "    wrapped = settings['OPTIONS'].get(\n"
        "        'long_name',\n"
        "        settings['OPTIONS'].get('short', settings['NAME']),\n"
        "    )\n"
        "    one_line = settings['OPTIONS'].get('long_name', settings['OPTIONS'].get('short', settings['NAME']))\n"
        "    apart = settings['OPTIONS'].get('short', settings['NAME'])\n"
        "    return [wrapped, one_line, apart]\n"
    )
    (tmp_path / "pkg" / "reader.py").write_text(reader, encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _edit(tmp_path, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    search = "\n".join([
        "pkg/writer.py:3:    kwargs['short'] = settings['NAME']",
        "pkg/reader.py:4:        settings['OPTIONS'].get('short', settings['NAME']),",
        "pkg/reader.py:6:    one_line = settings['OPTIONS'].get('long_name', settings['OPTIONS'].get('short', settings['NAME']))",
        "pkg/reader.py:7:    apart = settings['OPTIONS'].get('short', settings['NAME'])",
    ])
    own = ["pkg/writer.py"]
    found = us.unchanged_siblings(str(tmp_path), own, own, _seen(search))
    status = {line: state for _path, line, _origin, _at, state in found}
    # the wrapped lookup already takes the new name, exactly like the one written on one line;
    # the statement after them knows only the earlier one, and its neighbours do not change that
    assert status == {4: "new", 6: "new", 7: "earlier"}


def test_a_comment_or_a_neighbour_on_the_line_is_not_what_the_statement_carries(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "writer.py").write_text(WRITER, encoding="utf-8")
    reader = (
        "def command_line(settings):\n"
        "    noted = settings['OPTIONS'].get('short', settings['NAME'])  # later: 'long_name'\n"
        "    other = settings['OPTIONS'].get('short', settings['NAME']); extra = 'long_name'\n"
        "    return [noted, other, extra]\n"
    )
    (tmp_path / "pkg" / "reader.py").write_text(reader, encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _edit(tmp_path, "pkg/writer.py", "kwargs['short']", "kwargs['long_name']")
    search = "\n".join([
        "pkg/writer.py:3:    kwargs['short'] = settings['NAME']",
        "pkg/reader.py:2:    noted = settings['OPTIONS'].get('short', settings['NAME'])  # later: 'long_name'",
        "pkg/reader.py:3:    other = settings['OPTIONS'].get('short', settings['NAME']); extra = 'long_name'",
    ])
    own = ["pkg/writer.py"]
    found = us.unchanged_siblings(str(tmp_path), own, own, _seen(search))
    # the comment is not the statement; with two statements on a line, which one holds it is not told
    assert {line: state for _p, line, _o, _a, state in found} == {2: "earlier", 3: "unknown"}
    assert "could not be determined" in us.audit_addendum(found)
