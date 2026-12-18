"""A history joined by merges comes back cut where an older line was merged in: the gaps are closed, or said."""
import asyncio
import os
import tempfile
import time

import pytest

from src import origin_notes, origin_reader as reader, origin_session as sessions, project_origin
from src.agent_tools import origin_tools
from test_origin_reader import Local, _commit, _git

GAP = "only part of the history published since could be fetched"


def _build(tmp_path, side=True):
    """published, on main: old -> base -> fix -> merge of `stale` -> (merge of `side`) -> late.
    `stale` hangs from old and is dated before it: a line older than anything the workspace has, merged late.
    `side` hangs from old too and is recent, so old stays joined to the head whatever is cut.
    workspace: the published base with one local commit on top and no remote."""
    pub = tmp_path / "published"
    pub.mkdir()
    _git(pub, "init", "-q", "-b", "main")
    ids = {}
    ids["old"] = _commit(pub, {"app/core.py": "def read(o):\n    return o.get('a')\n", "README": "x\n"}, "start", "2023-06-01T12:00:00+00:00")
    ids["base"] = _commit(pub, {"app/side.py": "def side():\n    return 1\n"}, "add side", "2024-01-10T12:00:00+00:00")
    ids["fix"] = _commit(pub, {"app/core.py": "def read(o):\n    return o.get('b', o.get('a'))\n", "app/more.py": "M = 1\n"},
                         "read b before a", "2024-02-01T12:00:00+00:00")
    _git(pub, "checkout", "-q", "-b", "stale", ids["old"])
    ids["stale"] = _commit(pub, {"app/stale.py": "S = 1\n"}, "stale work", "2023-05-01T12:00:00+00:00")
    _git(pub, "checkout", "-q", "main")
    _git(pub, "merge", "-q", "--no-ff", "-m", "merge stale", "stale", date="2024-02-10T12:00:00+00:00")
    ids["cut"] = _git(pub, "rev-parse", "HEAD")
    if side:
        _git(pub, "checkout", "-q", "-b", "side", ids["old"])
        ids["side"] = _commit(pub, {"app/extra.py": "E = 1\n"}, "side work", "2024-02-20T12:00:00+00:00")
        _git(pub, "checkout", "-q", "main")
        _git(pub, "merge", "-q", "--no-ff", "-m", "merge side", "side", date="2024-02-25T12:00:00+00:00")
    ids["late"] = _commit(pub, {"app/core.py": "def read(o):\n    return o.get('b', o.get('a'))\n\nLATE = True\n"},
                          "mark late", "2024-03-01T12:00:00+00:00")
    _git(pub, "config", "uploadpack.allowFilter", "true")
    _git(pub, "config", "uploadpack.allowAnySHA1InWant", "true")
    ws = tmp_path / "workspace"
    _git(tmp_path, "clone", "-q", str(pub), str(ws))
    _git(ws, "reset", "-q", "--hard", ids["base"])
    _git(ws, "remote", "remove", "origin")
    ids["local"] = _commit(ws, {"private_notes.txt": "p\n"}, "local work", "2024-04-01T12:00:00+00:00")
    url = "file:///" + str(pub).replace("\\", "/").lstrip("/")
    return {"pub": pub, "ws": ws, "ids": ids, "url": url, "store": tmp_path / "store", "tmp": tmp_path}


@pytest.fixture
def merged(tmp_path):
    return _build(tmp_path)


def _open(world, **kw):
    kw.setdefault("transport", Local(world["url"]))
    return reader.open_origin(world["url"], str(world["ws"]), str(world["store"]), **kw)


def _listed(origin, path="app/core.py"):
    return [c["id"] for c in reader.later_changes(origin, [path])["changes"]]


def _at_the_second_request(monkeypatch, then):
    """Run `then` just before the second request to the origin is made; the request itself is the real one."""
    real, seen = reader.Origin._git, []

    def watched(self, args, *, network=False, binary=False, config=()):
        if network:
            seen.append(list(args))
            if len(seen) == 2:
                then(self)
        return real(self, args, network=network, binary=binary, config=config)
    monkeypatch.setattr(reader.Origin, "_git", watched)
    return seen


