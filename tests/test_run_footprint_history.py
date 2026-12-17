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
    assert len(facts) == 1 and tip[:10] in facts[0] and "can no longer be reached" in facts[0]
    note = run_footprint.history_addendum(facts)
    assert "history changed" in note and "reflog" in note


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
