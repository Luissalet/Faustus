"""Runs studio/checks/family-memory.check.mjs: family memory citations in Studio (hoard:// links in the text, the
sources with their app badge, and opening the exact place through /api/family/open)."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parent.parent
_OK = shutil.which("node") is not None and (ROOT / "node_modules" / "happy-dom").exists()


@pytest.mark.skipif(not _OK, reason="node + node_modules/happy-dom needed")
def test_family_memory_check():
    result = subprocess.run(
        ["node", "studio/checks/family-memory.check.mjs"], cwd=ROOT,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "family memory: ALL OK" in result.stdout