def test_a_history_cut_where_an_older_line_came_in_is_fetched_whole_and_the_version_found_again(merged):
    ids = merged["ids"]
    trace = str(merged["tmp"] / "trace.txt")
    origin = _open(merged, trace=trace)
    assert (origin.status, origin.base, origin.behind, origin.head) == ("verified", ids["base"], 1, ids["late"])
    assert (origin.gaps, origin.whole, origin.operations) == (0, True, 2)
    assert [e["what"].split(" ")[0] for e in origin.log] == ["history", "whole"] and all(e["ok"] for e in origin.log)
    assert _listed(origin) == [ids["fix"][:12], ids["late"][:12]]          # the change under the cut is there
    assert reader.change(origin, ids["fix"][:12], ["app/core.py"])["also_touched"] == ["app/more.py"]
    said = [line for line in open(trace + ".packet", encoding="utf-8", errors="replace").read().splitlines() if "> " in line]
    assert any("want " + ids["late"] in line for line in said)             # the head, by its id, both times
    assert not any("> have " in line for line in said)                     # and nothing offered as already held
    for own in (ids["local"], ids["base"], ids["old"], "private_notes", str(merged["ws"]).replace("\\", "/")):
        assert not any(own in line for line in said)


def test_the_cut_history_alone_would_name_an_older_version_and_miss_what_lies_under_the_cut(merged):
    ids = merged["ids"]
    origin = _open(merged, budget=reader.Budget(operations=1))             # no operation left to fetch it whole
    assert (origin.status, origin.base, origin.behind) == ("verified", ids["old"], 2)
    assert (origin.gaps, origin.whole, origin.again, origin.operations) == (1, False, False, 1)
    got = reader.later_changes(origin, ["app/core.py"])
    assert got["gaps"] == 1 and ids["fix"][:12] not in [c["id"] for c in got["changes"]]
    assert reader.mend(origin, []) is False and origin.operations == 1     # asked again, it still has nothing to ask with


def test_a_version_that_came_with_the_fetch_but_hangs_from_nothing_is_looked_for_in_the_whole_history(tmp_path, monkeypatch):
    world = _build(tmp_path, side=False)                                   # nothing joins the head to what lies under the cut
    ids = world["ids"]
    one = dict(world, store=tmp_path / "store-one")
    alone = _open(one)
    # Nothing of the workspace came: it reads like a workspace the repository does not hold, costs one
    # request, and is not said to be absent from more than the part that was fetched.
    assert (alone.status, alone.base, alone.gaps, alone.whole, alone.operations) == ("unrelated", "", 1, False, 1)
    with pytest.raises(reader.Refused, match="the part of the declared origin's history that could be fetched"):
        reader.later_changes(alone, ["app/core.py"])

    # A server may send every commit newer than the date asked for, joined to the head or not. The one
    # on this disk does not, so one such commit is put into the store here, right after the fetch.
    real = reader._place

    def and_one_that_hangs_from_nothing(origin, local):
        real(origin, local)
        if not origin.whole:
            _git(world["tmp"], "--git-dir", str(origin.repo), "-c", "protocol.file.allow=always", "fetch", "-q",
                 "--depth=1", "--filter=blob:none", world["url"], ids["base"])
    monkeypatch.setattr(reader, "_place", and_one_that_hangs_from_nothing)
    origin = _open(world)
    assert (origin.status, origin.base, origin.behind, origin.gaps, origin.whole, origin.operations) == (
        "verified", ids["base"], 1, 0, True, 2)
    # In a store that was there before, a commit being held does not say that it came this time: no
    # second request is made on that account, and what is said stays within what was fetched.
    again = _open(one)
    assert again._has(ids["base"]) and (again.status, again.whole, again.operations) == ("unrelated", False, 1)
    assert again.gaps >= 1
    with pytest.raises(reader.Refused, match="the part of the declared origin's history that could be fetched"):
        reader.later_changes(again, ["app/core.py"])


def test_a_workspace_the_repository_does_not_hold_costs_one_request_whatever_was_cut(merged):
    other = merged["tmp"] / "elsewhere"
    other.mkdir()
    _git(other, "init", "-q")
    _commit(other, {"app/core.py": "x = 1\n"}, "another project", "2024-01-15T12:00:00+00:00")
    origin = reader.open_origin(merged["url"], str(other), str(merged["store"]), transport=Local(merged["url"]))
    assert (origin.status, origin.base, origin.whole, origin.operations) == ("unrelated", "", False, 1)
    assert origin.gaps >= 1                                                # and it is not said to be absent from all of it
    with pytest.raises(reader.Refused, match="the part of the declared origin's history that could be fetched"):
        reader.later_changes(origin, ["app/core.py"])


