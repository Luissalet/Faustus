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
import re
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
_IMPORTED = re.compile(
    r"""(?:\bimport|\bexport)\s+(?:[^'";]*?\sfrom\s*)?['"]([^'"]+)['"]"""
    r"""|\bimport\(\s*['"]([^'"]+)['"]\s*\)|\brequire\(\s*['"]([^'"]+)['"]\s*\)""")
_NOT_CODE = (".css", ".svg", ".png", ".jpg", ".json", ".woff2", ".md")


def _is_drawing(package: str) -> bool:
    return any(package == name or package.startswith(name + "-") for name in _DRAWING)


def _module_file(base: Path):
    names = [base] + [base.with_name(base.name + ext) for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs")]
    names += [base / ("index" + ext) for ext in (".ts", ".tsx", ".js")]
    return next((name for name in names if name.is_file()), None)


def _package_of(spec: str) -> str:
    return "/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]


def _named_packages(text: str) -> set:
    """The packages one module's own imports name."""
    specs = [next(group for group in found.groups() if group) for found in _IMPORTED.finditer(text)]
    return {_package_of(spec) for spec in specs if not spec.startswith((".", "@studio/"))}


def _reached_packages(entry: Path, source_root: Path) -> dict:
    """Every package a module reaches, through however many of the
    application's own modules, each with the chain of files that leads to
    it. An import of the application's own code that cannot be followed is
    an error: the walk must not go blind without saying so."""
    reached: dict = {}
    seen = set()
    queue = [(entry, [entry.name])]
    while queue:
        path, chain = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        for found in _IMPORTED.finditer(path.read_text(encoding="utf-8")):
            spec = next(group for group in found.groups() if group).split("?", 1)[0]
            own = spec.startswith(".") or spec.startswith("@studio/")
            if not own:
                reached.setdefault(_package_of(spec), chain)
                continue
            if spec.endswith(_NOT_CODE):
                continue
            target = _module_file(source_root / spec[len("@studio/"):] if spec.startswith("@studio/") else path.parent / spec)
            assert target is not None, f"{path.name} imports {spec}, which was not found: the walk cannot follow it"
            queue.append((target.resolve(), chain + [target.name]))
    return reached


def test_no_svg_drawing_dependency_was_added():
    """CONTRATO_CMP_W2.md's own limit on PlanGraph: 'grafo SVG propio, sin
    dependencia nueva'. The plan graph draws its own SVG: no library that
    draws graphs or diagrams may be reached from it, directly or through any
    module of the application in between. What the application carries for
    another purpose is not the plan graph's while the plan graph does not
    reach it; no library is exempt from the list."""
    source_root = _REPO / "studio" / "src"
    reached = _reached_packages(source_root / "screens" / "workflows" / "PlanGraph.tsx", source_root)
    assert "react" in reached, reached      # the walk did read the component
    for package, chain in reached.items():
        assert not _is_drawing(package), f"the plan graph reaches {package} through {' -> '.join(chain)}"
    pkg = json.loads((_REPO / "package.json").read_text(encoding="utf-8"))
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    carried = sorted(name for name in deps if _is_drawing(name))
    # Each one the application carries is imported by some module of its own, which the walk above did not reach.
    for name in carried:
        users = [f.name for f in source_root.rglob("*.ts*") if name in _named_packages(f.read_text(encoding="utf-8"))]
        assert users, f"{name} is a dependency that nothing imports: it was added without a use"


def test_a_renderer_behind_an_adapter_is_still_reached(tmp_path):
    """The walk follows the application's own modules: a renderer two
    modules away, loaded on demand, is found with the chain that leads to it."""
    (tmp_path / "deep").mkdir()
    (tmp_path / "PlanGraph.tsx").write_text("import { useMemo } from 'react';\nimport { draw } from './adapter';\n", encoding="utf-8")
    (tmp_path / "adapter.ts").write_text("export { draw } from '@studio/deep';\nimport './look.css';\n", encoding="utf-8")
    (tmp_path / "deep" / "index.ts").write_text(
        "import { line } from 'd3-shape';\nexport const draw = async () => (await import('mermaid')).default;\n", encoding="utf-8")
    reached = _reached_packages(tmp_path / "PlanGraph.tsx", tmp_path)
    assert reached["mermaid"] == ["PlanGraph.tsx", "adapter.ts", "index.ts"] and "d3-shape" in reached
    assert [name for name in reached if _is_drawing(name)] == ["d3-shape", "mermaid"]
    assert not _is_drawing("react") and not _is_drawing("d3fake") and _is_drawing("d3")
    (tmp_path / "adapter.ts").write_text("export { draw } from './gone';\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="cannot follow"):
        _reached_packages(tmp_path / "PlanGraph.tsx", tmp_path)


def test_plan_graph_svg_carries_its_guard_exemption():
    src = (_REPO / "studio" / "src" / "screens" / "workflows" / "PlanGraph.tsx").read_text(encoding="utf-8")
    assert "<svg" in src
    assert "guard-ok:" in src


def test_routing_is_registered_server_side_too():
    app_py = (_REPO / "app.py").read_text(encoding="utf-8")
    assert '@app.get("/workflows")' in app_py
    routes_ts = (_REPO / "studio" / "src" / "shell" / "routes.ts").read_text(encoding="utf-8")
    assert "/workflows" in routes_ts
