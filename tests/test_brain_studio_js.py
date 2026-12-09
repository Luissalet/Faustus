"""tests/test_brain_studio_js.py — docs/ui build contract, "Lot D".

The Brain screen (a markdown-vault note app inside Faustus) is mostly JSX —
a three-pane layout, a canvas graph, an editor — but its two independent
pieces of pure logic (`lib/wikilinks.ts`'s wikilink parsing/rewriting and
quick-switcher fuzzy match, and `adapters/brain.ts`'s shape guards, which
have to tolerate the exact `/api/brain` contract Lot C builds separately)
are exercised directly, the same way `tests/test_studio_markdown_js.py`
exercises `lib/markdown.ts` and `tests/test_l99_studio_topology_js.py`
checks a mostly-JSX lot by source inspection. No network calls anywhere in
this file.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_CHECK = _REPO / "studio" / "checks" / "brain.check.mjs"
_HAS_NODE = shutil.which("node") is not None


@pytest.mark.skipif(not _HAS_NODE, reason="node needed")
def test_brain_checks_pass():
    proc = subprocess.run(
        ["node", str(_CHECK)], capture_output=True, text=True,
        encoding="utf-8", cwd=str(_REPO), timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ok brain" in proc.stdout
    assert "FAIL" not in proc.stdout


def test_the_files_this_lot_owns_exist():
    for rel in (
        "studio/src/screens/Brain.tsx",
        "studio/src/screens/brain.css",
        "studio/src/screens/brain/Explorer.tsx",
        "studio/src/screens/brain/NoteView.tsx",
        "studio/src/screens/brain/NoteMarkdown.tsx",
        "studio/src/screens/brain/Properties.tsx",
        "studio/src/screens/brain/RightPanel.tsx",
        "studio/src/screens/brain/EntityPanel.tsx",
        "studio/src/screens/brain/GraphView.tsx",
        "studio/src/screens/brain/graphSim.ts",
        "studio/src/screens/brain/QuickSwitcher.tsx",
        "studio/src/screens/brain/SettingsDrawer.tsx",
        "studio/src/screens/brain/CentralMemory.tsx",
        "studio/src/screens/brain/TrashPanel.tsx",
        "studio/src/screens/brain/SyncBar.tsx",
        "studio/src/adapters/brain.ts",
        "studio/src/lib/wikilinks.ts",
    ):
        assert (_REPO / rel).exists(), f"missing {rel}"


def test_adapters_brain_has_an_api_error_and_no_direct_fetch_in_screens():
    """Every read goes through `adapters/brain.ts`'s `ApiError`, and no
    screen component calls `fetch` on its own — same guard the topology and
    context lots already carry, kept here for this lot's own files."""
    brain_ts = (_REPO / "studio" / "src" / "adapters" / "brain.ts").read_text(encoding="utf-8")
    assert "ApiError" in brain_ts

    for rel in (
        "studio/src/screens/Brain.tsx",
        "studio/src/screens/brain/Explorer.tsx",
        "studio/src/screens/brain/NoteView.tsx",
        "studio/src/screens/brain/RightPanel.tsx",
        "studio/src/screens/brain/EntityPanel.tsx",
        "studio/src/screens/brain/GraphView.tsx",
        "studio/src/screens/brain/graphSim.ts",
        "studio/src/screens/brain/QuickSwitcher.tsx",
        "studio/src/screens/brain/SettingsDrawer.tsx",
        "studio/src/screens/brain/CentralMemory.tsx",
        "studio/src/screens/brain/TrashPanel.tsx",
        "studio/src/screens/brain/SyncBar.tsx",
        "studio/src/screens/brain/Properties.tsx",
        "studio/src/screens/brain/NoteMarkdown.tsx",
    ):
        text = (_REPO / rel).read_text(encoding="utf-8")
        assert "fetch(" not in text, f"{rel} must call the adapter, not fetch() directly"


def test_no_forbidden_names_in_this_lots_own_files():
    """The build contract's hard rule: no other product/app/company name,
    anywhere in code, comments or CSS — checked here for the files this lot
    owns specifically (the repo-wide sweep is a separate, slower test)."""
    forbidden = ("obsidian", "notion", "roam research", "logseq", "evernote", "onenote")
    for rel in (
        "studio/src/screens/Brain.tsx",
        "studio/src/screens/brain.css",
        "studio/src/adapters/brain.ts",
        "studio/src/lib/wikilinks.ts",
    ):
        text = (_REPO / rel).read_text(encoding="utf-8").lower()
        for name in forbidden:
            assert name not in text, f"{rel} names a product ({name})"


