"""A test server reads rooms from its own stores, never from a shared Hub.

Run in a child process so that replacing the binding step does not leak
into the process running the tests.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

_PROBE = """
import asyncio, json
from src import shared_coordination
from src.hoard_link import _famsvc
before = shared_coordination.configure

def never(*args, **kwargs):
    raise AssertionError("the shared Hub was asked: " + repr(args[:2]))

# Whatever would reach the Hub fails loudly from here on: binding, reading its configuration, any call.
shared_coordination._hub_post = never
shared_coordination._transport = never
_famsvc.call_tool = never
from tests.eval.local_coordination import install
install()

class Coordinator:
    store = "the local store"

coordinator = Coordinator()
status = shared_coordination.configure(coordinator)
resumed = shared_coordination.resume_import(coordinator)
resumed_async = asyncio.run(shared_coordination.resume_import_async(coordinator))
print(json.dumps({"replaced": shared_coordination.configure is not before, "store": coordinator.store,
                  "status": status, "resume": resumed, "resume_async": resumed_async,
                  "pending": shared_coordination._pending}))
"""


def test_the_binding_step_leaves_the_local_stores_in_charge(tmp_path):
    env = {**os.environ, "ODYSSEUS_DATA_DIR": str(tmp_path), "PYTHONUTF8": "1"}
    proc = subprocess.run([sys.executable, "-c", _PROBE], cwd=str(REPO), env=env, capture_output=True,
                          encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr                    # nothing asked the Hub, or it would have raised
    seen = json.loads(proc.stdout.strip().splitlines()[-1])
    assert seen["replaced"] and seen["store"] == "the local store"          # the coordinator keeps its own store
    assert seen["status"] == {"ok": True, "authority": "legacy-local", "bound": False, "pending_import": False}
    assert seen["resume"] == seen["status"] and seen["resume_async"] == seen["status"] and seen["pending"] is False
    assert not (tmp_path / "coordination-binding.json").exists()            # and no binding was recorded


def test_asking_the_hub_would_have_been_seen(tmp_path):
    """The control: with the step NOT replaced, the same probe does reach for the Hub and fails."""
    probe = _PROBE.replace("from tests.eval.local_coordination import install\ninstall()\n", "")
    assert probe != _PROBE
    env = {**os.environ, "ODYSSEUS_DATA_DIR": str(tmp_path), "PYTHONUTF8": "1"}
    proc = subprocess.run([sys.executable, "-c", probe], cwd=str(REPO), env=env, capture_output=True,
                          encoding="utf-8", timeout=120, check=False)
    assert proc.returncode != 0 and "the shared Hub was asked" in proc.stderr


def test_the_test_server_is_the_application_with_that_step_replaced():
    harness = (REPO / "tests" / "eval" / "harness.py").read_text(encoding="utf-8")
    assert '"tests.eval.isolated_server:app"' in harness and '"app:app"' not in harness
    entry = (REPO / "tests" / "eval" / "isolated_server.py").read_text(encoding="utf-8")
    assert entry.index("install()") < entry.index("from app import app")      # in place before the lifespan can run