def test_a_second_fetch_that_fails_leaves_what_was_fetched_first_with_its_gaps(merged, monkeypatch):
    ids, pub = merged["ids"], merged["pub"]
    away = pub.with_name("published-away")
    seen = _at_the_second_request(monkeypatch, lambda origin: os.replace(pub, away))
    try:
        origin = _open(merged)
    finally:
        os.replace(away, pub)
    assert len(seen) == 2 and origin.operations == 2                       # it was made, and it counts
    assert (origin.status, origin.base, origin.behind) == ("verified", ids["old"], 2)
    assert (origin.gaps, origin.whole, origin.again) == (1, False, False)
    assert [e["ok"] for e in origin.log] == [True, False]
    assert [p.name for p in origin.store.iterdir()] == [origin.repo.name]  # no store is left by a fetch that failed
    assert _listed(origin) == [ids["late"][:12]]                           # the first one still answers


def test_the_whole_history_is_that_of_the_head_fixed_first_wherever_the_origin_has_moved_since(merged, monkeypatch):
    ids, pub = merged["ids"], merged["pub"]
    moved = {}

    def move(origin):
        moved["id"] = _commit(pub, {"app/core.py": "MOVED = True\n"}, "moved on", "2024-05-01T12:00:00+00:00")
    _at_the_second_request(monkeypatch, move)
    origin = _open(merged)
    assert moved["id"] != ids["late"] and origin.head == ids["late"]
    assert (origin.status, origin.base, origin.gaps, origin.whole) == ("verified", ids["base"], 0, True)
    assert _listed(origin) == [ids["fix"][:12], ids["late"][:12]]
    with pytest.raises(reader.Refused):
        reader.change(origin, moved["id"][:12], ["app/core.py"])


def test_an_origin_that_is_itself_cut_short_never_passes_for_whole(merged):
    shallow = merged["tmp"] / "shallow-published"
    _git(merged["tmp"], "clone", "-q", "--depth", "2", merged["url"], str(shallow))
    _git(shallow, "config", "uploadpack.allowFilter", "true")
    _git(shallow, "config", "uploadpack.allowAnySHA1InWant", "true")
    url = "file:///" + str(shallow).replace("\\", "/").lstrip("/")
    try:
        origin = reader.open_origin(url, str(merged["ws"]), str(merged["store"]), transport=Local(url))
    except reader.Refused:
        return                                                              # it claims nothing at all
    assert not origin.whole
    if origin.status == "verified" and not origin.gaps:
        # then every commit after the version found has the commits it was made from
        marks = (origin.repo / "shallow").read_text().split() if (origin.repo / "shallow").exists() else []
        inside = origin._git(["rev-list", f"{origin.base}..{origin.head}"])[1].split()
        assert not set(marks).intersection(inside)


def test_an_opening_given_a_short_time_hands_over_what_it_has_and_leaves_the_whole_for_when_it_is_asked(merged):
    origin = _open(merged, not_after=time.monotonic() + 60)
    assert (origin.status, origin.base, origin.behind) == ("verified", merged["ids"]["old"], 2)
    assert (origin.gaps, origin.whole, origin.again, origin.operations, origin.not_after) == (1, False, True, 1, None)
    assert reader.later_changes(origin, ["app/core.py"])["again"] is True
    assert [p.name for p in origin.store.iterdir()] == [origin.repo.name]
    assert reader.mend(origin, reader._local_commits(str(merged["ws"]))) is True      # asked for, with the ordinary time
    assert (origin.base, origin.behind, origin.gaps, origin.whole, origin.again, origin.operations) == (
        merged["ids"]["base"], 1, 0, True, False, 2)


def test_a_later_opening_in_the_same_store_fetches_the_new_head_whole_and_offers_nothing_for_it(merged, monkeypatch):
    ids = merged["ids"]
    first = _open(merged)
    newer = _commit(merged["pub"], {"app/core.py": "NEWER = True\n"}, "newer", "2024-05-01T12:00:00+00:00")
    trace = str(merged["tmp"] / "repair.txt")

    def from_here(origin):
        origin.trace = trace                                               # the second request alone is written down
    _at_the_second_request(monkeypatch, from_here)
    second = _open(merged)
    assert (second.head, second.whole, second.gaps, second.base, second.operations) == (newer, True, 0, ids["base"], 2)
    assert second.repo != first.repo and first.repo.exists()               # each head's history in a store of its own
    assert _listed(first) == [ids["fix"][:12], ids["late"][:12]]           # and the one opened first still describes what it saw
    assert _listed(second) == [ids["fix"][:12], ids["late"][:12], newer[:12]]
    said = [line for line in open(trace + ".packet", encoding="utf-8", errors="replace").read().splitlines() if "> " in line]
    assert any("want " + newer in line for line in said) and not any("> have " in line for line in said)
    for own in (ids["local"], ids["base"], ids["old"], ids["late"]):
        assert not any(own in line for line in said)


