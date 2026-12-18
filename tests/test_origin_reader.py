"""The published history of a declared repository is read through one narrow door, and only what it holds is claimed."""
import ipaddress
import os
import subprocess
import time

import pytest

from src import origin_reader as reader


def _git(root, *args, date="2024-01-10T12:00:00+00:00", check=True):
    env = dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    proc = subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, env=env)
    if check and proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


def _commit(root, files, message, date):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", "-A", date=date)
    _git(root, "commit", "-q", "-m", message, date=date)
    return _git(root, "rev-parse", "HEAD")


class Local:
    """A repository on this disk stands in for the published one; nothing else about the door changes."""

    def __init__(self, url, options=()):
        self.url, self._options = url, list(options)

    def accepts(self, url):
        return url == self.url

    def arguments(self, url):
        return ["-c", "protocol.allow=never", "-c", "protocol.file.allow=always"]

    protocol = "file"

    def options(self):
        return self._options


@pytest.fixture
def world(tmp_path):
    """published: old -> base -> fix(app/core.py + tests) -> other(app/side.py) -> merge -> late(app/core.py).
    workspace: the published base with one local commit on top and no remote."""
    pub = tmp_path / "published"
    pub.mkdir()
    _git(pub, "init", "-q", "-b", "main")
    ids = {}
    ids["old"] = _commit(pub, {"app/core.py": "def read(o):\n    return o.get('a')\n", "README": "x\n"}, "start", "2023-06-01T12:00:00+00:00")
    ids["base"] = _commit(pub, {"app/side.py": "def side():\n    return 1\n", "tests/test_core.py": "def test_a():\n    pass\n"},
                          "add side", "2024-01-10T12:00:00+00:00")
    ids["fix"] = _commit(pub, {"app/core.py": "def read(o):\n    return o.get('b', o.get('a'))\n",
                               "tests/test_core.py": "def test_a():\n    pass\n\ndef test_b():\n    pass\n", "docs/notes.txt": "n\n"},
                         "read b before a \x1b[31mred\x1b[0m", "2024-02-01T12:00:00+00:00")
    ids["other"] = _commit(pub, {"app/side.py": "def side():\n    return 2\n"}, "side returns two", "2024-02-05T12:00:00+00:00")
    _git(pub, "checkout", "-q", "-b", "topic", ids["base"])
    _commit(pub, {"app/extra.py": "E = 1\n"}, "topic work", "2024-02-06T12:00:00+00:00")
    _git(pub, "checkout", "-q", "main")
    _git(pub, "merge", "-q", "--no-ff", "-m", "merge topic", "topic", date="2024-02-07T12:00:00+00:00")
    ids["late"] = _commit(pub, {"app/core.py": "def read(o):\n    return o.get('b', o.get('a'))\n\nLATE = True\n"},
                          "mark late", "2024-03-01T12:00:00+00:00")
    _git(pub, "config", "uploadpack.allowFilter", "true")
    _git(pub, "config", "uploadpack.allowAnySHA1InWant", "true")
    ws = tmp_path / "workspace"
    _git(tmp_path, "clone", "-q", str(pub), str(ws))
    _git(ws, "reset", "-q", "--hard", ids["base"])
    _git(ws, "remote", "remove", "origin")
    ids["local"] = _commit(ws, {"app/core.py": "def read(o):\n    return o.get('local-only-key')\n", "private_notes.txt": "p\n"},
                           "local work", "2024-04-01T12:00:00+00:00")
    url = "file:///" + str(pub).replace("\\", "/").lstrip("/")
    return {"pub": pub, "ws": ws, "ids": ids, "url": url, "store": tmp_path / "store", "tmp": tmp_path}


def _open(world, **kw):
    kw.setdefault("transport", Local(world["url"]))
    return reader.open_origin(world["url"], str(world["ws"]), str(world["store"]), **kw)


def test_the_local_commit_found_in_the_published_history_is_named_and_head_is_not_attributed(world):
    origin = _open(world)
    assert (origin.status, origin.base, origin.behind) == ("verified", world["ids"]["base"], 1)
    assert origin.head == world["ids"]["late"]
    assert origin.operations == 1
    assert origin.log[0]["ok"] is True and origin.log[0]["what"].startswith("history since ")
    assert not (world["ws"] / ".git" / "FETCH_HEAD").exists()        # the workspace's own repository is not touched
    assert not str(origin.repo).startswith(str(world["ws"]))


def test_a_workspace_at_a_published_commit_is_zero_behind(world):
    _git(world["ws"], "reset", "-q", "--hard", world["ids"]["base"])
    origin = _open(world)
    assert (origin.status, origin.behind) == ("verified", 0)


def test_unrelated_histories_read_nothing(world):
    other = world["tmp"] / "elsewhere"
    other.mkdir()
    _git(other, "init", "-q")
    _commit(other, {"app/core.py": "x = 1\n"}, "another project", "2024-01-15T12:00:00+00:00")
    origin = reader.open_origin(world["url"], str(other), str(world["store"]), transport=Local(world["url"]))
    assert (origin.status, origin.base) == ("unrelated", "")
    for call in (lambda: reader.later_changes(origin, ["app/core.py"]),
                 lambda: reader.change(origin, world["ids"]["fix"][:12], ["app/core.py"]),
                 lambda: reader.current(origin, "app/core.py", "x = 1\n")):
        with pytest.raises(reader.Refused):
            call()
    assert origin.operations == 1


