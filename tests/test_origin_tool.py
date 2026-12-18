"""The published source of a project is read by permission, for a session, and what was shown is recorded as shown."""
import asyncio
import os
import re
import threading
import time

import pytest

from src import origin_policy, origin_reader as reader, origin_session as sessions, project_origin
from src.agent_tools import origin_tools
from test_origin_reader import Local, _commit, _git, world  # noqa: F401 - `world` is the fixture


def _identity(*urls, status=None):
    candidates = tuple(project_origin.Candidate(u, "pyproject.toml", "project.urls.Source", "declared") for u in urls)
    status = status or ("established" if len(urls) == 1 else "ambiguous")
    return project_origin.Identity(status, urls[0] if status == "established" else "", candidates)


@pytest.fixture
def desk(world, monkeypatch):
    """The workspace of `world` declaring its published repository, reached over the same disk."""
    declared = {"identity": _identity(world["url"])}
    real = project_origin.normalise
    monkeypatch.setattr(project_origin, "identify", lambda root: declared["identity"])
    monkeypatch.setattr(project_origin, "normalise", lambda raw: raw if str(raw).startswith("file:///") else real(raw))
    monkeypatch.setattr(sessions, "_transport", lambda: Local(world["url"]))
    monkeypatch.setattr(sessions, "_SESSIONS", {})
    monkeypatch.setattr(sessions, "_LIVES", {})
    monkeypatch.setattr(sessions, "_ALL_LIFE", [sessions._STEADY])
    # A data folder of this test's own: what one test ends must not be what another, run beside it, is
    # reading. Short, because what is fetched goes several folders deep in it.
    import tempfile
    data = tempfile.mkdtemp(prefix="fo")
    monkeypatch.setattr("src.constants.DATA_DIR", data)
    world["declared"] = declared
    world["ctx"] = {"owner": "someone", "session_id": "session-one", "workspace": str(world["ws"]), "disabled_tools": set()}
    yield world
    reader._remove(reader.Path(data))


def _call(desk, **args):
    ctx = args.pop("ctx", desk["ctx"])
    return asyncio.run(origin_tools.ProjectOriginTool().execute(args, ctx))


def _session(desk, ctx=None):
    ctx = ctx or desk["ctx"]
    return sessions.session_for(ctx["owner"], ctx["session_id"], ctx["workspace"])


def test_identity_tells_what_is_declared_and_asks_nothing_of_the_network(desk):
    got = _call(desk, action="identity")
    assert got["exit_code"] == 0 and (got["status"], got["url"], got["opened"], got["attempts"]) == ("established", desk["url"], None, 0)
    assert "pyproject.toml, project.urls.Source" in got["output"] and "not proof" in got["output"]
    assert not os.path.isdir(sessions.store_of(_session(desk)))


def test_later_changes_are_listed_as_other_peoples_text_and_the_attempt_is_recorded_in_five_parts(desk):
    got = _call(desk, action="later_changes", path="app/core.py")
    assert got["exit_code"] == 0 and got["total"] == 2
    text = got["output"]
    assert origin_tools.NOTICE in text and desk["ids"]["fix"][:12] in text and "1 commit of its own" in text
    assert text.index(origin_tools.NOTICE) < text.index(desk["ids"]["fix"][:12])
    session = _session(desk)
    assert session.attempts == 1 and [set(e) for e in session.log] == [{"identity", "permission", "attempt", "response", "viewed"}] * 2
    opened, listed = session.log
    assert opened["identity"] == {"status": "established", "url": desk["url"], "declared_in": ["pyproject.toml"]}
    assert opened["permission"].startswith("the setting is on") and opened["response"]["ok"] and opened["attempt"]["what"].startswith("open ")
    assert listed["viewed"] is None and session.viewed == {}            # a list of subjects shows nobody a change
    assert _call(desk, action="identity")["opened"]["status"] == "verified"


def test_other_file_count_ignores_requested_files_absent_from_the_change(desk):
    files = {f"x{i:02}.txt": "new\n" for i in range(43)}
    change = _commit(desk["pub"], files, "many files", "2024-05-01T12:00:00+00:00")
    got = _call(desk, action="change", id=change[:12], paths=["README", "x00.txt"])
    assert got["shown_whole"] == ["x00.txt"]
    assert f"and {42 - origin_tools.MAX_OTHERS} more." in got["output"]