def test_the_whole_history_of_a_head_is_fetched_once_however_the_workspace_moves(merged):
    first = _open(merged)
    _commit(merged["ws"], {"more_notes.txt": "m\n"}, "more local work", "2024-04-02T12:00:00+00:00")
    second = _open(merged)
    assert (second.operations, second.whole, second.gaps) == (1, True, 0) and second.repo == first.repo
    assert (second.status, second.base, second.behind) == ("verified", merged["ids"]["base"], 2)


def test_what_was_fetched_before_still_takes_its_room_in_the_size_allowed(merged):
    cut = _open(merged, budget=reader.Budget(operations=1))
    room = reader._size(cut.store) * 1.5 / 1_000_000                       # for one such history and a half, not for two
    origin = _open(merged, budget=reader.Budget(megabytes=room))
    assert (origin.whole, origin.gaps, origin.operations) == (False, 1, 2)
    assert [p.name for p in origin.store.iterdir()] == [origin.repo.name] and _listed(origin) == [merged["ids"]["late"][:12]]


# --- the session and the tool -----------------------------------------------------------------------------------------

@pytest.fixture
def desk(merged, monkeypatch):
    """The workspace of `merged` declaring its published repository, reached over the same disk."""
    ident = project_origin.Identity("established", merged["url"], (
        project_origin.Candidate(merged["url"], "pyproject.toml", "project.urls.Source", "declared"),))
    real = project_origin.normalise
    monkeypatch.setattr(project_origin, "identify", lambda root: ident)
    monkeypatch.setattr(project_origin, "normalise", lambda raw: raw if str(raw).startswith("file:///") else real(raw))
    monkeypatch.setattr(sessions, "_transport", lambda: Local(merged["url"]))
    monkeypatch.setattr(sessions, "_SESSIONS", {})
    monkeypatch.setattr(sessions, "_LIVES", {})
    monkeypatch.setattr(sessions, "_ALL_LIFE", [sessions._STEADY])
    data = tempfile.mkdtemp(prefix="fo")
    monkeypatch.setattr("src.constants.DATA_DIR", data)
    merged["ctx"] = {"owner": "someone", "session_id": "session-gaps", "workspace": str(merged["ws"]), "disabled_tools": set()}
    yield merged
    reader._remove(reader.Path(data))


def _call(desk, **args):
    return asyncio.run(origin_tools.ProjectOriginTool().execute(args, desk["ctx"]))


def _session(desk):
    ctx = desk["ctx"]
    return sessions.session_for(ctx["owner"], ctx["session_id"], ctx["workspace"])


def test_an_opening_that_had_to_fetch_twice_is_two_attempts_and_the_list_is_whole(desk):
    got = _call(desk, action="later_changes", path="app/core.py")
    assert got["exit_code"] == 0 and [c["id"] for c in got["changes"]] == [desk["ids"]["fix"][:12], desk["ids"]["late"][:12]]
    assert "1 commit of its own" in got["output"] and GAP not in got["output"]
    assert _session(desk).attempts == 2
    assert f"attempts left for this workspace in this session: {sessions.ATTEMPTS - 2}." in got["output"]
    assert _call(desk, action="identity")["opened"]["gaps"] == 0


def test_with_one_attempt_left_the_list_says_it_may_miss_changes_and_counts_no_commits_of_its_own(desk, monkeypatch):
    monkeypatch.setattr(sessions, "ATTEMPTS", 1)
    got = _call(desk, action="later_changes", path="app/core.py")
    assert got["exit_code"] == 0 and GAP in got["output"] and "of its own" not in got["output"]
    assert desk["ids"]["fix"][:12] not in got["output"] and _session(desk).attempts == 1
    told = _call(desk, action="identity")
    assert told["opened"]["gaps"] == 1 and GAP in told["output"]
    none = _call(desk, action="later_changes", path="app/more.py")          # its one change lies under the cut
    assert none["total"] == 0 and GAP in none["output"]
    assert "None of the published changes that could be fetched touches app/more.py" in none["output"]


