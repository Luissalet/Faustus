"""Where a workspace says its source is published is read from declarations only, and never guessed."""
import subprocess

import pytest

from src import project_origin as po

REPO = "https://code.example.org/team/widgets"


def _write(root, name, text):
    (root / name).write_text(text, encoding="utf-8")


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.mark.parametrize("raw,expected", [
    ("https://code.example.org/team/widgets", REPO),
    ("https://code.example.org/team/widgets.git", REPO),
    ("https://code.example.org/team/widgets/", REPO),
    ("git+https://code.example.org/team/widgets.git", REPO),
    ("git@code.example.org:team/widgets.git", REPO),
    ("ssh://git@code.example.org/team/widgets.git", REPO),
    ("HTTPS://Code.Example.ORG/team/widgets", REPO),
])
def test_the_ways_one_repository_is_written_read_as_the_same_address(raw, expected):
    assert po.normalise(raw) == expected


@pytest.mark.parametrize("raw", [
    "https://someone:secret@code.example.org/team/widgets",   # credentials are never carried
    "https://token@code.example.org/team/widgets",
    "https://code.example.org:8443/team/widgets",             # a port of its own
    "https://code.example.org/team/widgets?ref=main",
    "https://code.example.org/team/widgets#readme",
    "https://10.1.2.3/team/widgets",                          # an address by number
    "https://localhost/team/widgets",                         # no dot: not a public name
    "https://code.example.org/",                              # nothing after the host
    "https://code.example.org/team/../widgets",
    "file:///srv/git/widgets.git",
    "/srv/git/widgets.git",
    "team/widgets",
    "forge:team/widgets",
    "https://code.example.org/team/wid gets",
    "",
    None,
    42,
])
def test_an_address_that_is_not_plainly_a_repository_is_refused_not_repaired(raw):
    assert po.normalise(raw) is None


def test_nothing_declared_is_nothing_known(tmp_path):
    _write(tmp_path, "README.md", f"Widgets\n\nSource: {REPO}\n")          # prose proves nothing
    _write(tmp_path, "notes.txt", "git clone https://code.example.org/other/thing.git\n")
    (tmp_path / "widgets").mkdir()                                         # nor does a folder's name
    assert po.identify(str(tmp_path)) == po.Identity("none")
    assert po.identify("") == po.Identity("none")
    assert po.identify(str(tmp_path / "missing")) == po.Identity("none")


@pytest.mark.parametrize("name,text,field", [
    ("pyproject.toml", f'[project]\nname = "widgets"\n[project.urls]\nDocumentation = "https://docs.example.org/widgets/latest"\n'
                       f'"Source Code" = "{REPO}"\n', "project.urls.Source Code"),
    ("pyproject.toml", f'[tool.poetry]\nname = "widgets"\nrepository = "{REPO}.git"\n', "tool.poetry.repository"),
    ("setup.cfg", f"[metadata]\nname = widgets\nurl = https://widgets.example.org/\nproject_urls =\n"
                  f"    Tracker = https://code.example.org/team/widgets/issues\n    Source = {REPO}\n", "metadata.project_urls.Source"),
    ("setup.py", "from setuptools import setup\nsetup(\n    name='widgets',\n    url='https://widgets.example.org/',\n"
                 f"    project_urls={{'Tracker': 'https://code.example.org/team/widgets/issues', 'Source': '{REPO}'}},\n)\n",
     "setup(project_urls=).Source"),
    ("package.json", f'{{"name": "widgets", "repository": {{"type": "git", "url": "git+{REPO}.git"}}}}', "repository"),
    ("package.json", f'{{"name": "widgets", "repository": "{REPO}"}}', "repository"),
    ("Cargo.toml", f'[package]\nname = "widgets"\nrepository = "{REPO}"\n', "package.repository"),
    ("go.mod", "module code.example.org/team/widgets\n\ngo 1.22\n", "module"),
])
def test_a_source_field_of_a_packaging_format_establishes_the_repository(tmp_path, name, text, field):
    _write(tmp_path, name, text)
    found = po.identify(str(tmp_path))
    assert (found.status, found.url) == ("established", REPO)
    assert [(c.declared_in, c.field, c.kind) for c in found.candidates if c.kind == "declared"] == [(name, field, "declared")]


def test_a_tracker_a_documentation_link_or_a_dependency_is_not_the_source(tmp_path):
    _write(tmp_path, "pyproject.toml",
           '[project]\nname = "widgets"\ndependencies = ["gears @ git+https://code.example.org/other/gears.git"]\n'
           '[project.urls]\nTracker = "https://code.example.org/team/widgets/issues"\n'
           'Documentation = "https://docs.example.org/widgets/latest"\nChangelog = "https://code.example.org/team/widgets/releases"\n')
    _write(tmp_path, "package.json", '{"name": "widgets", "bugs": "https://code.example.org/team/widgets/issues", '
                                     '"dependencies": {"gears": "git+https://code.example.org/other/gears.git"}}')
    assert po.identify(str(tmp_path)).status == "none"