def test_wikilinks_module_has_no_dom_or_network_dependency():
    """Pure logic only: this is what lets `brain.check.mjs` bundle and run
    it under plain node, no jsdom, no fetch mock."""
    text = (_REPO / "studio" / "src" / "lib" / "wikilinks.ts").read_text(encoding="utf-8")
    for banned in ("document.", "window.", "fetch(", "from 'react'", "useState(", "useEffect("):
        assert banned not in text, f"lib/wikilinks.ts should stay pure logic (found {banned!r})"


def test_graphsim_module_has_no_dom_or_network_dependency():
    """The live force layout's math (`graphSim.ts`) stays pure logic too —
    what lets `brain.check.mjs` exercise it under plain node, same as
    `wikilinks.ts` and `lib/graph.ts`'s own deterministic `layout()`."""
    text = (_REPO / "studio" / "src" / "screens" / "brain" / "graphSim.ts").read_text(encoding="utf-8")
    for banned in ("document.", "window.", "fetch(", "requestAnimationFrame(", "from 'react'", "useState(", "useEffect("):
        assert banned not in text, f"graphSim.ts should stay pure logic (found {banned!r})"


def test_routes_and_shell_registration():
    routes_ts = (_REPO / "studio" / "src" / "shell" / "routes.ts").read_text(encoding="utf-8")
    assert "'/brain'" in routes_ts, "routes.ts should list /brain in SERVER_ROUTES"
    assert "label: 'Brain'" in routes_ts, "routes.ts should carry a Brain tool entry"

    app_shell = (_REPO / "studio" / "src" / "shell" / "AppShell.tsx").read_text(encoding="utf-8")
    # The Brain screen lives under Library > Knowledge (3a0d7c08): /brain is a route of
    # the Knowledge screen, which lazy-loads the Brain screen itself.
    assert '<Route path="/brain" element={<KnowledgeScreen />} />' in app_shell
    knowledge = (_REPO / "studio" / "src" / "screens" / "library" / "Knowledge.tsx").read_text(encoding="utf-8")
    assert "import('../Brain')" in knowledge, "Knowledge.tsx should lazy-load the Brain screen"
    assert "pathname === '/brain' ? <BrainScreen />" in knowledge
    assert "pathname.startsWith('/brain')" in app_shell, "the Brain screen should get the wide-screen layout"


def test_i18n_es_has_the_brain_label():
    es_tsv = (_REPO / "docs" / "ui" / "i18n" / "es.tsv").read_text(encoding="utf-8")
    assert "\nBrain\tCerebro\n" in es_tsv or es_tsv.startswith("Brain\tCerebro\n"), (
        "docs/ui/i18n/es.tsv should translate the 'Brain' label to 'Cerebro'"
    )


def test_central_memory_section_is_wired_into_the_vault_settings():
    """The "Central memory" section (one row per shadow lane) lives in the
    vault settings drawer, saves each lane through the existing
    `PUT /api/brain/settings` and reads its counters from the status's
    `mopple_lanes`; the four lanes and their settings are named once, in the
    adapter."""
    drawer = (_REPO / "studio" / "src" / "screens" / "brain" / "SettingsDrawer.tsx").read_text(encoding="utf-8")
    assert "<CentralMemory />" in drawer
    section = (_REPO / "studio" / "src" / "screens" / "brain" / "CentralMemory.tsx").read_text(encoding="utf-8")
    for needed in ("saveLaneBackend", "loadStatus", "laneAttention", "IntersectionObserver", "role=\"status\"", "htmlFor={selectId}"):
        assert needed in section, f"CentralMemory.tsx should use {needed}"
    adapter = (_REPO / "studio" / "src" / "adapters" / "brain.ts").read_text(encoding="utf-8")
    assert "centralMemoryLanesFrom(r.mopple_lanes)" in adapter
    for setting in ("brain_backend", "memory_backend", "rag_backend", "context_backend"):
        assert f"'{setting}'" in adapter, f"adapters/brain.ts should name {setting}"
