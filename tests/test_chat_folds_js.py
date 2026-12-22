"""The transcript's summaries of earlier messages (studio/checks/chat-folds.check.mjs)."""
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_READY = shutil.which("node") and (_REPO / "node_modules" / "esbuild" / "lib" / "main.js").exists()


@pytest.mark.skipif(not _READY, reason="node + node_modules/esbuild needed")
def test_chat_summaries_unfold():
    proc = subprocess.run(["node", str(_REPO / "studio" / "checks" / "chat-folds.check.mjs")],
                          capture_output=True, text=True, encoding="utf-8", cwd=str(_REPO), timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "checks passed" in proc.stdout