def test_a_home_page_is_only_a_possibility_and_a_site_is_not_even_that(tmp_path):
    _write(tmp_path, "setup.cfg", f"[metadata]\nname = widgets\nurl = {REPO}\n")
    found = po.identify(str(tmp_path))
    assert (found.status, found.url) == ("possible", REPO)
    _write(tmp_path, "setup.cfg", "[metadata]\nname = widgets\nurl = https://widgets.example.org/\n")
    assert po.identify(str(tmp_path)).status == "none"
    _write(tmp_path, "setup.cfg", "[metadata]\nname = widgets\nurl = https://example.org/widgets\n")
    assert po.identify(str(tmp_path)).status == "none"


def test_setup_py_is_read_through_its_syntax_and_never_run(tmp_path):
    marker = tmp_path / "ran.txt"
    _write(tmp_path, "setup.py",
           f"from setuptools import setup\nopen({str(marker)!r}, 'w').write('x')\n"
           f"setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n")
    assert po.identify(str(tmp_path)).status == "established"
    assert not marker.exists()


@pytest.mark.parametrize("body", [
    f"URL = '{REPO}'\nsetup(name='widgets', project_urls={{'Source': URL}})\n",               # computed, not written
    f"setup(name='widgets', project_urls=dict(Source='{REPO}'))\n",
    f"setup(name='widgets', project_urls={{'Source': '{REPO}'}}, **extra)\n",                  # may be replaced
    f"setup(name='widgets', project_urls={{'Source': '{REPO}'}})\nsetup(name='other')\n",      # which call?
    f"# setup(project_urls={{'Source': '{REPO}'}})\nprint('Source: {REPO}')\n",               # a comment, a string
    "setup(name='widgets', project_urls={'Source': 'https://code.example.org/' + NAME})\n",
    "def broken(:\n",
])
def test_setup_py_that_does_not_plainly_write_the_address_tells_nothing(tmp_path, body):
    _write(tmp_path, "setup.py", "from setuptools import setup\n" + body)
    assert po.identify(str(tmp_path)).status == "none"


@pytest.mark.parametrize("name,text", [
    ("package.json", f'{{"name": "widgets", "private": true, "repository": "{REPO}"}}'),
    ("pyproject.toml", f'[project]\nname = "widgets"\nclassifiers = ["Private :: Do Not Upload"]\n[project.urls]\nSource = "{REPO}"\n'),
    ("setup.cfg", f"[metadata]\nname = widgets\nclassifiers =\n    Private :: Do Not Upload\nproject_urls =\n    Source = {REPO}\n"),
    ("setup.py", f"from setuptools import setup\nsetup(name='widgets', classifiers=['Private :: Do Not Upload'], "
                 f"project_urls={{'Source': '{REPO}'}})\n"),
    ("Cargo.toml", f'[package]\nname = "widgets"\npublish = false\nrepository = "{REPO}"\n'),
])
def test_what_a_private_manifest_declares_is_not_used(tmp_path, name, text):
    _write(tmp_path, name, text)
    found = po.identify(str(tmp_path))
    assert (found.status, found.url, found.private_in) == ("private", "", (name,))


@pytest.mark.parametrize("first,second", [("pyproject.toml", "package.json"), ("package.json", "pyproject.toml")])
def test_a_private_manifest_is_not_overruled_by_a_home_page_elsewhere_in_either_order(tmp_path, first, second):
    texts = {"package.json": f'{{"name": "widgets", "private": true, "repository": "{REPO}"}}',
             "pyproject.toml": f'[project]\nname = "widgets"\n[project.urls]\nHomepage = "{REPO}"\n'}
    _write(tmp_path, first, texts[first])
    _write(tmp_path, second, texts[second])
    assert po.identify(str(tmp_path)).status == "private"


def test_a_private_tooling_manifest_beside_a_manifest_that_names_the_source(tmp_path):
    # the package of one ecosystem kept off its registry, in a project whose other manifest names its repository
    _write(tmp_path, "package.json", '{"name": "widgets", "private": true, "devDependencies": {"lint": "^1.0.0"}}')
    _write(tmp_path, "setup.cfg", f"[metadata]\nname = widgets\nproject_urls =\n    Source = {REPO}\n")
    found = po.identify(str(tmp_path))
    assert (found.status, found.url, found.private_in) == ("established", REPO, ("package.json",))