def test_history_reports_network_allowance_after_reads_without_charging_cached_data(desk, monkeypatch):
    monkeypatch.setattr(sessions, "ATTEMPTS", 2)
    listed = _call(desk, action="later_changes", path="app/core.py")
    assert "Origin network attempts left for this workspace in this session: 1." in listed["output"]
    args = dict(action="change", id=desk["ids"]["fix"][:12], path="app/core.py")
    first = _call(desk, **args)
    again = _call(desk, **args)
    for result in (first, again):
        assert result["shown_whole"] == ["app/core.py"]
        assert "Origin network attempts left for this workspace in this session: 0." in result["output"]
        assert "Only locally available history" in result["output"]
    assert _session(desk).attempts == 2


def test_allowance_does_not_displace_a_result_at_the_size_limit(desk, monkeypatch):
    args = dict(action="later_changes", path="app/core.py")
    first = _call(desk, **args)
    original, separator, _ = first["output"].partition("\nOrigin network attempts left")
    assert separator
    monkeypatch.setattr(origin_tools, "_result_chars", lambda: len(original))
    assert _call(desk, **args)["output"] == original


def test_a_change_shown_whole_is_recorded_as_shown_and_reading_it_again_costs_nothing(desk):
    fix = desk["ids"]["fix"][:12]
    got = _call(desk, action="change", id=fix, paths=["app/core.py"])
    assert got["exit_code"] == 0 and got["shown_whole"] == ["app/core.py"] and got["shown_partly"] == []
    assert "It also changed: docs/notes.txt, tests/test_core.py." in got["output"] and "+    return o.get('b', o.get('a'))" in got["output"]
    session = _session(desk)
    assert session.viewed == {fix: {"whole": ["app/core.py"], "partial": []}}
    assert session.log[-1]["viewed"] == {"change": fix, "whole": ["app/core.py"], "partial": []}
    assert session.attempts == 2
    _call(desk, action="change", id=fix, paths=["app/core.py"])
    _call(desk, action="later_changes", paths=["app/core.py"])
    assert session.attempts == 2


def _long_change(desk):
    """A published change to three files: a short one, then two long ones."""
    long = "".join(f"LINE_{i} = {i}\n" for i in range(160))
    return _commit(desk["pub"], {"app/a_short.py": "A = 1\n", "app/b_long.py": long, "app/c_long.py": long.replace("LINE", "ROW")},
                   "three files", "2024-03-08T12:00:00+00:00")[:12]


@pytest.mark.parametrize("owner,kept", [("someone", True), ("", False)])
def test_a_patch_longer_than_the_preview_says_what_was_shown_and_where_the_rest_is(desk, monkeypatch, owner, kept):
    change = _long_change(desk)
    monkeypatch.setattr(origin_tools, "_result_chars", lambda: 2300)
    ctx = dict(desk["ctx"], owner=owner)
    got = _call(desk, ctx=ctx, action="change", id=change, paths=["app/a_short.py", "app/b_long.py", "app/c_long.py"])
    assert got["exit_code"] == 0
    assert (got["shown_whole"], got["shown_partly"]) == (["app/a_short.py"], ["app/b_long.py"])        # the third was never reached
    text = got["output"]
    assert "Shown whole: app/a_short.py. Cut short: app/b_long.py. Not shown: app/c_long.py." in text
    assert "ROW_159" not in text and re.search(r"its first \d+ are above", text)
    session = _session(desk, ctx)
    assert session.viewed[change] == {"whole": ["app/a_short.py"], "partial": ["app/b_long.py"]}
    if kept:
        assert got["artifact_id"] and f"All of it is stored as artifact {got['artifact_id']}" in text
        from src import tool_result_offload as offload
        whole = offload.read_artifact_range(got["artifact_id"], owner="someone", start=0, end=200_000)
        assert "ROW_159" in str(whole)
        with pytest.raises(offload.ArtifactAccessDenied):
            offload.read_artifact_range(got["artifact_id"], owner="someone-else", start=0, end=10)
    else:
        assert "artifact_id" not in got and "The rest was not kept" in text


def test_a_published_patch_longer_than_what_can_be_kept_says_so(desk, monkeypatch):
    change = _long_change(desk)
    monkeypatch.setattr(origin_tools, "_result_chars", lambda: 2300)
    monkeypatch.setattr(reader, "MAX_FULL", 3000)
    got = _call(desk, action="change", id=change, paths=["app/a_short.py", "app/b_long.py", "app/c_long.py"])
    assert "Its first 3000 characters are stored as artifact" in got["output"]
    assert "were longer than what can be kept and are not available here" in got["output"]