def test_a_second_fetch_that_fails_is_an_attempt_too(desk, monkeypatch):
    pub = desk["pub"]
    away = pub.with_name("published-away")
    _at_the_second_request(monkeypatch, lambda origin: os.replace(pub, away))
    try:
        got = _call(desk, action="later_changes", path="app/core.py")
    finally:
        os.replace(away, pub)
    assert got["exit_code"] == 0 and GAP in got["output"] and _session(desk).attempts == 2


def test_an_opening_that_gives_up_after_its_requests_is_charged_for_each_of_them(desk, monkeypatch):
    def gives_up(*args, **kwargs):
        failed = reader.Refused("the declared origin could not be read")
        failed.operations = 2
        raise failed
    monkeypatch.setattr(reader, "open_origin", gives_up)
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 1
    assert _session(desk).attempts == 2


def test_a_look_nobody_asked_for_does_not_wait_for_the_whole_history_and_a_request_by_name_fetches_it(desk):
    session = _session(desk)
    for _ in range(2):                                                     # a second short look does not fetch it either
        looked = sessions.later_changes(session, "the setting is on (unasked look)", ["app/core.py"], 4,
                                        not_after=time.monotonic() + 60)
        assert (looked["gaps"], looked["again"], session.attempts) == (1, True, 1)
        assert [c["id"] for c in looked["changes"]] == [desk["ids"]["late"][:12]]
    said = origin_notes._said("app/core.py", looked)
    assert GAP in said and 'project_origin with action "later_changes" fetches the rest' in said
    session.noted.add("app/more.py")                                       # nothing was listed for it, with the gap
    sessions.mark_viewed(session, None, desk["ids"]["late"][:12], ["app/core.py"], [], "a request")
    got = _call(desk, action="later_changes", path="app/core.py")          # asked by name: the ordinary time
    assert GAP not in got["output"] and desk["ids"]["fix"][:12] in got["output"] and "1 commit of its own" in got["output"]
    assert session.attempts == 2 and session.origin.whole and session.origin.again is False
    # what was noted and seen against the history with gaps is not carried over to the whole one
    assert (session.noted, session.viewed, session.shown) == (set(), {}, {})


def test_an_opening_nobody_waited_for_counts_what_it_went_on_to_ask_and_keeps_nothing(desk, monkeypatch):
    real = reader.open_origin

    def unhurried(*args, **kwargs):
        kwargs.pop("not_after", None)
        time.sleep(2.5)                                                    # whoever waits has left by now
        return real(*args, **kwargs)
    monkeypatch.setattr(reader, "open_origin", unhurried)
    session = _session(desk)
    with pytest.raises(sessions.Refused, match="did not answer within the time allowed here"):
        sessions.later_changes(session, "the setting is on (unasked look)", ["app/core.py"], 4,
                               not_after=time.monotonic() + 2.0)
    assert session.attempts == 1 and session.origin is None
    session.stray.join(120)
    assert not session.stray.is_alive() and session.attempts == 2          # it fetched twice; the second is counted too
    store = sessions.store_of(session)
    assert [name for name in os.listdir(store) if name.endswith(".git")] == []     # neither history it brought stays


def test_a_note_about_a_file_says_when_the_list_under_it_may_be_missing_changes():
    assert GAP in origin_notes._ahead(2, 1) and "of its own" not in origin_notes._ahead(2, 1)
    assert "fetches the rest" not in origin_notes._ahead(2, 1) and "fetches the rest" in origin_notes._ahead(2, 1, True)
    assert origin_notes._ahead(2) == "this folder has 2 commits of its own on top of that version"
    assert origin_tools._ahead(0, 3).startswith(GAP) and origin_tools._ahead(0) == "this workspace is at that version"


# --- what a request is told unasked ---------------------------------------------------------------------------------

def _read(path):
    return {"ok": True, "kind": "read", "paths": [path]}, "read_file", '{"path": "%s"}' % path


def _note(desk, ledger, call):
    ctx = desk["ctx"]
    event, tool, content = call
    return origin_notes.note(ledger, event, tool, content, ctx["workspace"], ctx["owner"], ctx["session_id"], ctx["disabled_tools"])


