"""teach_tools.py -- the `teach_task` tool, a thin executor over `src/teach_mode/ops.py`."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional


class TeachTaskTool:
    async def execute(self, content: Any, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from src.procedures import ProcedureError
        from src.teach_mode import ops
        try:
            args = dict(content) if isinstance(content, dict) else json.loads(str(content or "{}").strip() or "{}")
        except ValueError as exc:
            return {"error": f"teach_task: the arguments are not valid JSON ({exc})", "exit_code": 1}
        try:
            out = await ops.call(args, owner=str((ctx or {}).get("owner") or ""))
        except ProcedureError as exc:
            return {"error": str(exc), "exit_code": 1, "error_class": exc.code}
        result: Dict[str, Any] = {"output": ops.render(out), "untrusted_content": True, "exit_code": 0}
        if "pairs" in out:
            result["lesson"] = {"id": out["id"], "state": out["state"], "url": f"/teach?lesson={out['id']}"}
        return result
