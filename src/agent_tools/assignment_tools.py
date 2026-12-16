"""assignment_tools.py -- the `assignment` tool executor.

    assignment  {action: list | get | examples | begin | run | record | amend | keep | reuse, ...}

A thin executor over `src/assignments.py`: a multi-step request kept as a resumable sequence of expected results.
The owner and the scope come from the turn, never from the call.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional


class AssignmentTool:
    async def execute(self, content: Any, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from src import assignments

        if isinstance(content, dict):
            args = dict(content)
        else:
            text = str(content or "").strip()
            try:
                args = json.loads(text) if text.startswith("{") else {"action": text or "list"}
            except ValueError as exc:
                return {"error": f"assignment: the arguments are not valid JSON ({exc})", "exit_code": 1}
        ctx = ctx or {}
        safe = {k: ctx.get(k) for k in ("session_id", "project_id")}
        try:
            result = await asyncio.to_thread(assignments.call, args, owner=str(ctx.get("owner") or ""), ctx=safe)
        except assignments.AssignmentError as exc:
            return {"error": str(exc), "exit_code": 1, "error_class": "assignment.refused"}
        return {"output": assignments.render(result), "assignment": result, "exit_code": 0}