def test_a_workspace_without_history_connects_to_nothing(world):
    bare = world["tmp"] / "exported"
    (bare / "app").mkdir(parents=True)
    (bare / "app" / "core.py").write_text("x = 1\n", encoding="utf-8")
    origin = reader.open_origin(world["url"], str(bare), str(world["store"]), transport=Local(world["url"]))
    assert (origin.status, origin.operations, origin.log) == ("declared", 0, [])
    with pytest.raises(reader.Refused):
        reader.later_changes(origin, ["app/core.py"])


def test_later_changes_are_those_after_the_base_for_the_paths_asked_oldest_first_without_merges(world):
    origin = _open(world)
    got = reader.later_changes(origin, ["app/core.py"])
    assert got["total"] == 2 and got["base"] == world["ids"]["base"][:12] and got["behind"] == 1
    assert [c["id"] for c in got["changes"]] == [world["ids"]["fix"][:12], world["ids"]["late"][:12]]
    assert [c["date"] for c in got["changes"]] == ["2024-02-01", "2024-03-01"]
    assert got["changes"][0]["subject"] == "read b before a  [31mred [0m"       # their text, control characters out
    assert reader.later_changes(origin, ["app/side.py"])["total"] == 1
    assert reader.later_changes(origin, ["README"])["total"] == 0
    assert reader.later_changes(origin, ["app/core.py", "app/side.py"], limit=1)["total"] == 3
    assert len(reader.later_changes(origin, ["app/core.py", "app/side.py"], limit=1)["changes"]) == 1
    assert origin.operations == 1                                               # all of that was asked locally


def test_a_change_gives_its_patch_for_the_paths_asked_and_only_the_names_of_the_rest(world):
    origin = _open(world)
    fix = world["ids"]["fix"]
    blob = _git(world["pub"], "rev-parse", fix + ":app/core.py")
    assert not origin._has(blob)                                                 # the history came without file contents
    got = reader.change(origin, fix[:12], ["app/core.py"])
    assert origin._has(blob) and origin.operations == 2
    assert "+    return o.get('b', o.get('a'))" in got["patch"] and "-    return o.get('a')" in got["patch"]
    assert "test_b" not in got["patch"] and "notes" not in got["patch"]
    assert got["also_touched"] == ["docs/notes.txt", "tests/test_core.py"] and got["touched_total"] == 3
    assert got["also_touched_total"] == 2
    assert (got["id"], got["date"], got["truncated"]) == (fix[:12], "2024-02-01", False)
    short = reader.change(origin, fix[:12], ["app/core.py"], max_chars=40)
    assert short["truncated"] and len(short["patch"]) == 40 and short["full_patch"] == got["patch"]
    assert origin.operations == 2                                               # already held: no second connection


@pytest.mark.parametrize("which", ["base", "old", "local"])
def test_only_a_published_change_after_the_base_can_be_opened(world, which):
    origin = _open(world)
    with pytest.raises(reader.Refused):
        reader.change(origin, world["ids"][which][:12], ["app/core.py"])


@pytest.mark.parametrize("commit", ["", "HEAD", "main", "refs/published/head", "--all", "zzzzzzz", "abc", "0" * 40])
def test_a_change_is_named_by_an_id_and_nothing_else(world, commit):
    origin = _open(world)
    with pytest.raises(reader.Refused):
        reader.change(origin, commit, ["app/core.py"])


def test_the_latest_published_file_is_compared_here(world):
    origin = _open(world)
    local = (world["ws"] / "app" / "core.py").read_text(encoding="utf-8")
    got = reader.current(origin, "app/core.py", local)
    assert got["published"] and not got["same"] and got["head"] == world["ids"]["late"][:12]
    assert "-    return o.get('local-only-key')" in got["diff"] and "+LATE = True" in got["diff"]
    same = reader.current(origin, "app/side.py", "def side():\r\n    return 2\r\n")
    assert same["same"] and same["diff"] == ""
    assert reader.current(origin, "private_notes.txt", "p\n") == {"origin": world["url"], "path": "private_notes.txt", "published": False}


@pytest.mark.parametrize("path", ["", "/etc/passwd", "../outside.py", "app/../../x", "app//core.py", "-rf", ":(glob)**", "C:/x.py",
                                  "app/core.py\x00", "a" * 401])
def test_a_path_is_a_plain_relative_file_path(world, path):
    origin = _open(world)
    with pytest.raises(reader.Refused):
        reader.later_changes(origin, [path])


def test_too_many_paths_or_none_are_refused(world):
    origin = _open(world)
    with pytest.raises(reader.Refused):
        reader.later_changes(origin, [])
    with pytest.raises(reader.Refused):
        reader.later_changes(origin, [f"app/f{i}.py" for i in range(reader.MAX_PATHS + 1)])


