"""Containers and test extras of the client handoff (src/code_graph/handoff*.py). The engine is a double."""

import importlib
import json
import os


import pytest

from src.code_graph import handoff_containers
from src.code_graph.handoff_containers import Containers


handoff = importlib.import_module("src.code_graph.handoff")  # the package exports a function with this name


class Files:
    def __init__(self, **texts):
        self._texts = {k.replace("__", "."): v for k, v in texts.items()}
        self.paths = sorted(self._texts)

    def text(self, rel):
        return self._texts[rel]

    def lines(self, rel):
        return self._texts[rel].split("\n")


class Engine:
    """Answers docker commands and remembers them."""

    def __init__(self, config=None, state="running 0", services=None):
        self.calls, self.config, self.state, self.services, self.started = [], config or {}, state, services, None

    def __call__(self, cmd, cwd, env, timeout, shell=False):
        self.calls.append(list(cmd))
        out = ""
        if cmd[1] == "version":
            out = "linux\n"
        elif cmd[1] == "inspect":
            out = self.state
        elif "config" in cmd:
            out = json.dumps(self.config)
        elif "up" in cmd:
            with open(cmd[cmd.index("-f") + 1], encoding="utf-8") as handle:
                self.started = json.load(handle)
        elif "ps" in cmd:
            out = "\n".join(json.dumps(s) for s in self.services or [])
        return 0, out, 0.1, False

    def ran(self, *words):
        return [c for c in self.calls if all(w in c for w in words)]


@pytest.fixture()
def check(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff_containers.shutil, "which", lambda name: name)

    def build(engine, answers=True):
        ports = iter(range(41000, 41100))
        return Containers(str(tmp_path), {}, 60, engine, lambda: next(ports),
                          lambda port, deadline: (f"http://127.0.0.1:{port}/", "HTTP 200") if answers else (None, ""))
    return build


def test_the_plan_reads_the_dockerfile_and_the_compose_file():
    files = Files(Dockerfile="FROM python:3.12\nEXPOSE 8000\n", compose__yaml="services: {}\n")
    steps = handoff_containers.plan(files, "My Shop", [{"name": "SHOP_KEY", "required": True}], handoff._step)
    assert [s["command"] for s in steps] == ["docker build -t my-shop .", "docker run --rm -p 8000:8000 -e SHOP_KEY=changeme my-shop",
                                             "docker compose up -d --build"]
    assert steps[1]["evidence"] == "Dockerfile:2"


def test_an_image_is_checked_under_its_own_name_and_removed(check):
    engine = Engine()
    containers = check(engine)
    assert containers.execute({"kind": "docker_build", "dockerfile": "Dockerfile"})["verdict"] == "verified"
    got = containers.execute({"kind": "docker_run", "port": 8000, "env_names": ["SHOP_KEY"]})
    assert got["verdict"] == "verified" and "HTTP 200" in got["reason"]
    run = engine.ran("run", "-d")[0]
    assert "127.0.0.1:41000:8000" in run and "SHOP_KEY=changeme" in run and containers.tag in run
    containers.close()
    assert engine.ran("rm", "-f", containers.tag) and engine.ran("rmi", "-f", containers.tag)


def test_a_container_that_exits_with_an_error_is_failed(check):
    containers = check(Engine(state="exited 3"), answers=False)
    containers.execute({"kind": "docker_build", "dockerfile": "Dockerfile"})
    got = containers.execute({"kind": "docker_run", "port": 8000})
    assert got["verdict"] == "failed" and got["exit_code"] == 3


def test_compose_runs_on_free_ports_with_its_own_names_and_comes_down(check):
    config = {"name": "shop", "services": {"web": {"container_name": "shop-web", "ports": [
        {"target": 80, "published": "8080", "protocol": "tcp"}]}, "db": {"volumes": [{"type": "volume", "source": "data"}]}},
        "volumes": {"data": {"name": "shop_data"}}}
    engine = Engine(config, services=[{"Service": "web", "State": "running"}, {"Service": "db", "State": "running", "Health": "healthy"}])
    containers = check(engine)
    got = containers.execute({"kind": "compose", "compose_file": "compose.yaml"})
    assert got["verdict"] == "verified" and "`web` answered HTTP 200" in got["reason"], got
    web = engine.started["services"]["web"]
    assert web["ports"][0]["published"] == "41000" and "container_name" not in web
    assert "name" not in engine.started["volumes"]["data"] and "name" not in engine.started
    down = engine.ran("down", "-v")[0]
    assert down[down.index("-p") + 1] == containers.tag


@pytest.mark.parametrize("config, words", [
    ({"services": {"db": {}}, "volumes": {"data": {"external": True}}}, "existing volume"),
    ({"services": {"db": {"volumes": [{"type": "bind", "source": os.path.abspath(os.sep), "target": "/host"}]}}}, "outside the repository"),
    ({"services": {"db": {"privileged": True}}}, "privileges"),
])
def test_compose_that_reaches_beyond_the_repository_is_not_started(check, config, words):
    engine = Engine(config)
    got = check(engine).execute({"kind": "compose", "compose_file": "compose.yaml"})
    assert got["verdict"] == "not run" and words in got["reason"] and not engine.ran("up")


@pytest.mark.parametrize("texts, command", [
    ({"pyproject__toml": '[project]\nname = "a"\n[project.optional-dependencies]\ntest = ["pytest"]\n'}, 'pip install ".[test]"'),
    ({"pyproject__toml": '[project]\nname = "a"\n[dependency-groups]\ndev = ["pytest"]\n'}, "pip install --group dev"),
    ({"setup__py": 'setup(extras_require={"test": ["pytest"]})'}, 'pip install ".[test]"'),
    ({"requirements-dev__txt": "pytest\n"}, "pip install -r requirements-dev.txt"),
    ({"requirements__txt": "flask\n"}, None),
])
def test_what_the_tests_need_is_installed_the_way_the_project_declares_it(texts, command):
    assert handoff._test_install(Files(**texts))[0] == command
