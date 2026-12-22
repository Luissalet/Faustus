"""The copy of a conversation kept on this device never replaces the one on screen (studio/checks/kept-history.check.mjs)."""
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(not (shutil.which("node") and (ROOT / "node_modules" / "esbuild" / "lib" / "main.js").exists()),
                                reason="node + node_modules/esbuild needed")


def test_a_kept_copy_does_not_replace_what_is_on_screen():
    result = subprocess.run(["node", "studio/checks/kept-history.check.mjs"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=90)
    assert result.returncode == 0 and "ALL OK" in result.stdout, result.stdout + result.stderr