def test_a_file_counts_as_shown_only_when_its_whole_part_is_in_the_text_that_was_delivered():
    one, two = "diff --git a/x.py b/x.py\n+1\n", "diff --git a/y.py b/y.py\n+2\n"
    full = one + two
    read = lambda text, wanted=("x.py", "y.py"): origin_tools.delivered_files(full, list(wanted), text)
    assert read("intro\n" + full + "\ntail") == (["x.py", "y.py"], [])
    assert read("intro\n" + one) == (["x.py"], [])
    assert read("intro\n" + full[:len(one) + 12]) == (["x.py"], [])                 # the second file's first line is not there whole
    assert read("intro\n" + full[:len(one) + 25]) == (["x.py"], ["y.py"])           # it begins, and is cut
    assert read("a summary that names x.py and y.py but quotes neither") == ([], [])
    assert read("intro\n" + full, wanted=("y.py",)) == (["y.py"], [])
    assert origin_tools.delivered_files("", ["x.py"], "anything") == ([], [])


def test_current_reads_the_local_side_as_a_file_read_would_and_a_comparison_is_not_a_change_seen(desk):
    got = _call(desk, action="current", path="app/core.py")
    assert f"Origin network attempts left for this workspace in this session: {_session(desk).remaining}." in got["output"]
    assert got["exit_code"] == 0 and got["same"] is False and "-    return o.get('local-only-key')" in got["output"]
    assert origin_tools.NOTICE in got["output"]
    same = _call(desk, action="current", path="README")
    assert same["same"] is True and origin_tools.NOTICE not in same["output"]
    assert _session(desk).viewed == {}
    outside = desk["tmp"] / "elsewhere.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    for path in (str(outside), "../elsewhere.py", "app", "missing.py", ""):
        bad = _call(desk, action="current", path=path)
        assert bad["exit_code"] == 1 and bad["error"].startswith("project_origin: ")
    assert _call(desk, action="current", path="private_notes.txt")["published"] is False


def test_what_withdraws_the_permission_stops_the_tool_before_anything_else(desk, monkeypatch):
    asked = []
    monkeypatch.setattr(sessions, "session_for", lambda *a: asked.append(a) or (_ for _ in ()).throw(AssertionError("reached")))
    off = dict(desk["ctx"], disabled_tools={"project_origin"})
    assert "switched off for this request" in _call(desk, ctx=off, action="later_changes", path="app/core.py")["error"]
    assert "no project folder" in _call(desk, ctx=dict(desk["ctx"], workspace=""), action="identity")["error"]
    monkeypatch.setattr(origin_policy, "enabled", lambda: False)
    assert "switched off in the settings" in _call(desk, action="identity")["error"]
    assert asked == []


def test_the_permission_is_its_own_and_only_an_explicit_off_for_the_network_withdraws_it():
    assert origin_policy.refused_with_the_network("false") and origin_policy.refused_with_the_network(False)
    for untouched in (None, "", "true", True):
        assert not origin_policy.refused_with_the_network(untouched)
    assert origin_policy.TOOL == "project_origin"
    from src.tool_policy import WEB_TOOL_NAMES
    assert origin_policy.TOOL not in WEB_TOOL_NAMES


def test_the_switch_is_asked_again_on_every_call_of_the_same_session(desk, monkeypatch):
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 0
    monkeypatch.setattr(origin_policy, "enabled", lambda: False)
    again = _call(desk, action="later_changes", path="app/core.py")       # already open, already verified: still no
    assert again["exit_code"] == 1 and "switched off" in again["error"]


def test_only_an_address_the_workspace_declares_is_read_and_several_need_one_of_them_named(desk):
    other = "https://code.example.org/other/thing"
    assert "only the repository this workspace declares" in _call(desk, action="later_changes", path="app/core.py", url=other)["error"]
    assert _session(desk).attempts == 0
    desk["declared"]["identity"] = _identity(desk["url"], other)
    unsettled = _call(desk, action="later_changes", path="app/core.py")
    assert unsettled["exit_code"] == 1 and desk["url"] in unsettled["error"] and other in unsettled["error"]
    assert "name one of the addresses it declares" in _call(desk, action="later_changes", path="app/core.py",
                                                            url="https://code.example.org/free/choice")["error"]
    assert _session(desk).attempts == 0
    assert _call(desk, action="later_changes", path="app/core.py", url=desk["url"])["total"] == 2
    for status, words in (("private", "marked private"), ("none", "declares no repository")):
        desk["declared"]["identity"] = project_origin.Identity(status)
        assert words in _call(desk, action="later_changes", path="app/core.py", url=desk["url"])["error"]