def test_a_read_of_what_was_not_fetched_fails_here_and_connects_to_nothing(world):
    trace = str(world["tmp"] / "trace.txt")
    origin = _open(world, trace=trace)
    blob = _git(world["pub"], "rev-parse", world["ids"]["fix"] + ":app/core.py")
    open(trace, "w").close()
    code, out, _ = origin._git(["cat-file", "blob", blob])
    seen = open(trace, encoding="utf-8", errors="replace").read()
    assert code != 0 and out == ""
    assert "upload-pack" not in seen and "run_command: git fetch" not in seen.replace("'", "")
    # Without the closed door the same question makes git go and get the object by itself.
    env = dict(reader._environment(str(world["store"]), trace, "file"))
    env.pop("GIT_NO_LAZY_FETCH")
    open(trace, "w").close()
    free = subprocess.run(["git", "--git-dir", str(origin.repo), "cat-file", "blob", blob], capture_output=True, env=env)
    seen = open(trace, encoding="utf-8", errors="replace").read()
    assert free.returncode == 0 and "upload-pack" in seen


def test_nothing_of_the_workspace_is_sent(world):
    trace = str(world["tmp"] / "trace.txt")
    origin = _open(world, trace=trace)
    reader.change(origin, world["ids"]["fix"][:12], ["app/core.py"])
    reader.current(origin, "app/core.py", (world["ws"] / "app" / "core.py").read_text(encoding="utf-8"))
    sent = open(trace + ".packet", encoding="utf-8", errors="replace").read()      # every line that crossed, either way
    assert "want " in sent                                             # the trace does show what travels
    for secret in (world["ids"]["local"], world["ids"]["local"][:12], "local-only-key", "private_notes", str(world["ws"]).replace("\\", "/")):
        assert secret not in sent
    assert "> have " not in sent                                    # nor is anything offered as already held


def test_the_budget_of_operations_is_spent_before_anything_starts(world):
    origin = _open(world, budget=reader.Budget(operations=1))
    with pytest.raises(reader.Refused, match="budget"):
        reader.change(origin, world["ids"]["fix"][:12], ["app/core.py"])
    assert origin.operations == 1 and len(origin.log) == 1


def test_a_history_larger_than_allowed_is_refused(world):
    with pytest.raises(reader.Refused, match="larger"):
        _open(world, budget=reader.Budget(megabytes=0.0001))


def test_an_origin_that_does_not_answer_is_given_up_within_the_time_allowed(world):
    slow = world["tmp"] / "slow.sh"
    slow.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8", newline="\n")
    slow.chmod(0o755)
    started = time.monotonic()
    with pytest.raises(reader.Refused, match="did not answer"):
        _open(world, budget=reader.Budget(seconds=2.0),
              transport=Local(world["url"], ["--upload-pack=sh " + str(slow).replace("\\", "/")]))
    assert time.monotonic() - started < 20


def test_an_origin_that_cannot_be_read_claims_nothing(world):
    gone = "file:///" + str(world["tmp"] / "nowhere").replace("\\", "/").lstrip("/")
    with pytest.raises(reader.Refused, match="could not be read"):
        reader.open_origin(gone, str(world["ws"]), str(world["store"]), transport=Local(gone))


def test_only_an_address_in_its_plain_form_goes_through_the_real_door(world):
    door = reader.Https()
    assert door.accepts("https://code.example.org/team/widgets")
    for url in (world["url"], "https://code.example.org/team/widgets.git", "http://code.example.org/team/widgets",
                "https://user:pw@code.example.org/team/widgets", "git@code.example.org:team/widgets", "https://10.0.0.5/a/b"):
        assert not door.accepts(url)
        with pytest.raises(reader.Refused):
            reader.open_origin(url, str(world["ws"]), str(world["store"]))


def test_the_real_door_pins_a_public_address_and_refuses_what_it_cannot_guarantee(monkeypatch):
    from src import outbound_fetch
    url = "https://code.example.org/team/widgets"
    monkeypatch.setattr(reader, "_version", (2, 39))
    monkeypatch.setattr(outbound_fetch, "classify_destination",
                        lambda u, **kw: (outbound_fetch.ZONE_PUBLIC, [ipaddress.ip_address("203.0.113.7")]))
    args = reader.Https().arguments(url)
    pairs = [args[i + 1] for i in range(0, len(args), 2)]
    assert args[0::2] == ["-c"] * len(pairs)
    assert {"protocol.allow=never", "protocol.https.allow=always", "http.followRedirects=false",
            "http.curloptResolve=code.example.org:443:203.0.113.7", "http.proxy=", "http.extraHeader="} <= set(pairs)
    monkeypatch.setattr(outbound_fetch, "classify_destination",
                        lambda u, **kw: (outbound_fetch.ZONE_PUBLIC, [ipaddress.ip_address("2001:db8::7")]))
    assert "http.curloptResolve=code.example.org:443:[2001:db8::7]" in reader.Https().arguments(url)
    monkeypatch.setattr(outbound_fetch, "classify_destination",
                        lambda u, **kw: (outbound_fetch.ZONE_LOCAL, [ipaddress.ip_address("192.168.1.9")]))
    with pytest.raises(reader.Refused):
        reader.Https().arguments(url)

    def blocked(u, **kw):
        raise outbound_fetch.OutboundPolicyError("blocked")
    monkeypatch.setattr(outbound_fetch, "classify_destination", blocked)
    with pytest.raises(reader.Refused):
        reader.Https().arguments(url)
    monkeypatch.setattr(outbound_fetch, "classify_destination",
                        lambda u, **kw: (outbound_fetch.ZONE_PUBLIC, [ipaddress.ip_address("203.0.113.7")]))
    monkeypatch.setattr(reader, "_version", (2, 31))
    with pytest.raises(reader.Refused, match="pin"):
        reader.Https().arguments(url)