def test_two_different_repositories_named_means_none_is_chosen(tmp_path):
    _write(tmp_path, "pyproject.toml", f'[project]\nname = "widgets"\n[project.urls]\nSource = "{REPO}"\n')
    _write(tmp_path, "package.json", '{"name": "widgets", "repository": "https://code.example.org/other/widgets"}')
    found = po.identify(str(tmp_path))
    assert (found.status, found.url) == ("ambiguous", "")
    assert {c.url for c in found.candidates} == {REPO, "https://code.example.org/other/widgets"}


def test_the_same_repository_named_twice_is_one(tmp_path):
    _write(tmp_path, "pyproject.toml", f'[project]\nname = "widgets"\n[project.urls]\nSource = "{REPO}.git"\n')
    _write(tmp_path, "package.json", '{"name": "widgets", "repository": "git@CODE.example.org:team/widgets.git"}')
    assert po.identify(str(tmp_path)).status == "established"


def test_remotes_of_the_workspace_are_read_and_a_fork_beside_its_source_is_ambiguous(tmp_path):
    _git(tmp_path, "init", "-q")
    assert po.identify(str(tmp_path)).status == "none"
    _git(tmp_path, "remote", "add", "origin", "git@code.example.org:team/widgets.git")
    found = po.identify(str(tmp_path))
    assert (found.status, found.url) == ("established", REPO)
    assert [(c.declared_in, c.field, c.kind) for c in found.candidates] == [(".git/config", "remote.origin.url", "remote")]
    _git(tmp_path, "remote", "add", "upstream", "https://code.example.org/makers/widgets.git")
    assert po.identify(str(tmp_path)).status == "ambiguous"


def test_a_remote_with_credentials_or_on_a_local_path_is_not_a_published_source(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "remote", "add", "origin", "https://someone:secret@code.example.org/team/widgets.git")
    _git(tmp_path, "remote", "add", "backup", "/srv/git/widgets.git")
    found = po.identify(str(tmp_path))
    assert found.status == "none"
    assert "secret" not in repr(found)


@pytest.mark.parametrize("name,text", [
    ("pyproject.toml", "[project\nname = "),
    ("package.json", "{not json"),
    ("package.json", "[1, 2, 3]"),
    ("setup.cfg", "no section header\nurl = x\n"),
    ("Cargo.toml", "[package\n"),
    ("go.mod", "go 1.22\n"),
    ("pyproject.toml", '[project]\nurls = "not a table"\n[tool]\npoetry = 3\n'),
])
def test_a_manifest_that_does_not_parse_or_has_another_shape_tells_nothing(tmp_path, name, text):
    _write(tmp_path, name, text)
    assert po.identify(str(tmp_path)).status == "none"


def test_a_manifest_too_large_or_not_text_is_not_read(tmp_path):
    _write(tmp_path, "package.json", '{"repository": "%s", "pad": "%s"}' % (REPO, "x" * po.MAX_BYTES))
    assert po.identify(str(tmp_path)).status == "none"
    (tmp_path / "package.json").write_bytes(b'{"repository": "' + REPO.encode() + b'", "x": "\xff\xfe"}')
    assert po.identify(str(tmp_path)).status == "none"


def test_the_case_of_a_path_is_not_assumed_away(tmp_path):
    _write(tmp_path, "pyproject.toml", f'[project]\nname = "widgets"\n[project.urls]\nSource = "{REPO}"\n')
    _write(tmp_path, "package.json", '{"name": "widgets", "repository": "https://CODE.example.org/Team/Widgets"}')
    assert po.identify(str(tmp_path)).status == "ambiguous"


@pytest.mark.parametrize("text", [
    f"import setuptools\nsetuptools.setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"from distutils.core import setup\nif __name__ == '__main__':\n    setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
])
def test_the_packaging_librarys_setup_called_as_a_statement_is_read(tmp_path, text):
    _write(tmp_path, "setup.py", text)
    assert po.identify(str(tmp_path)).status == "established"


@pytest.mark.parametrize("text", [
    f"setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",                                                   # from nowhere
    f"from tools import setup\nsetup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",                           # another library's
    f"from setuptools import setup\nsetup = other\nsetup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",       # bound again
    f"from setuptools import setup\ndef setup(**kw):\n    pass\nsetup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"from setuptools import setup\nif False:\n    setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",       # not a statement of the module
    f"from setuptools import setup\ndef main():\n    setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"from setuptools import setup\nclass B:\n    def run(self):\n        self.setup(project_urls={{'Source': '{REPO}'}})\n",
    f"from setuptools import setup\nresult = setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"import setuptools as st\nst.setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"try:\n    from setuptools import setup\nexcept ImportError:\n    from distutils.core import setup\n"
    f"setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"from setuptools import setup\nsetup(name='widgets', project_urls={{'Source': '{REPO}', 'Source': 'https://code.example.org/other/thing'}})\n",
    f"from setuptools import setup\nsetup(name='widgets', project_urls={{'Source': '{REPO}', 'source': '{REPO}'}})\n",
    f"from setuptools import setup\nsetup('widgets', project_urls={{'Source': '{REPO}'}})\n",
])
def test_a_setup_call_that_is_not_plainly_the_packaging_librarys_tells_nothing(tmp_path, text):
    _write(tmp_path, "setup.py", text)
    assert po.identify(str(tmp_path)).status == "none"