def test_failed_attempts_count_and_the_allowance_is_not_renewed(desk, monkeypatch):
    gone = "file:///" + str(desk["tmp"] / "nowhere").replace("\\", "/").lstrip("/")
    desk["declared"]["identity"] = _identity(gone)
    monkeypatch.setattr(sessions, "_transport", lambda: Local(gone))
    monkeypatch.setattr(sessions, "ATTEMPTS", 3)
    session = _session(desk)
    for _ in range(3):
        assert "could not be read" in _call(desk, action="later_changes", path="app/core.py")["error"]
    assert session.attempts == 3 and [e["response"]["ok"] for e in session.log] == [False, False, False]
    started = len(session.log)
    assert "allowance" in _call(desk, action="later_changes", path="app/core.py")["error"]
    assert session.attempts == 3 and len(session.log) == started          # the fourth was not made


def test_two_callers_at_once_open_once(desk):
    session = _session(desk)
    results, errors = [], []

    def ask():
        try:
            results.append(sessions.later_changes(session, "allowed in a test", ["app/core.py"])["total"])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=ask) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert (results, errors, session.attempts) == ([2, 2, 2, 2], [], 1)
    assert len([e for e in session.log if e["attempt"]["what"].startswith("open ")]) == 1


def test_a_new_local_version_or_declaration_is_opened_again_out_of_the_same_allowance(desk):
    session = _session(desk)
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 0
    first = session.origin
    assert _call(desk, action="later_changes", path="app/side.py")["exit_code"] == 0 and session.origin is first
    _commit(desk["ws"], {"more.txt": "m\n"}, "more local work", "2024-04-02T12:00:00+00:00")
    got = _call(desk, action="later_changes", path="app/core.py")
    assert got["exit_code"] == 0 and "2 commits of its own" in got["output"]
    assert session.origin is not first and session.attempts == 2
    desk["declared"]["identity"] = _identity("https://code.example.org/other/thing")
    sessions.declared(session)
    assert session.origin is None and session.attempts == 2


def test_sessions_do_not_share_what_they_fetched_counted_or_saw(desk):
    one, two = desk["ctx"], dict(desk["ctx"], session_id="session-two")
    fix = desk["ids"]["fix"][:12]
    assert _call(desk, ctx=one, action="change", id=fix, paths=["app/core.py"])["exit_code"] == 0
    first, second = _session(desk, one), _session(desk, two)
    assert first is not second and (second.attempts, second.viewed, second.log) == (0, {}, [])
    assert sessions.store_of(first) != sessions.store_of(second)
    for part in ("someone", "session-one", "workspace"):
        assert part not in os.path.basename(sessions.store_of(first))      # nothing a caller wrote is in the name
    assert _call(desk, ctx=two, action="later_changes", path="app/core.py")["exit_code"] == 0
    assert second.attempts == 1 and os.path.isdir(sessions.store_of(second))
    assert sessions.forget("session-one") == 1
    assert not os.path.isdir(sessions.store_of(first)) and os.path.isdir(sessions.store_of(second))
    assert _session(desk, one) is not first and _session(desk, two) is second


