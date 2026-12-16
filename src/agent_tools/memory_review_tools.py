"""memory_review_tools.py -- the `memory_review` tool executor.

    memory_review  read  {view?, limit?, item_id?, status?, claim?, evidence?}

A thin executor over `src/memory_review.py`: memory items whose concrete claims are not in the evidence they cite,
and pairs of items that contradict each other. Owner-scoped from the turn's context, never from the call. Read-only:
the person settles a conflict in the Memory screen.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional


def _args(content: Any) -> Dict[str, Any]:
    if isinstance(content, dict):
        return dict(content)
    text = str(content or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"view": text}
    return dict(parsed) if isinstance(parsed, dict) else {"view": str(parsed)}


class MemoryReviewTool:
    async def execute(self, content: Any, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from src import memory_review

        args = _args(content)
        owner = str((ctx or {}).get("owner") or "")
        try:
            report = await asyncio.to_thread(
                memory_review.review, owner, view=args.get("view") or "all", limit=args.get("limit"),
                item_id=args.get("item_id"), status=args.get("status") or "open",
                claim=args.get("claim"), evidence=args.get("evidence"))
        except memory_review.MemoryReviewError as exc:
            return {"error": str(exc), "exit_code": 1, "error_class": "memory_review.bad_args"}
        return {"output": memory_review.render(report), "report": report, "exit_code": 0}
