from src.upstream_hint import audit_addendum, published_project, upstream_note


def _git(tmp_path):
    (tmp_path / ".git").mkdir()


def test_a_published_python_package_is_recognised(tmp_path):
    _git(tmp_path)
    (tmp_path / "setup.cfg").write_text("[metadata]\nname = Django\nversion = 4.1\n", encoding="utf-8")
    assert published_project(str(tmp_path)) == "Django"
    assert "`Django`" in upstream_note("Django") and "fix commit" in upstream_note("Django")
    assert audit_addendum("Django").startswith("\n6.")


def test_pyproject_and_package_json_names(tmp_path):
    _git(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires=[]\n[project]\nname = "astropy"\n', encoding="utf-8")
    assert published_project(str(tmp_path)) == "astropy"
    (tmp_path / "pyproject.toml").unlink()
    (tmp_path / "package.json").write_text('{"name": "@scope/lib", "version": "1.0.0"}', encoding="utf-8")
    assert published_project(str(tmp_path)) == "@scope/lib"


def test_private_or_untracked_projects_get_no_hint(tmp_path):
    (tmp_path / "setup.py").write_text("from setuptools import setup\nsetup(name='thing')\n", encoding="utf-8")
    assert published_project(str(tmp_path)) == ""  # not a git work tree
    _git(tmp_path)
    assert published_project(str(tmp_path)) == "thing"
    (tmp_path / "setup.py").unlink()
    (tmp_path / "package.json").write_text('{"name": "app", "private": true}', encoding="utf-8")
    assert published_project(str(tmp_path)) == ""
    assert upstream_note("") == "" and audit_addendum("") == ""


def test_audit_insists_when_no_call_reached_upstream():
    from src.upstream_hint import looked_upstream

    local = [{"role": "assistant", "tool_calls": [
        {"function": {"name": "bash", "arguments": '{"command": "grep -rn passwd django/"}'}}]}]
    assert looked_upstream(local) is False
    note = audit_addendum("Django", looked_upstream(local))
    assert note.startswith("\n6.") and "none of your tool calls" in note
    remote = local + [{"role": "assistant", "tool_calls": [
        {"function": {"name": "bash", "arguments": '{"command": "curl -s https://api.github.com/search/issues?q=32732"}'}}]}]
    assert looked_upstream(remote) is True
    assert "If you have not yet" in audit_addendum("Django", looked_upstream(remote))
    web = [{"role": "assistant", "tool_calls": [{"function": {"name": "web_search", "arguments": {"q": "django 32732"}}}]}]
    assert looked_upstream(web) is True
    assert looked_upstream([{"role": "assistant", "tool_calls": [
        {"function": {"name": "bash", "arguments": '{"command": "curl http://localhost:8000/health"}'}}]}]) is False