def test_an_opening_that_outlives_its_deadline_is_given_up_and_nothing_else_starts_until_it_ends(desk, monkeypatch):
    slow = desk["tmp"] / "slow.sh"
    slow.write_text("#!/bin/sh\nsleep 6\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(sessions, "_transport", lambda: Local(desk["url"], ["--upload-pack=sh " + str(slow).replace("\\", "/")]))
    session = _session(desk)
    started = time.monotonic()
    with pytest.raises(sessions.Refused, match="time allowed here"):
        sessions.later_changes(session, "allowed in a test", ["app/core.py"], deadline=1.0)
    assert time.monotonic() - started < 5 and session.attempts == 1 and session.origin is None
    with pytest.raises(sessions.Refused, match="has not ended yet"):
        sessions.later_changes(session, "allowed in a test", ["app/core.py"])
    assert session.attempts == 1
    session.stray.join(60)


def test_a_workspace_whose_version_is_not_in_the_declared_history_gets_nothing(desk):
    elsewhere = desk["tmp"] / "elsewhere"
    elsewhere.mkdir()
    _git(elsewhere, "init", "-q")
    _commit(elsewhere, {"app/core.py": "x = 1\n"}, "another project", "2024-01-15T12:00:00+00:00")
    ctx = dict(desk["ctx"], workspace=str(elsewhere))
    got = _call(desk, ctx=ctx, action="later_changes", path="app/core.py")
    # the history was fetched from a date, so what it cannot be found in is the part that was fetched
    assert got["exit_code"] == 1 and "was not found in the part of the declared origin's history that could be fetched" in got["error"]
    assert "unrelated" in _call(desk, ctx=ctx, action="identity")["output"]


def test_a_call_that_is_not_one_of_the_actions_or_lacks_what_it_needs_is_answered_not_raised(desk):
    assert "unknown action" in _call(desk, action="delete")["error"]
    assert "needs the paths" in _call(desk, action="later_changes")["error"]
    assert "needs the id" in _call(desk, action="change", paths=["app/core.py"])["error"]
    assert _call(desk, action="change", id="zzzz", paths=["app/core.py"])["exit_code"] == 1
    assert asyncio.run(origin_tools.ProjectOriginTool().execute("identity", desk["ctx"]))["exit_code"] == 0


@pytest.mark.parametrize("value,expected", [(True, True), ("true", True), ("True", True), (False, False), ("false", False),
                                            ("off", False), ("0", False), (0, False), ("", False), (None, False), ("no", False)])
def test_the_setting_gives_the_permission_only_when_it_plainly_says_on(monkeypatch, tmp_path, value, expected):
    from src import settings
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: value if key == "project_origin_enabled" else default)
    assert origin_policy.enabled() is expected
    assert origin_policy.allowed(str(tmp_path))[0] is expected


def test_a_setting_that_is_not_mentioned_is_on_and_one_that_cannot_be_read_is_off(monkeypatch, tmp_path):
    from src import settings
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: default)
    assert origin_policy.enabled() and origin_policy.allowed(str(tmp_path))[0]

    def broken(key, default=None):
        raise OSError("settings unreadable")
    monkeypatch.setattr(settings, "get_setting", broken)
    assert not origin_policy.enabled() and not origin_policy.allowed(str(tmp_path))[0]
    for listed, off in (([], False), (None, False), (["project_origin"], True), ("project_origin", True), (7, True)):
        monkeypatch.setattr(settings, "get_setting", lambda key, default=None, _l=listed: _l if key == "disabled_tools" else default)
        assert origin_policy.allowed(str(tmp_path))[0] is (not off)
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: default)
    assert not origin_policy.allowed(str(tmp_path), 5)[0]                 # what is off for the request cannot be read either


def test_the_address_named_goes_with_every_action_not_only_the_first(desk):
    other = "https://code.example.org/other/thing"
    fix = desk["ids"]["fix"][:12]
    for call in (dict(action="change", id=fix, paths=["app/core.py"]), dict(action="current", path="app/core.py")):
        assert "only the repository this workspace declares" in _call(desk, url=other, **call)["error"]
    desk["declared"]["identity"] = _identity(desk["url"], other)
    for call in (dict(action="change", id=fix, paths=["app/core.py"]), dict(action="current", path="app/core.py")):
        assert "name one of the addresses it declares" in _call(desk, **call)["error"]
        assert _call(desk, url=desk["url"], **call)["exit_code"] == 0


def test_what_a_call_showed_is_written_on_that_calls_record_whatever_came_after(desk):
    session = _session(desk)
    fix = desk["ids"]["fix"][:12]
    out = sessions.change(session, "allowed in a test", fix, ["app/core.py"])
    sessions.later_changes(session, "allowed in a test", ["app/side.py"])
    sessions.mark_viewed(session, out["record"], fix, ["app/core.py"], [])
    changed = [e for e in session.log if e["attempt"]["what"] == "change " + fix]
    assert len(changed) == 1 and changed[0]["viewed"] == {"change": fix, "whole": ["app/core.py"], "partial": []}
    assert session.log[-1]["attempt"]["what"].startswith("later changes") and session.log[-1]["viewed"] is None


