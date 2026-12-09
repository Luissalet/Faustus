"""Run Studio checks that cover current user-facing contracts."""
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_NODE = shutil.which("node")


@pytest.mark.skipif(_NODE is None, reason="Node.js is required for Studio checks")
@pytest.mark.parametrize("check", [
    "autonomy-preset",
    "creator-model-explorer",
    "large-message",
    "library-knowledge",
    "mcp-docs-presets",
    "navigation",
    "pwa",
])
def test_studio_check(check):
    script = _REPO / "studio" / "checks" / f"{check}.check.mjs"
    result = subprocess.run(
        [_NODE, "--experimental-strip-types", str(script)],
        cwd=_REPO,
        encoding="utf-8",
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