def test_git_runs_without_the_users_configuration_credentials_or_proxies(monkeypatch, tmp_path):
    # Restoring an empty value on Windows can drop it from the environment inherited by later Git processes.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0",
                 "GIT_SSL_NO_VERIFY", "GIT_PROXY_COMMAND", "GH_TOKEN", "GIT_DIR", "SSH_AUTH_SOCK"):
        monkeypatch.setenv(name, "x")
    env = reader._environment(str(tmp_path), None)
    assert not {k for k in env if "PROXY" in k.upper() or "TOKEN" in k or k.startswith(("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY",
                                                                                           "GIT_CONFIG_VALUE", "GIT_SSL", "SSH_AUTH"))}
    assert "GIT_DIR" not in env
    assert (env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"], env["GIT_TERMINAL_PROMPT"], env["HOME"]) == (
        os.devnull, "1", "0", str(tmp_path))


def test_a_commit_left_in_the_store_by_an_earlier_fetch_does_not_verify_another_history(world):
    first = _open(world)
    assert first.status == "verified"
    pub = world["pub"]
    _git(pub, "checkout", "-q", "--orphan", "fresh")
    _git(pub, "rm", "-rfq", ".")
    _commit(pub, {"app/core.py": "x = 1\n"}, "another history", "2024-05-01T12:00:00+00:00")
    second = _open(world)                                   # same address, same store, the head now elsewhere
    assert first.repo == second.repo and first._has(world["ids"]["base"])
    assert (second.status, second.base) == ("unrelated", "")
    with pytest.raises(reader.Refused):
        reader.later_changes(second, ["app/core.py"])
    # The origin opened before keeps describing the history it saw, by the id it fixed then.
    got = reader.later_changes(first, ["app/core.py"])
    assert [c["id"] for c in got["changes"]] == [world["ids"]["fix"][:12], world["ids"]["late"][:12]]
    seen = reader.current(first, "app/core.py", "def read(o):\n    return o.get('a')\n")
    assert seen["head"] == world["ids"]["late"][:12] and "+LATE = True" in seen["diff"] and "x = 1" not in seen["diff"]


def test_a_merge_that_is_itself_the_change_is_listed_and_one_that_only_joins_is_not(world):
    pub = world["pub"]
    _git(pub, "checkout", "-q", "-b", "left", world["ids"]["late"])
    _commit(pub, {"app/core.py": "def read(o):\n    return o.get('left')\n"}, "left", "2024-03-02T12:00:00+00:00")
    _git(pub, "checkout", "-q", "main")
    _commit(pub, {"app/core.py": "def read(o):\n    return o.get('right')\n"}, "right", "2024-03-03T12:00:00+00:00")
    _git(pub, "merge", "-q", "--no-commit", "-s", "ours", "left", date="2024-03-04T12:00:00+00:00")
    (pub / "app" / "core.py").write_text("def read(o):\n    return o.get('settled')\n", encoding="utf-8", newline="\n")
    _git(pub, "add", "-A")
    _git(pub, "commit", "-q", "-m", "settle both", date="2024-03-04T12:00:00+00:00")
    settled = _git(pub, "rev-parse", "HEAD")
    origin = _open(world)
    got = reader.later_changes(origin, ["app/core.py"])
    subjects = [c["subject"] for c in got["changes"]]
    assert "settle both" in subjects and "merge topic" not in subjects and got["listed"] is True
    assert "+    return o.get('settled')" in reader.change(origin, settled[:12], ["app/core.py"])["patch"]


def test_a_file_moved_since_shows_its_changes_and_is_no_longer_published_under_that_name(world):
    pub = world["pub"]
    _git(pub, "mv", "app/side.py", "app/aside.py")
    _git(pub, "commit", "-q", "-m", "move side", date="2024-03-05T12:00:00+00:00")
    origin = _open(world)
    assert [c["subject"] for c in reader.later_changes(origin, ["app/side.py"])["changes"]] == ["side returns two", "move side"]
    assert reader.current(origin, "app/side.py", "def side():\n    return 1\n")["published"] is False