@pytest.mark.parametrize("owner", ["someone", ""])
@pytest.mark.parametrize("threshold,whole,partial", [(1500, [], []), (3000, ["app/a_short.py"], ["app/b_long.py"])])
def test_what_is_recorded_as_shown_is_read_off_the_result_as_delivered(desk, monkeypatch, owner, threshold, whole, partial):
    from src import tool_result_offload as offload
    change = _long_change(desk)
    monkeypatch.setattr(offload, "get_setting", lambda key, default=None: threshold)
    ctx = dict(desk["ctx"], owner=owner)
    got = _call(desk, ctx=ctx, action="change", id=change, paths=["app/a_short.py", "app/b_long.py", "app/c_long.py"])
    text = got["output"]
    assert got["exit_code"] == 0 and len(text) <= threshold and not got.get(offload.OFFLOAD_MARKER)   # nobody cuts it again
    assert (got["shown_whole"], got["shown_partly"]) == (whole, partial)
    assert _session(desk, ctx).viewed[change] == {"whole": whole, "partial": partial}
    assert ("diff --git a/app/a_short.py" in text) is bool(whole)
    assert ("stored as artifact" in text) is bool(owner) and ("was not kept" in text) is (not owner)


def test_a_result_cut_after_all_records_only_what_is_left_in_it(desk, monkeypatch):
    change = _long_change(desk)
    cut = {}

    def shorten(result, ctx):
        cut["whole"] = result["output"]
        return dict(result, output=result["output"][:300])
    monkeypatch.setattr(origin_tools, "_deliver", shorten)
    got = _call(desk, action="change", id=change, paths=["app/a_short.py"])
    assert "diff --git a/app/a_short.py" in cut["whole"] and "diff --git" not in got["output"]
    assert (got["shown_whole"], got["shown_partly"]) == ([], []) and _session(desk).viewed[change] == {"whole": [], "partial": []}


def test_the_other_files_of_a_change_are_named_within_a_line_or_two():
    names = [f"some/long/folder/name/number_{i:03d}/file_with_a_long_name_{i:03d}.py" for i in range(40)]
    said = origin_tools._others(names, 5)
    assert said.startswith("It also changed: ") and said.endswith(" more.") and len(said) < 900
    assert said.count(".py") <= origin_tools.MAX_OTHERS and "and " + str(45 - said.count(".py")) + " more" in said
    assert origin_tools._others([], 0) == "" and origin_tools._others([], 3) == "It also changed 3 other files."
    assert origin_tools._others(["a.py"], 0) == "It also changed: a.py."


def test_identity_does_not_say_where_the_workspace_stands_once_it_has_moved(desk):
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 0
    assert "1 commit of its own" in _call(desk, action="identity")["output"]
    _commit(desk["ws"], {"more.txt": "m\n"}, "more local work", "2024-04-02T12:00:00+00:00")
    said = _call(desk, action="identity")
    assert said["opened"]["for_this_version"] is False
    assert "has changed since" in said["output"] and "commit of its own" not in said["output"] and "holds commit" not in said["output"]


def test_time_spent_reading_the_workspace_counts_and_nothing_is_asked_once_it_is_gone(desk, monkeypatch):
    real = reader._local_commits

    def slow(workspace):
        time.sleep(0.6)
        return real(workspace)
    monkeypatch.setattr(reader, "_local_commits", slow)
    session = _session(desk)
    with pytest.raises(sessions.Refused, match="ran out before the origin was asked"):
        sessions.later_changes(session, "allowed in a test", ["app/core.py"], deadline=0.3)
    assert (session.attempts, session.origin, session.log) == (0, None, [])
    assert not os.path.isdir(sessions.store_of(session))


def test_what_a_session_fetched_is_removed_by_owner_and_session_even_after_this_process_forgot_it(desk):
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 0
    kept = sessions.store_of(_session(desk))
    assert os.path.isdir(kept)
    sessions._SESSIONS.clear()                                            # as after a restart
    assert sessions.forget("session-one") == 0 and not os.path.isdir(kept)
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 0
    again = sessions.store_of(_session(desk))
    assert os.path.isdir(again)
    sessions.forget_everything()
    assert not os.path.isdir(sessions._folder_of("session-one")) and sessions._SESSIONS == {}
    assert not os.path.isdir(sessions._root_folder())


