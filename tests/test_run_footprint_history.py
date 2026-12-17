"""What a run took out of a repository's history, told from its references."""
import subprocess

import pytest

from src import run_footprint


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    for n in (1, 2, 3):
        (tmp_path / "notes.txt").write_text(f"version {n}\n", encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-q", "-m", f"v{n}")
    _git(tmp_path, "tag", "kept")
    return tmp_path


def test_new_commits_branches_and_a_change_of_branch_take_nothing_out(repo):
    run_footprint.remember("hist-1", str(repo))
    (repo / "notes.txt").write_text("version 4\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "v4")
    _git(repo, "checkout", "-q", "-b", "side")
    assert run_footprint.history_changes("hist-1", str(repo)) == []
    assert run_footprint.history_addendum([]) == ""


def test_a_commit_dropped_from_every_branch_is_named(repo):
    _git(repo, "tag", "-d", "kept")
    tip = _git(repo, "rev-parse", "HEAD")
    run_footprint.remember("hist-2", str(repo))
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    facts = run_footprint.history_changes("hist-2", str(repo))
    assert len(facts) == 1 and tip[:10] in facts[0] and "no branch or tag reaches it" in facts[0]
    note = run_footprint.history_addendum(facts)
    assert "history changed" in note and "reflog" in note and "other writers" in note


def test_a_commit_another_reference_still_holds_is_not_lost(repo):
    run_footprint.remember("hist-3", str(repo))
    _git(repo, "reset", "-q", "--hard", "HEAD~1")      # the tag `kept` still points at the earlier tip
    assert run_footprint.history_changes("hist-3", str(repo)) == []


def test_a_reference_that_was_there_and_is_gone_is_named(repo):
    run_footprint.remember("hist-4", str(repo))
    _git(repo, "tag", "-d", "kept")
    facts = run_footprint.history_changes("hist-4", str(repo))
    assert facts and "refs/tags/kept" in facts[0]


def test_a_folder_without_a_repository_claims_nothing(tmp_path):
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    run_footprint.remember("hist-5", str(tmp_path))
    assert run_footprint.history_changes("hist-5", str(tmp_path)) is None
    assert run_footprint.history_changes("hist-unknown", str(tmp_path)) is None


def test_what_cannot_be_read_is_not_reported_as_lost(repo, monkeypatch):
    _git(repo, "tag", "-d", "kept")
    run_footprint.remember("hist-6", str(repo))
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    real = run_footprint._git

    def unreadable(root, *args, **kw):
        if args[:1] == ("rev-list",):
            return type("P", (), {"returncode": 128, "stdout": "", "stderr": "fatal: unable to read"})()
        return real(root, *args, **kw)
    monkeypatch.setattr(run_footprint, "_git", unreadable)
    assert run_footprint.history_changes("hist-6", str(repo)) == []


def test_only_references_that_moved_or_went_are_looked_into(repo, monkeypatch):
    for n in range(14):
        _git(repo, "branch", f"still-{n:02d}", "HEAD~2")
    _git(repo, "tag", "-d", "kept")
    tip = _git(repo, "rev-parse", "HEAD")
    run_footprint.remember("hist-7", str(repo))
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    asked = []
    real = run_footprint._git

    def counting(root, *args, **kw):
        if args[:1] == ("rev-list",):
            asked.append(args[3])
        return real(root, *args, **kw)
    monkeypatch.setattr(run_footprint, "_git", counting)
    facts = run_footprint.history_changes("hist-7", str(repo))
    assert asked == [tip] and len(facts) == 1 and tip[:10] in facts[0]


def test_a_commit_purged_from_the_repository_is_told_apart_from_one_merely_unreferenced(repo):
    _git(repo, "tag", "-d", "kept")
    tip = _git(repo, "rev-parse", "HEAD")
    run_footprint.remember("hist-8", str(repo))
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    _git(repo, "reflog", "expire", "--expire=now", "--all")
    _git(repo, "gc", "-q", "--prune=now")
    facts = run_footprint.history_changes("hist-8", str(repo))
    assert len(facts) == 1 and tip[:10] in facts[0] and "no longer in the repository" in facts[0]


def test_an_annotated_tag_stands_for_the_commit_it_points_to(repo):
    _git(repo, "tag", "-d", "kept")
    _git(repo, "tag", "-a", "release", "-m", "release")
    run_footprint.remember("hist-9", str(repo))
    _git(repo, "tag", "-d", "release")              # the tag goes; its commit is still the branch tip
    facts = run_footprint.history_changes("hist-9", str(repo))
    assert len(facts) == 1 and "refs/tags/release" in facts[0]