def test_two_files_that_differ_only_in_a_character_that_is_not_shown_are_not_the_same(world):
    _commit(world["pub"], {"app/page.py": "A = 1\x0cB = 2\n"}, "page", "2024-03-06T12:00:00+00:00")
    origin = _open(world)
    assert reader.current(origin, "app/page.py", "A = 1 B = 2\n")["same"] is False
    assert reader.current(origin, "app/page.py", "A = 1\x0cB = 2\n")["same"] is True
    shown = reader.current(origin, "app/page.py", "A = 0\n")["diff"]
    assert "\x0c" not in shown and "+A = 1 B = 2" in shown


def test_a_folder_inside_someone_elses_repository_has_no_history_of_its_own(world):
    nested = world["ws"] / "vendor" / "thing"
    nested.mkdir(parents=True)
    (nested / "x.py").write_text("x = 1\n", encoding="utf-8")
    origin = reader.open_origin(world["url"], str(nested), str(world["store"]), transport=Local(world["url"]))
    assert (origin.status, origin.operations) == ("declared", 0)


def test_more_later_changes_than_can_be_listed_are_counted_and_not_listed(world, monkeypatch):
    origin = _open(world)
    monkeypatch.setattr(reader, "MAX_LISTED", 1)
    got = reader.later_changes(origin, ["app/core.py"])
    assert (got["total"], got["changes"], got["listed"]) == (2, [], False)


def test_a_folder_does_not_stand_for_the_files_under_it(world):
    _commit(world["pub"], {"pkg/one.py": "ONE = 1\n", "pkg/two.py": "TWO = 2\n"}, "add pkg", "2024-03-07T12:00:00+00:00")
    added = _git(world["pub"], "rev-parse", "HEAD")
    origin = _open(world)
    before = origin.operations
    for path in ("pkg", "pkg/"):
        with pytest.raises(reader.Refused):
            reader.change(origin, added[:12], [path])
    with pytest.raises(reader.Refused, match="file"):
        reader.current(origin, "pkg", "")
    assert origin.operations == before                       # refused before anything was brought
    got = reader.change(origin, added[:12], ["pkg/one.py"])
    assert "+ONE = 1" in got["patch"] and "TWO" not in got["patch"] and got["also_touched"] == ["pkg/two.py"]


def test_what_arrives_is_checked_and_a_fetch_that_fails_leaves_no_store(world, monkeypatch):
    started = []
    real = subprocess.Popen

    def spy(cmd, *args, **kwargs):
        started.append((list(cmd), kwargs["env"].get("GIT_ALLOW_PROTOCOL")))
        return real(cmd, *args, **kwargs)
    monkeypatch.setattr(reader.subprocess, "Popen", spy)
    origin = _open(world)
    monkeypatch.undo()
    fetches = [(cmd, allow) for cmd, allow in started if "fetch" in cmd]
    reads = [(cmd, allow) for cmd, allow in started if "fetch" not in cmd]
    assert len(fetches) == 1 and reads
    assert "fetch.fsckObjects=true" in fetches[0][0] and fetches[0][1] == "file"      # the one transport of this door
    assert all("protocol.allow=never" in cmd and allow == "" for cmd, allow in reads)  # and none at all for a read
    gone = "file:///" + str(world["tmp"] / "nowhere").replace("\\", "/").lstrip("/")
    store = world["tmp"] / "second"
    with pytest.raises(reader.Refused):
        reader.open_origin(gone, str(world["ws"]), str(store), transport=Local(gone))
    assert not list(store.glob("*.git"))
    # a fetch that fails later takes the store, and this origin, with it
    blob = _git(world["pub"], "rev-parse", world["ids"]["fix"] + ":app/core.py")
    origin.transport = Local(world["url"], ["--upload-pack=false"])
    with pytest.raises(reader.Refused):
        reader.change(origin, world["ids"]["fix"][:12], ["app/core.py"])
    assert origin.status == "unavailable" and not origin.repo.exists() and blob
    with pytest.raises(reader.Refused):
        reader.later_changes(origin, ["app/core.py"])


def test_reading_the_workspace_itself_uses_nothing_of_the_users_and_no_transport(world, monkeypatch):
    seen = []
    real = subprocess.run

    def spy(cmd, *args, **kwargs):
        seen.append((list(cmd), dict(kwargs.get("env") or {})))
        return real(cmd, *args, **kwargs)
    monkeypatch.setattr(reader.subprocess, "run", spy)
    assert [c for c, _ in reader._local_commits(str(world["ws"]))][0] == world["ids"]["local"]
    assert seen
    for cmd, env in seen:
        assert "protocol.allow=never" in cmd and env.get("GIT_ALLOW_PROTOCOL") == "" and env.get("GIT_CONFIG_GLOBAL") == os.devnull


def test_a_workspace_git_declines_to_read_offers_no_history_and_nothing_is_looked_up(world, monkeypatch):
    real = reader._environment

    def kept_by_someone_else(home, trace, allow=""):
        return dict(real(home, trace, allow), GIT_TEST_ASSUME_DIFFERENT_OWNER="1")
    monkeypatch.setattr(reader, "_environment", kept_by_someone_else)
    assert reader._local_commits(str(world["ws"])) == []
    origin = reader.open_origin(world["url"], str(world["ws"]), str(world["store"]), transport=Local(world["url"]))
    assert (origin.status, origin.operations, origin.log) == ("declared", 0, [])
    monkeypatch.undo()
    assert reader._local_commits(str(world["ws"]))[0][0] == world["ids"]["local"]      # the same folder, read as its keeper


