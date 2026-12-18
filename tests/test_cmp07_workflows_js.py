"""tests/test_cmp07_workflows_js.py — CMP-07 (W2-E, CONTRATO_CMP_W2.md).

Runs `studio/checks/workflows.check.mjs` (source inspection of the
`/workflows` screen: `WorkflowsScreen`, `PlanGraph`, `NodeInspector`,
`RunOverlay`, the four new `adapters/topology.ts` functions, and the
routing wiring in `routes.ts`/`AppShell.tsx`/`app.py`) and pins the two
guards CONTRATO_CMP_W2.md calls out by name for this lot: no inline SVG
without a `guard-ok:` exemption, and no new graph-drawing dependency.

`-p no:cacheprovider -W ignore` per COMUN.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_CHECK = _REPO / "studio" / "checks" / "workflows.check.mjs"
_HAS_NODE = shutil.which("node") is not None


@pytest.mark.skipif(not _HAS_NODE, reason="node needed")
def test_workflows_checks_pass():
    proc = subprocess.run(
        ["node", str(_CHECK)], capture_output=True, text=True,
        encoding="utf-8", cwd=str(_REPO), timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ok workflows" in proc.stdout
    assert "FAIL" not in proc.stdout


def test_the_files_this_lot_owns_exist():
    for rel in (
        "studio/src/adapters/topology.ts",
        "studio/src/screens/workflows/WorkflowsScreen.tsx",
        "studio/src/screens/workflows/PlanGraph.tsx",
        "studio/src/screens/workflows/NodeInspector.tsx",
        "studio/src/screens/workflows/RunOverlay.tsx",
        "studio/src/screens/workflows/workflows.css",
        "src/workflows/simulate.py",
        "src/contracts/workflow_iteration.py",
        "docs/design/bounded-workflow-iterations.md",
        "docs/adaptations/decisions/CMP-07.md",
    ):
        assert (_REPO / rel).exists(), f"missing {rel}"


#: Libraries that draw graphs or diagrams. None is singled out: the rule is about what the plan graph reaches.
_DRAWING = ("reactflow", "react-flow-renderer", "d3", "mermaid", "cytoscape", "vis-network")
_WALK = _REPO / "studio" / "checks" / "reached-packages.mjs"
_HAS_BUNDLER = _HAS_NODE and (_REPO / "node_modules" / "esbuild" / "lib" / "main.js").is_file()
_needs_bundler = pytest.mark.skipif(not _HAS_BUNDLER, reason="node and the project's bundler are required")


def _is_drawing(package: str) -> bool:
    return any(package == name or package.startswith(name + "-") for name in _DRAWING)


def _walk(entry: Path, cwd: Path, tsconfig: str = ""):
    return subprocess.run(["node", str(_WALK), str(entry)] + ([tsconfig] if tsconfig else []),
                          cwd=str(cwd), capture_output=True, encoding="utf-8", timeout=120, check=False)


def _reached_packages(entry: Path, cwd: Path, tsconfig: str = "") -> dict:
    """Every package a module reaches through however many of the
    application's own modules, each with the chain of files that leads to it,
    read from the bundler's own graph of what would be loaded."""
    proc = _walk(entry, cwd, tsconfig)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    found = json.loads(proc.stdout)
    assert found["modules"] >= 1
    return {name: [Path(step).name for step in chain] for name, chain in found["reached"].items()}


@_needs_bundler
def test_no_svg_drawing_dependency_was_added():
    """CONTRATO_CMP_W2.md's own limit on PlanGraph: 'grafo SVG propio, sin
    dependencia nueva'. The plan graph draws its own SVG: no library that
    draws graphs or diagrams may be reached from it, directly or through any
    module of the application in between. What the application carries for
    another purpose is not the plan graph's while the plan graph does not
    reach it; no library is exempt from the list."""
    reached = _reached_packages(_REPO / "studio" / "src" / "screens" / "workflows" / "PlanGraph.tsx", _REPO, "tsconfig.json")
    assert "react" in reached, reached      # the walk did read the component
    for package, chain in reached.items():
        assert not _is_drawing(package), f"the plan graph reaches {package} through {' -> '.join(chain)}"


@_needs_bundler
def test_a_renderer_behind_an_adapter_is_still_reached(tmp_path):
    """The walk follows the application's own modules, by relative path or
    by the project's alias: a renderer two modules away, loaded on demand
    and spelled unusually, is found with the chain that leads to it, and so
    is one imported for a name nothing uses (it would still be loaded). What
    is only mentioned (a comment, a type) is not."""
    (tmp_path / "deep").mkdir()
    (tmp_path / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@studio/*": ["./*"]}}}), encoding="utf-8")
    (tmp_path / "PlanGraph.tsx").write_text(
        "import { useMemo } from 'react';\nimport { draw } from './adapter';\nexport const view = [useMemo, draw];\n", encoding="utf-8")
    (tmp_path / "adapter.ts").write_text(
        "// import 'cytoscape'\nimport type { Core } from 'vis-network';\nimport unused from 'reactflow';\n"
        "export { draw } from '@studio/deep/index';\nexport type Kept = Core;\n", encoding="utf-8")
    (tmp_path / "deep" / "index.ts").write_text(
        "import {line}from 'd3-shape';\nexport const draw = async () => [line, (await import ( 'mermaid' )).default];\n",
        encoding="utf-8")
    reached = _reached_packages(tmp_path / "PlanGraph.tsx", tmp_path, "tsconfig.json")
    assert reached["mermaid"] == ["PlanGraph.tsx", "adapter.ts", "index.ts"] and reached["d3-shape"] == reached["mermaid"]
    assert reached["reactflow"] == ["PlanGraph.tsx", "adapter.ts"]                              # loaded, though its name is unused
    assert sorted(name for name in reached if _is_drawing(name)) == ["d3-shape", "mermaid", "reactflow"]   # not the comment, not the type
    assert "react" in reached and not _is_drawing("react") and not _is_drawing("d3fake") and _is_drawing("d3")
    # an import of the application's own code that cannot be followed ends the walk instead of going unseen,
    # written by path or with the project's alias (which the bundler alone would take for a package)
    for gone in ("./gone", "@studio/not-found"):
        (tmp_path / "adapter.ts").write_text(f"export {{ draw }} from '{gone}';\n", encoding="utf-8")
        failed = _walk(tmp_path / "PlanGraph.tsx", tmp_path, "tsconfig.json")
        assert failed.returncode != 0 and "cannot follow" in failed.stderr, (gone, failed.stdout, failed.stderr)
    # and so does a project file whose aliases cannot be read
    (tmp_path / "tsconfig.json").write_text("{ not json", encoding="utf-8")
    assert _walk(tmp_path / "PlanGraph.tsx", tmp_path, "tsconfig.json").returncode != 0


def test_plan_graph_svg_carries_its_guard_exemption():
    src = (_REPO / "studio" / "src" / "screens" / "workflows" / "PlanGraph.tsx").read_text(encoding="utf-8")
    assert "<svg" in src
    assert "guard-ok:" in src


def test_routing_is_registered_server_side_too():
    app_py = (_REPO / "app.py").read_text(encoding="utf-8")
    assert '@app.get("/workflows")' in app_py
    routes_ts = (_REPO / "studio" / "src" / "shell" / "routes.ts").read_text(encoding="utf-8")
    assert "/workflows" in routes_ts
