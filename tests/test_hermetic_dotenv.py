"""The checkout's own .env never configures the test process (tests/conftest.py).

app.py calls load_dotenv() at import. On a machine whose .env said
AUTH_ENABLED=false, every test that ran after an `import app` on the same
xdist worker saw auth turned off, so owner-scope and 401/403 tests failed only
under xdist. These pin the guard so the leak cannot come back.
"""
import importlib.util
import os
import subprocess
import sys

import dotenv
import pytest


def test_discovery_load_is_a_no_op(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("FAUSTUS_HERMETIC_PROBE=leaked\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FAUSTUS_HERMETIC_PROBE", raising=False)
    assert dotenv.load_dotenv() is False
    assert dotenv.load_dotenv(encoding="utf-8-sig") is False
    assert "FAUSTUS_HERMETIC_PROBE" not in os.environ


def test_the_checkout_env_by_explicit_path_is_a_no_op(monkeypatch):
    from pathlib import Path
    checkout_env = Path(__file__).resolve().parents[1] / ".env"
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    assert dotenv.load_dotenv(str(checkout_env)) is False
    assert dotenv.load_dotenv(checkout_env) is False
    assert os.environ.get("AUTH_ENABLED") is None


def test_importing_markitdown_leaves_the_environment_alone(tmp_path):
    if importlib.util.find_spec("markitdown") is None:
        pytest.skip("optional document converter is not installed")

    env_file = tmp_path / ".env"
    env_file.write_text("AUTH_ENABLED=false\nFAUSTUS_DOTENV_PROBE=leaked\n", encoding="utf-8")
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "false"}
    env.pop("AUTH_ENABLED", None)
    env.pop("FAUSTUS_DOTENV_PROBE", None)
    # A fresh interpreter exercises the first import with the real dotenv
    # loader. Point just the dependency's discovery at a synthetic file.
    script = """
import os
import sys
import dotenv
from src.markitdown_runtime import load_markitdown

dotenv.find_dotenv = lambda *args, **kwargs: sys.argv[1]
load_markitdown()()
assert "AUTH_ENABLED" not in os.environ
assert "FAUSTUS_DOTENV_PROBE" not in os.environ
assert os.environ["PYTHON_DOTENV_DISABLED"] == "false"
"""
    subprocess.run([sys.executable, "-c", script, str(env_file)], env=env, check=True, timeout=60)


def test_explicit_path_still_loads(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("FAUSTUS_HERMETIC_PROBE=explicit\n", encoding="utf-8")
    monkeypatch.delenv("FAUSTUS_HERMETIC_PROBE", raising=False)
    try:
        assert dotenv.load_dotenv(str(env_file)) is True
        assert os.environ["FAUSTUS_HERMETIC_PROBE"] == "explicit"
    finally:
        os.environ.pop("FAUSTUS_HERMETIC_PROBE", None)


def test_importing_app_does_not_turn_auth_off(monkeypatch):
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    import app  # noqa: F401  (its import-time load_dotenv is the old leak)
    from src.owner_identity import auth_disabled
    assert os.environ.get("AUTH_ENABLED") is None
    assert auth_disabled() is False