def test_an_opening_given_up_on_does_not_ask_the_origin_afterwards(desk, monkeypatch):
    real_commits, real_popen = reader._local_commits, reader.subprocess.Popen
    calls, fetched = [], []

    def second_is_slow(workspace):
        calls.append(workspace)
        if len(calls) == 2:                     # the reader's own look at the workspace, in the opening
            time.sleep(2.5)
        return real_commits(workspace)

    def watch(cmd, *args, **kwargs):
        if "fetch" in cmd:
            fetched.append(time.monotonic())
        return real_popen(cmd, *args, **kwargs)
    monkeypatch.setattr(reader, "_local_commits", second_is_slow)
    monkeypatch.setattr(reader.subprocess, "Popen", watch)
    session = _session(desk)
    with pytest.raises(sessions.Refused, match="time allowed here"):
        sessions.later_changes(session, "allowed in a test", ["app/core.py"], deadline=1.5)
    session.stray.join(30)
    assert len(calls) == 2 and fetched == []                     # the opening ended without ever starting a request
    assert session.attempts == 1 and session.origin is None
    monkeypatch.setattr(reader, "_local_commits", real_commits)
    assert sessions.later_changes(session, "allowed in a test", ["app/core.py"])["total"] == 2     # no limit carried over
    assert len(fetched) == 1


def test_a_result_with_many_long_names_is_not_shortened_again_and_what_it_lists_whole_is_in_it(desk, monkeypatch):
    from src import tool_result_offload as offload
    names = ["pkg/" + "n" * 86 + f"_{i}.py" for i in range(8)]
    extra = {"more/" + "x" * 70 + f"_{i}.txt": "t\n" for i in range(40)}
    change = _commit(desk["pub"], {**{n: "".join(f"V_{i}_{k} = {k}\n" for k in range(70)) for i, n in enumerate(names)}, **extra},
                     "many files", "2024-03-09T12:00:00+00:00")[:12]
    monkeypatch.setattr(offload, "get_setting", lambda key, default=None: 12500)
    ctx = dict(desk["ctx"], owner="")
    got = _call(desk, ctx=ctx, action="change", id=change, paths=names)
    assert got["exit_code"] == 0 and got["shown_whole"] and len(got["shown_whole"]) < 8
    again = offload.offload_if_oversized(dict(got), owner="", session_id="session-one", tool="project_origin")   # as the turn does
    assert again["output"] == got["output"] and not again.get(offload.OFFLOAD_MARKER)
    for name in got["shown_whole"]:
        assert f"diff --git a/{name} b/{name}" in again["output"] and f"V_{names.index(name)}_69 = 69" in again["output"]
    assert _session(desk, ctx).viewed[change] == {"whole": got["shown_whole"], "partial": got["shown_partly"]}
    assert "and " in got["output"] and " more." in got["output"]            # the forty other files are counted, not listed
    assert re.search(r"Shown whole: \d of the 8 files named\. Cut short: \d\. Not shown: \d\.", got["output"])


def test_the_time_allowed_for_an_opening_does_not_stay_with_the_origin_it_opened(desk):
    session = _session(desk)
    assert sessions.later_changes(session, "allowed in a test", ["app/core.py"], deadline=30)["total"] == 2
    opened = session.origin
    assert opened.not_after is None and opened.budget.seconds == reader.Budget().seconds
    assert sessions.later_changes(session, "allowed in a test", ["app/side.py"])["total"] == 1 and session.origin is opened


def test_past_its_limit_an_opening_does_not_even_look_the_address_up(tmp_path):
    class Never:
        protocol = "file"

        def arguments(self, url):
            raise AssertionError("the address was looked up")
    origin = reader.Origin("file:///nowhere", tmp_path, reader.Budget(), Never(), not_after=time.monotonic() - 1)
    with pytest.raises(reader.Refused, match="ran out before the origin was asked"):
        origin._git(["fetch", "--quiet", "file:///nowhere"], network=True)
    assert origin.operations == 0