class _StandIn:
    """A listener on this machine in the place of the origin: it answers what it is sent, in capitals,
    or says one thing and hangs up. It counts who reached it, and is stopped and waited for, not left
    to be woken by a close."""

    def __init__(self, says=None):
        import socket
        import threading
        self._socket = socket
        self._says = says
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.reached = 0
        self._stop = threading.Event()
        self._talks = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        import threading
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except self._socket.timeout:
                continue
            except OSError:
                return
            self.reached += 1
            talk = threading.Thread(target=self._talk, args=(conn,), daemon=True)
            talk.start()
            self._talks.append(talk)

    def _talk(self, conn):
        conn.settimeout(0.2)
        try:
            if self._says is not None:
                try:
                    conn.recv(4096)
                except self._socket.timeout:
                    pass
                conn.sendall(self._says)
                return
            while not self._stop.is_set():
                try:
                    data = conn.recv(4096)
                except self._socket.timeout:
                    continue
                if not data:
                    break
                conn.sendall(data.upper())
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self):
        self._stop.set()
        self._thread.join(5)
        for talk in self._talks:
            talk.join(5)
        self.sock.close()
        assert not self._thread.is_alive()


def _knock(port, request):
    """Send a request to the door; (the connection, what came back up to the end of its head or its closing)."""
    import socket
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    sock.sendall(request)
    head = b""
    try:
        while b"\r\n\r\n" not in head:
            piece = sock.recv(4096)
            if not piece:
                break
            head += piece
    except OSError:
        pass
    return sock, head


def _in_a_moment(true):
    """Whether `true()` comes to hold shortly: the stand-in and the door count on threads of their own."""
    for _ in range(500):
        if true():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def doorway(monkeypatch):
    """An older git's way to a declared host whose chosen address is a stand-in on this machine."""
    import base64
    from src import outbound_fetch
    far = _StandIn()
    monkeypatch.setattr(reader._Door, "PORT", far.port)
    monkeypatch.setattr(reader, "_version", (2, 34))
    monkeypatch.setattr(outbound_fetch, "classify_destination",
                        lambda u, **kw: (outbound_fetch.ZONE_PUBLIC, [ipaddress.ip_address("127.0.0.1")]))
    way = reader.Https()
    url = "https://code.example.org/team/widgets"
    args = way.arguments(url)
    door = way._door
    given = way.environment()["GIT_CONFIG_VALUE_0"]
    word = given.split("//", 1)[1].rsplit("@", 1)[0]                   # name:word, as git is given it
    shows = b"Proxy-Authorization: Basic " + base64.b64encode(word.encode("ascii")) + b"\r\n"
    yield {"way": way, "door": door, "far": far, "args": args, "url": url, "word": word.split(":", 1)[1], "shows": shows}
    way.done()
    far.stop()