def _out(total=0, gaps=0, again=False, listed=True, changes=()):
    return {"origin": "https://code.example.org/a/b", "base": "0123456789ab", "behind": 1, "gaps": gaps, "again": again,
            "total": total, "listed": listed, "changes": list(changes), "paths": []}


def test_a_file_with_nothing_listed_is_passed_over_in_silence_only_when_the_history_was_whole():
    pack = origin_notes._pack
    assert pack([("a.py", _out())]) == ("", {"a.py"})
    assert pack([("a.py", _out(total=5001, listed=False))]) == ("", {"a.py"})
    for out in (_out(gaps=1, again=True), _out(total=5001, listed=False, gaps=1, again=True)):
        text, accounted = pack([("a.py", out)])
        assert accounted == {"a.py"} and "Nothing is listed for a.py, but" in text and "changes to it may exist" in text
        assert "only part of the history published after commit 0123456789ab" in text and "may exist" in text
        assert 'project_origin with action "later_changes" fetches the rest.' in text
    assert "fetches the rest" not in pack([("a.py", _out(gaps=1))])[0]     # said only while the rest can be fetched
    change = {"id": "abcdefabcdef", "date": "2024-01-01", "subject": "a subject"}
    text, accounted = pack([("a.py", _out(total=1, gaps=1, again=True, changes=[change])), ("b.py", _out(gaps=1, again=True)),
                            ("c.py", _out())])
    assert accounted == {"a.py", "b.py", "c.py"} and "abcdefabcdef" in text and GAP in text
    assert "Nothing is listed for b.py, but" in text and "c.py" not in text
    text, accounted = pack([("a.py", _out(gaps=1)), ("b.py", _out(total=5001, listed=False, gaps=1))])
    assert accounted == {"a.py", "b.py"} and text.count("[Harness note]") == 1      # one notice for all of them
    assert "Nothing is listed for a.py, b.py, but" in text and "changes to them may exist" in text
    many = [("some/folder/of/the/project/file%03d.py" % i, _out(gaps=1, again=True)) for i in range(300)]
    text, accounted = pack(many)
    assert len(text) <= origin_notes.MAX_NOTE and 0 < len(accounted) < 300
    assert text.count("[Harness note]") == 1 and all((path in text) == (path in accounted) for path, _ in many)  # unnamed, unaccounted


def test_a_look_at_a_file_with_nothing_listed_says_once_that_it_was_partial(desk):
    import types
    turn = types.SimpleNamespace()
    said = _note(desk, turn, _read("app/side.py"))
    assert "Nothing is listed for app/side.py, but" in said and "fetches the rest" in said
    assert desk["ids"]["late"][:12] not in said and _session(desk).noted == {"app/side.py"}
    assert _note(desk, turn, _read("app/side.py")) == ""                  # said once
    listed = _note(desk, turn, _read("app/core.py"))
    assert desk["ids"]["late"][:12] in listed and GAP in listed and "fetches the rest" in listed
    got = _call(desk, action="later_changes", path="app/side.py")          # by name: the whole history, and nothing in it
    assert got["total"] == 0 and GAP not in got["output"] and "No published change touches app/side.py" in got["output"]
    assert _session(desk).noted == set()                                   # the partial look is not taken for this one


def test_a_history_completed_while_a_look_was_on_its_way_is_not_marked_with_what_that_look_found(desk, monkeypatch):
    import types
    session, real = _session(desk), sessions.later_changes

    def and_then_completed(*args, **kwargs):
        out = real(*args, **kwargs)
        assert reader.mend(session.origin, reader._local_commits(str(desk["ws"]))) is True
        return out
    monkeypatch.setattr(sessions, "later_changes", and_then_completed)
    assert _note(desk, types.SimpleNamespace(), _read("app/side.py")) == ""
    assert session.noted == set() and session.origin.whole and session.origin.gaps == 0


def test_a_partial_look_points_to_the_rest_only_while_an_attempt_is_left_to_fetch_it(desk, monkeypatch):
    import types
    monkeypatch.setattr(sessions, "ATTEMPTS", 1)
    turn = types.SimpleNamespace()
    said = _note(desk, turn, _read("app/side.py"))
    assert "Nothing is listed for app/side.py, but" in said and "fetches the rest" not in said
    listed = _note(desk, turn, _read("app/core.py"))
    assert GAP in listed and "fetches the rest" not in listed and _session(desk).attempts == 1
