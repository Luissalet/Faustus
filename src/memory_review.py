"""src/memory_review.py — what in the learned memory deserves a second look.

Two read-only reports that until now only the Memory screen could open, put
behind one function so the agent (``memory_review``), the memory MCP server
and any other caller read exactly the same thing:

* **grounding** (``src/memory_grounding.py``): items whose concrete claims
  (numbers, dates, quotes, names, URLs) do not appear in the evidence the
  item cites.
* **conflicts** (``src/memory_conflicts.py``): pairs of items that contradict
  each other and nobody has settled, with both texts.

``view="check"`` applies the grounding rules to a claim and evidence given by
the caller, so a draft can be checked against its source before it is saved.

Deterministic, owner-scoped, and it never edits, resolves or deletes: keeping
one side of a conflict stays with the person (Memory screen) or with the tools
that already change memory.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

VIEWS = ("all", "grounding", "conflicts", "check")
CONFLICT_STATUSES = ("open", "suggested", "superseded", "kept_new", "kept_old", "kept_both")
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
#: Items read for the grounding pass, whatever number of findings is returned.
_SCAN_ITEMS = 2000
_TEXT_CHARS = 400


class MemoryReviewError(ValueError):
    """A bad argument, worded for whoever made the call."""


def _clip(text: Any, limit: int = _TEXT_CHARS) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def _limit(value: Any) -> int:
    try:
        return max(1, min(MAX_LIMIT, int(value or DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        raise MemoryReviewError("limit must be a whole number") from None


def grounding_report(owner: str, *, limit: int = DEFAULT_LIMIT, item_id: str = "") -> Dict[str, Any]:
    """Items with claims their own evidence does not back, worst first."""
    from src import memory_grounding

    report = memory_grounding.lint(owner=owner, limit=_SCAN_ITEMS)
    findings = report["findings"]
    if item_id:
        findings = [f for f in findings if f["id"].startswith(item_id)]
    return {
        "total": len(findings), "checked_items": report["checked_items"],
        "without_evidence": report["unverifiable"], "items": report["total_items"],
        "findings": [{**f, "text": _clip(f["text"])} for f in findings[:limit]],
    }


def conflicts_report(owner: str, *, limit: int = DEFAULT_LIMIT, item_id: str = "",
                     status: str = "open") -> Dict[str, Any]:
    """Unsettled contradictions with both texts and when each side was written."""
    from src import memory_conflicts, memory_engine as engine

    if status not in CONFLICT_STATUSES:
        raise MemoryReviewError("status must be one of: " + ", ".join(CONFLICT_STATUSES))
    rows = memory_conflicts.list_conflicts(owner=owner, status=status, limit=_SCAN_ITEMS)
    if item_id:
        rows = [r for r in rows if str(r.get("new_id") or "").startswith(item_id)
                or str(r.get("old_id") or "").startswith(item_id)]
    out: List[Dict[str, Any]] = []
    for row in rows[:limit]:
        newer = engine.get_item(row.get("new_id")) or {}
        older = engine.get_item(row.get("old_id")) or {}
        out.append({
            "id": row.get("id"), "reason": row.get("reason"), "detail": _clip(row.get("detail")),
            "probability": memory_conflicts.probability_of(row.get("detail")),
            "newer": {"id": row.get("new_id"), "text": _clip(newer.get("text")),
                      "updated_at": newer.get("updated_at", "")},
            "older": {"id": row.get("old_id"), "text": _clip(older.get("text")),
                      "updated_at": older.get("updated_at", "")},
            "created_at": row.get("created_at"),
        })
    return {"total": len(rows), "status": status, "conflicts": out}


def review(owner: Optional[str], *, view: str = "all", limit: Any = None, item_id: Any = "",
           status: str = "open", claim: Any = "", evidence: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """The requested report(s). Raises ``MemoryReviewError`` on a bad argument."""
    view = str(view or "all").strip().lower()
    if view not in VIEWS:
        raise MemoryReviewError("view must be one of: " + ", ".join(VIEWS))
    if view == "check":
        from src import memory_grounding

        texts = [evidence] if isinstance(evidence, str) else list(evidence or [])
        texts = [str(t) for t in texts if str(t or "").strip()]
        if not str(claim or "").strip() or not texts:
            raise MemoryReviewError("view=check needs claim and evidence (one or more source texts)")
        return {"view": view, "check": memory_grounding.check_item(str(claim), texts)}
    size, item = _limit(limit), str(item_id or "").strip()
    out: Dict[str, Any] = {"view": view}
    if view in ("all", "grounding"):
        out["grounding"] = grounding_report(str(owner or ""), limit=size, item_id=item)
    if view in ("all", "conflicts"):
        out["conflicts"] = conflicts_report(str(owner or ""), limit=size, item_id=item,
                                            status=str(status or "open").strip().lower())
    return out


def render(report: Dict[str, Any]) -> str:
    """The report as short plain text for a model or a terminal."""
    lines: List[str] = []
    check = report.get("check")
    if check is not None:
        if check["grounded"]:
            return (f"Backed: {check['checked']} concrete claim(s) found in the evidence." if check["checked"]
                    else "Nothing concrete to check (no numbers, dates, quotes, names or links in the claim).")
        return (f"Not backed: {len(check['missing'])} of {check['checked']} concrete claim(s) are missing from the "
                "evidence: " + ", ".join(f"{m['value']} ({m['type']})" for m in check["missing"]))
    grounding = report.get("grounding")
    if grounding is not None:
        lines.append(f"Grounding: {grounding['total']} item(s) with claims their evidence does not back "
                     f"({grounding['checked_items']} checked, {grounding['without_evidence']} without evidence to check).")
        for f in grounding["findings"]:
            missing = ", ".join(f"{m['value']} ({m['type']})" for m in f["missing"][:6])
            lines.append(f"- [{f['id'][:8]}] {f['text']} — not in its evidence: {missing}")
    conflicts = report.get("conflicts")
    if conflicts is not None:
        lines.append(f"Conflicts ({conflicts['status']}): {conflicts['total']}.")
        for c in conflicts["conflicts"]:
            lines.append(f"- [{str(c['id'])[:8]}] newer ({c['newer']['updated_at'][:10]}): {c['newer']['text']}\n"
                         f"  older ({c['older']['updated_at'][:10]}): {c['older']['text']}\n  why: {c['reason']}")
    return "\n".join(lines)


__all__ = ["review", "render", "grounding_report", "conflicts_report", "MemoryReviewError", "VIEWS",
           "CONFLICT_STATUSES"]