@pytest.mark.parametrize("deadline", [None, 30.0])
@pytest.mark.parametrize("everything", [False, True])
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("started_again", [False, True])
def test_a_session_ended_while_it_opens_is_given_nothing_and_leaves_nothing(desk, monkeypatch, deadline, everything,
                                                                            fails, started_again):
    """Ending a session (or all of them) while one of its openings is under
    way: the opening's result is given to nobody, nothing of that session
    stays on disk whether the opening then works or fails, and a session
    started since under the same id keeps what is its own."""
    import threading
    under_way, let_go = threading.Event(), threading.Event()
    real = reader.open_origin

    def held_open(url, workspace, store, **kwargs):
        under_way.set()
        assert let_go.wait(30)
        if fails:
            raise reader.Refused("the origin did not answer")
        return real(url, workspace, store, **kwargs)
    monkeypatch.setattr(reader, "open_origin", held_open)
    old = _session(desk)
    got = {}

    def ask():
        try:
            got["value"] = sessions.later_changes(old, "allowed in a test", ["app/core.py"], deadline=deadline)
        except sessions.Refused as exc:
            got["refused"] = str(exc)
    asking = threading.Thread(target=ask)
    asking.start()
    assert under_way.wait(30)
    ending = threading.Thread(target=sessions.forget_everything if everything else (lambda: sessions.forget("session-one")))
    ending.start()
    for _ in range(1000):                       # the ending marks the session before it waits for whoever is at work
        if old.closed:
            break
        time.sleep(0.01)
    assert old.closed
    witness = ""
    if started_again:
        new = _session(desk)                    # the same id again, before the old opening has ended
        assert new is not old and sessions.store_of(new) != sessions.store_of(old)
        os.makedirs(sessions.store_of(new))
        witness = os.path.join(sessions.store_of(new), "witness")
        open(witness, "w").close()
    let_go.set()
    asking.join(60)
    ending.join(60)
    assert not asking.is_alive() and not ending.is_alive()
    assert "value" not in got and got.get("refused")
    if not fails:
        assert "ended" in got["refused"]
    assert old.origin is None and not os.path.exists(sessions._life_folder(old))
    with pytest.raises(sessions.Refused, match="ended"):
        sessions.later_changes(old, "allowed in a test", ["app/core.py"])
    assert not os.path.exists(sessions._life_folder(old))
    if started_again:
        assert os.path.isfile(witness)
        assert sorted(os.listdir(sessions._folder_of("session-one"))) == [new.life]
    else:
        assert not os.path.exists(sessions._folder_of("session-one"))


def test_a_session_that_outlasts_the_wait_of_its_ending_still_leaves_nothing(desk, monkeypatch):
    """The ending waits a while for whoever is using the session, not for
    ever. One still reading after that removes what it holds when it lets go."""
    import threading
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 0
    old = _session(desk)
    store = sessions.store_of(old)
    assert os.path.isdir(store)
    reading, let_go = threading.Event(), threading.Event()
    real = reader.later_changes

    def held_read(origin, paths, limit=12):
        reading.set()
        assert let_go.wait(30)
        return real(origin, paths, limit)
    monkeypatch.setattr(reader, "later_changes", held_read)
    got = {}

    def ask():
        try:
            got["value"] = sessions.later_changes(old, "allowed in a test", ["app/core.py"])
        except Exception as exc:  # noqa: BLE001 - whatever it is, it is looked at below
            got["error"] = exc
    asking = threading.Thread(target=ask)
    asking.start()
    assert reading.wait(30)

    class _Short:                               # the session's lock, for an ending that will not wait
        def __init__(self, lock):
            self._lock = lock

        def acquire(self, timeout=-1):
            return self._lock.acquire(timeout=0.05) if timeout and timeout > 0 else self._lock.acquire()

        def release(self):
            self._lock.release()

        def __enter__(self):
            self._lock.acquire()
            return self

        def __exit__(self, *exc):
            self._lock.release()
    old.lock = _Short(old.lock)
    assert sessions.forget("session-one") == 1  # gave up waiting; removed what was there
    assert old.closed
    let_go.set()
    asking.join(60)
    assert not asking.is_alive()
    assert old.origin is None and not os.path.exists(store)
    assert not os.path.exists(sessions._folder_of("session-one"))


def test_two_endings_that_cross_leave_the_session_started_after_them_what_is_its_own(desk):
    """One ending waits for whoever uses the session; everything is ended
    meanwhile and the same id starts again. When the first ending goes on, it
    removes what ended, not what was started since."""
    import threading
    assert _call(desk, action="later_changes", path="app/core.py")["exit_code"] == 0
    old = _session(desk)
    old_life = sessions._life_folder(old)
    assert os.path.isdir(old_life)
    old.lock.acquire()                          # somebody is using the session
    try:
        first = threading.Thread(target=lambda: sessions.forget("session-one"))
        first.start()
        for _ in range(1000):
            if old.closed:
                break
            time.sleep(0.01)
        assert old.closed
        sessions.forget_everything()
        new = _session(desk)
        assert new is not old and not new.closed and new.life != old.life
        os.makedirs(sessions.store_of(new))
        witness = os.path.join(sessions.store_of(new), "witness")
        open(witness, "w").close()
    finally:
        old.lock.release()
    first.join(60)
    assert not first.is_alive()
    assert not new.closed and os.path.isfile(witness)
    assert not os.path.exists(old_life)
    assert sorted(os.listdir(sessions._folder_of("session-one"))) == [new.life]
