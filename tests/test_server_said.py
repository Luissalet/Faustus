"""The phrases of the server that Studio says in the language of the interface (studio/src/lib/server-said.ts)."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def phrases() -> list[str]:
    source = (ROOT / "studio/src/lib/server-said.ts").read_text(encoding="utf-8").split("const PHRASES", 1)[1].split("];", 1)[0]
    return [m.replace("\\'", "'") for m in re.findall(r"^  '((?:[^'\\]|\\.)*)',$", source, flags=re.M)]


def test_every_phrase_has_its_spanish_with_no_gap_of_its_own():
    table = dict(line.split("\t", 1) for line in (ROOT / "docs/ui/i18n/es.tsv").read_text(encoding="utf-8").splitlines() if "\t" in line)
    found = phrases()
    assert len(found) > 150 and len(found) == len(set(found))
    for key in found:
        assert key in table, key
        assert set(re.findall(r"\{(\w+)\}", table[key])) <= set(re.findall(r"\{(\w+)\}", key)), key


@pytest.mark.skipif(not shutil.which("node") or not (ROOT / "node_modules/esbuild/lib/main.js").exists(), reason="node/esbuild required")
def test_studio_says_them_in_the_language_of_the_interface():
    result = subprocess.run(["node", str(ROOT / "studio/checks/server-said.check.mjs")], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_refused_privilege_reads_as_a_sentence(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from src import auth_helpers
    monkeypatch.setattr(auth_helpers, "require_user", lambda request: "ana")
    manager = SimpleNamespace(get_privileges=lambda user: {"can_use_research": False})
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(auth_manager=manager)))
    with pytest.raises(HTTPException) as refused:
        auth_helpers.require_privilege(request, "can_use_research")
    assert refused.value.detail == "Your account is not allowed to use research."
