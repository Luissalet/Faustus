"""What Studio says while the model is not there, in which language, and what the pulse takes for work."""
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_READY = shutil.which("node") is not None and (_REPO / "node_modules" / "esbuild" / "lib" / "main.js").exists()


@pytest.mark.skipif(not _READY, reason="node + node_modules/esbuild needed")
@pytest.mark.parametrize("check", ["model-away", "status-pulse"])
def test_the_check_passes(check):
    done = subprocess.run(["node", f"studio/checks/{check}.check.mjs"], cwd=_REPO, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