def test_a_label_or_an_option_written_twice_tells_nothing(tmp_path):
    _write(tmp_path, "setup.cfg", f"[metadata]\nname = widgets\nproject_urls =\n    Source = {REPO}\n"
                                  "    Source = https://code.example.org/other/thing\n")
    assert po.identify(str(tmp_path)).status == "none"
    _write(tmp_path, "setup.cfg", f"[metadata]\nname = widgets\nurl = {REPO}\nurl = https://code.example.org/other/thing\n")
    assert po.identify(str(tmp_path)).status == "none"


@pytest.mark.parametrize("text", [
    f'{{"name": "widgets", "private": true, "private": false, "repository": "{REPO}"}}',
    f'{{"name": "widgets", "repository": "{REPO}", "repository": "https://code.example.org/other/thing"}}',
])
def test_a_manifest_whose_own_marking_is_written_twice_is_taken_as_private(tmp_path, text):
    _write(tmp_path, "package.json", text)
    found = po.identify(str(tmp_path))
    assert (found.status, found.url, found.private_in) == ("private", "", ("package.json",))


@pytest.mark.parametrize("private_file,private_text,other_file,other_text", [
    ("setup.cfg", "[metadata]\nname = widgets\nclassifiers =\n    Private :: Do Not Upload\n",
     "setup.py", f"from setuptools import setup\nsetup(name='widgets', project_urls={{'Source': '{REPO}'}})\n"),
    ("setup.py", "from setuptools import setup\nsetup(name='widgets', classifiers=['Private :: Do Not Upload'])\n",
     "pyproject.toml", f'[project]\nname = "widgets"\n[project.urls]\nSource = "{REPO}"\n'),
    ("pyproject.toml", '[project]\nname = "widgets"\nclassifiers = ["Private :: Do Not Upload"]\n',
     "setup.cfg", f"[metadata]\nname = widgets\nproject_urls =\n    Source = {REPO}\n"),
])
def test_the_manifests_of_one_package_are_private_together(tmp_path, private_file, private_text, other_file, other_text):
    _write(tmp_path, private_file, private_text)
    _write(tmp_path, other_file, other_text)
    found = po.identify(str(tmp_path))
    assert (found.status, found.url, found.private_in) == ("private", "", (private_file,))


def test_a_manifest_that_is_a_link_out_of_the_workspace_is_not_read(tmp_path):
    outside = tmp_path / "outside"
    inside = tmp_path / "inside"
    outside.mkdir()
    inside.mkdir()
    _write(outside, "package.json", f'{{"name": "widgets", "repository": "{REPO}"}}')
    try:
        (inside / "package.json").symlink_to(outside / "package.json")
    except (OSError, NotImplementedError):
        pytest.skip("links cannot be made here")
    assert po.identify(str(inside)).status == "none"
    (inside / "sub").mkdir()
    _write(inside / "sub", "Cargo.toml", f'[package]\nname = "widgets"\nrepository = "{REPO}"\n')
    (inside / "Cargo.toml").symlink_to(inside / "sub" / "Cargo.toml")
    assert po.identify(str(inside)).status == "none"                     # nor one that lives deeper than the top folder


@pytest.mark.parametrize("text", [
    # an argument written twice parses but would not run: the last one must not win quietly
    f"from setuptools import setup\nsetup(name='widgets', classifiers=['Private :: Do Not Upload'], classifiers=[], "
    f"project_urls={{'Source': '{REPO}'}})\n",
    f"from setuptools import setup\nsetup(name='widgets', project_urls={{'Source': 'https://code.example.org/other/thing'}}, "
    f"project_urls={{'Source': '{REPO}'}})\n",
    f"setup(name='widgets', project_urls={{'Source': '{REPO}'}})\nfrom setuptools import setup\n",                # called before it is imported
    f"import setuptools\nsetuptools.setup = other\nsetuptools.setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"import setuptools\ndel setuptools.setup\nsetuptools.setup(name='widgets', project_urls={{'Source': '{REPO}'}})\n",
    f"setuptools.setup(name='widgets', project_urls={{'Source': '{REPO}'}})\nimport setuptools\n",
])
def test_a_setup_call_whose_meaning_or_arguments_are_in_doubt_tells_nothing(tmp_path, text):
    _write(tmp_path, "setup.py", text)
    assert po.identify(str(tmp_path)).status == "none"
