"""Runs studio/checks/family-describe.check.mjs: a bare hoard:// link in a reply shows «app · title» (asked lazily from
GET /api/family/open/describe), while its text and href stay the URI and code is left alone."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parent.parent
_OK = shutil.which("node") is not None and (ROOT / "node_modules" / "happy-dom").exists()


@pytest.mark.skipif(not _OK, reason="node + node_modules/happy-dom needed")
def test_family_describe_check():
    result = subprocess.run(
        ["node", "studio/checks/family-describe.check.mjs"], cwd=ROOT,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "family describe: ALL OK" in result.stdout