def test_a_git_that_takes_no_address_gets_a_door_and_is_told_of_it_by_its_environment_alone(doorway, monkeypatch):
    way, door, args, word = doorway["way"], doorway["door"], doorway["args"], doorway["word"]
    pairs = [args[i + 1] for i in range(0, len(args), 2)]
    assert args[0::2] == ["-c"] * len(pairs)
    # no proxy on the command line: one named there would be read after the environment's and replace it
    assert not [p for p in pairs if p.startswith(("http.proxy=", "http.curloptResolve"))]
    assert {"protocol.allow=never", "protocol.https.allow=always", "http.followRedirects=false",
            "http.proxyAuthMethod=basic", "http.extraHeader="} <= set(pairs)
    env = way.environment()
    assert sorted(env) == ["GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"]
    assert (env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"]) == ("1", "http.proxy")
    assert env["GIT_CONFIG_VALUE_0"] == f"http://origin:{word}@127.0.0.1:{door.port}"
    assert len(word) >= 24 and word not in " ".join(args) and word not in repr(door) and word not in repr(way)
    # another request: the door before is closed and the new one asks for a word of its own
    way.arguments(doorway["url"])
    assert door._closed.is_set() and door._listener.fileno() == -1 and door._held == []
    assert not door._server.is_alive()
    assert way._door is not door and way.environment()["GIT_CONFIG_VALUE_0"] != env["GIT_CONFIG_VALUE_0"]
    latest = way._door
    way.done()
    assert latest._closed.is_set() and latest._listener.fileno() == -1 and way.environment() == {}
    way.done()                                                          # closing twice is nothing
    # a git that can be told the address itself is given no door and nothing by its environment
    monkeypatch.setattr(reader, "_version", (2, 37))
    newer = reader.Https()
    assert [a for a in newer.arguments(doorway["url"]) if a.startswith("http.curloptResolve=")]
    assert newer._door is None and newer.environment() == {}


def test_the_door_carries_the_declared_host_for_whoever_shows_its_word_and_nothing_else(doorway, monkeypatch):
    import base64
    door, far, shows = doorway["door"], doorway["far"], doorway["shows"]
    ask = b"CONNECT code.example.org:443 HTTP/1.1\r\nHost: code.example.org:443\r\n"
    wrong = b"Proxy-Authorization: Basic " + base64.b64encode(b"origin:not-the-word") + b"\r\n"
    # without the word, or with another: asked for it, told nothing, and nothing is connected anywhere
    for request in (ask + b"\r\n", ask + wrong + b"\r\n",
                    ask + shows.replace(b"Basic ", b"Bearer ") + b"\r\n"):
        sock, head = _knock(door.port, request)
        assert head.startswith(b"HTTP/1.1 407") and b"Proxy-Authenticate: Basic" in head, request
        assert b"example" not in head
        sock.close()
    assert far.reached == 0
    # with the word, anything but the declared host on port 443, asked for properly: refused
    for line in (b"CONNECT other.example.org:443 HTTP/1.1", b"CONNECT code.example.org:80 HTTP/1.1",
                 b"CONNECT code.example.org.evil.example:443 HTTP/1.1", b"CONNECT 127.0.0.1:443 HTTP/1.1",
                 b"GET http://code.example.org/ HTTP/1.1", b"CONNECT code.example.org:443",
                 b"CONNECT code.example.org:443 HTTP/9.9", b"CONNECT code.example.org:443 HTTP/1.1 more",
                 b"CONNECT  code.example.org:443 HTTP/1.1"):
        sock, head = _knock(door.port, line + b"\r\n" + shows + b"\r\n")
        assert head.startswith(b"HTTP/1.1 403"), line
        sock.close()
    # a request that does not end within the size allowed gets no answer at all
    sock, head = _knock(door.port, ask + b"X-Fill: " + b"a" * 9000)
    assert head == b""
    sock.close()
    sock, head = _knock(door.port, b"CONNECT code.example.org:443 HTTP/1.1\r\nno colon here\r\n" + shows + b"\r\n")
    assert head == b""
    sock.close()
    # nor one that keeps coming in pieces past the time a request has in all
    monkeypatch.setattr(reader._Door, "ASK", 0.6)
    import socket
    slow = socket.create_connection(("127.0.0.1", door.port), timeout=10)
    began = time.monotonic()
    try:
        for piece in (b"CONNECT code.example.org:443 HTTP/1.1\r\n", b"X-One: 1\r\n", b"X-Two: 2\r\n", b"X-Three: 3\r\n",
                      b"X-Four: 4\r\n", shows, b"\r\n"):
            slow.sendall(piece)
            time.sleep(0.25)                # each piece well within the time; all of them together, not
        assert slow.recv(64) == b""
    except OSError:
        pass                                # closed on us while still sending: the same answer
    assert time.monotonic() - began < 5
    slow.close()
    monkeypatch.setattr(reader._Door, "ASK", 5.0)
    assert _in_a_moment(lambda: door._held == [] and door._now == 0)    # each one forgotten when it ended
    assert far.reached == 0
    # the declared host, port 443, with the word: carried both ways to the chosen address
    sock, head = _knock(door.port, b"CONNECT Code.Example.org:443 HTTP/1.1\r\n" + shows + b"\r\n")
    assert head == b"HTTP/1.1 200 Connection established\r\n\r\n"
    sock.sendall(b"hello")
    assert sock.recv(16) == b"HELLO"
    assert far.reached == 1 and len(door._held) == 2 and door._now == 1
    sock.close()
    assert _in_a_moment(lambda: door._held == [] and door._now == 0)
    # an address that cannot be reached is said to git as such
    def nowhere(self, far_socket):
        raise OSError("nothing there")
    monkeypatch.setattr(reader._Door, "_dial", nowhere)
    sock, head = _knock(door.port, ask + shows + b"\r\n")
    assert head.startswith(b"HTTP/1.1 502")
    sock.close()
    assert far.reached == 1


def test_the_door_holds_few_at_a_time_a_bounded_number_in_all_and_closing_it_ends_every_one(doorway, monkeypatch):
    import threading
    way, door, far, shows = doorway["way"], doorway["door"], doorway["far"], doorway["shows"]
    ask = b"CONNECT code.example.org:443 HTTP/1.1\r\n" + shows + b"\r\n"
    monkeypatch.setattr(reader._Door, "AT_ONCE", 2)
    one, head_one = _knock(door.port, ask)
    two, head_two = _knock(door.port, ask)
    assert head_one.startswith(b"HTTP/1.1 200") and head_two.startswith(b"HTTP/1.1 200")
    assert _in_a_moment(lambda: far.reached == 2)
    three, head_three = _knock(door.port, ask)                          # no room: closed at once, nothing asked
    assert head_three == b"" and far.reached == 2 and door._now == 2
    three.close()
    started = time.monotonic()
    way.done()                                                          # closing ends the two that were open
    assert time.monotonic() - started < 5
    for sock in (one, two):
        sock.settimeout(5)
        try:
            assert sock.recv(16) == b""
        except OSError:
            pass                                                        # ended from the other side: as good
        sock.close()
    assert door._held == [] and door._now == 0 and door._listener.fileno() == -1
    assert not door._server.is_alive() and not [t for t in door._threads if t.is_alive()]

    # a bounded number in all, whoever asks and whatever for
    monkeypatch.setattr(reader._Door, "IN_ALL", 3)
    way.arguments(doorway["url"])
    door = way._door
    for _ in range(3):
        sock, head = _knock(door.port, b"CONNECT code.example.org:443 HTTP/1.1\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 407")
        sock.close()
    assert _in_a_moment(lambda: door._now == 0)
    sock, head = _knock(door.port, b"CONNECT code.example.org:443 HTTP/1.1\r\n\r\n")
    assert head == b"" and door._ever == 3
    sock.close()

    # one still on its way to the address is given up when the door is closed, not waited for
    monkeypatch.setattr(reader._Door, "IN_ALL", 64)
    way.arguments(doorway["url"])
    door = way._door
    shows = b"Proxy-Authorization: Basic " + __import__("base64").b64encode(
        way.environment()["GIT_CONFIG_VALUE_0"].split("//", 1)[1].rsplit("@", 1)[0].encode("ascii")) + b"\r\n"
    on_its_way = threading.Event()
    real_select = reader.select.select

    def never_there(read, write, failed, wait):
        if write:                                                       # the connection being made: not yet
            on_its_way.set()
            time.sleep(min(wait, 0.05))
            return [], [], []
        return real_select(read, write, failed, wait)
    monkeypatch.setattr(reader.select, "select", never_there)
    reached = far.reached
    got = {}

    def ask_and_wait():
        got["sock"], got["head"] = _knock(door.port, b"CONNECT code.example.org:443 HTTP/1.1\r\n" + shows + b"\r\n")
    asking = threading.Thread(target=ask_and_wait)
    asking.start()
    assert on_its_way.wait(10)
    assert _in_a_moment(lambda: len(door._held) == 2)                   # held before it is connected
    started = time.monotonic()
    way.done()
    assert time.monotonic() - started < 5
    asking.join(10)
    assert not asking.is_alive() and got["head"] == b""                 # no answer: it was never there
    got["sock"].close()
    assert door._held == [] and door._now == 0 and not [t for t in door._threads if t.is_alive()]
    assert far.reached in (reached, reached + 1)                        # the stand-in may have seen it arrive; nobody used it


def test_git_itself_goes_through_the_door_with_the_word_and_shows_it_nowhere(world, monkeypatch, tmp_path):
    """The git of this machine, given what an older one is given: it reaches the stand-in, which only
    whoever shows the word can, and the word is in none of what git writes or this reader reports."""
    from src import outbound_fetch
    far = _StandIn(says=b"this is no origin\n")       # plain words where git expects a handshake: it gives up at once
    made = []

    class Remembered(reader._Door):
        def __init__(self, host, address):
            super().__init__(host, address)
            made.append(self)
    monkeypatch.setattr(reader, "_Door", Remembered)
    monkeypatch.setattr(Remembered, "PORT", far.port)
    monkeypatch.setattr(reader, "_version", (2, 34))
    monkeypatch.setattr(outbound_fetch, "classify_destination",
                        lambda u, **kw: (outbound_fetch.ZONE_PUBLIC, [ipaddress.ip_address("127.0.0.1")]))
    trace = tmp_path / "trace.txt"
    way = reader.Https()
    try:
        with pytest.raises(reader.Refused) as refusal:                  # the stand-in is no origin: it speaks no TLS
            reader.open_origin("https://code.example.org/team/widgets", str(world["ws"]), str(world["store"]),
                               transport=way, trace=str(trace))
    finally:
        far.stop()
    assert made and far.reached >= 1                                    # git got there, so it showed the word
    assert all(door._closed.is_set() and door._held == [] for door in made) and way._door is None
    written = "".join(p.read_text(encoding="utf-8", errors="replace")
                      for p in (trace, tmp_path / "trace.txt.packet") if p.exists())
    assert "code.example.org" in written                                # the trace is there, and it is git's
    for door in made:
        assert door._word not in written and door._word not in str(refusal.value)


def test_what_a_door_opened_for_a_request_is_closed_with_it_however_it_ends(world):
    class Counting(Local):
        asked = closed = 0

        def arguments(self, url):
            type(self).asked += 1
            return super().arguments(url)

        def done(self):
            type(self).closed += 1
    door = Counting(world["url"])
    origin = reader.open_origin(world["url"], str(world["ws"]), str(world["store"]), transport=door)
    assert origin.status == "verified" and Counting.asked == Counting.closed >= 1
    closed = Counting.closed
    origin.budget = reader.Budget(operations=origin.operations)       # nothing left: refused before anything runs
    with pytest.raises(reader.Refused):
        origin._git(["fetch", "--quiet", world["url"]], network=True)
    assert Counting.closed == closed + 1
    origin._git(["rev-parse", "--git-dir"])                             # a read asks nothing of any door
    assert Counting.closed == closed + 1
