"""procedure_tools.py -- the `procedures_*` tools and `page_fields`, thin executors over `src/procedures/ops.py`.

The owner, the folder and the gate come from the turn, never from the call.
"""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict, Optional


def executor(tool: str) -> Callable[[Any, Optional[Dict[str, Any]]], Awaitable[Dict[str, Any]]]:
    async def execute(content: Any, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from src.procedures import ProcedureError, ops
        from src.procedures.trace import note_page

        if isinstance(content, dict):
            args = dict(content)
        else:
            text = str(content or "").strip()
            try:
                args = json.loads(text) if text.startswith("{") else {"query" if tool == "procedures_list" else "id": text} if text else {}
            except ValueError as exc:
                return {"error": f"{tool}: the arguments are not valid JSON ({exc})", "exit_code": 1}
        ctx = ctx or {}
        try:
            out = await ops.call(tool, args, owner=str(ctx.get("owner") or ""), ctx=ctx)
        except ProcedureError as exc:
            return {"error": str(exc), "exit_code": 1, "error_class": exc.code}
        if tool == "page_fields":
            document = out.pop("document", "")
            note_page(out.get("url") or "", document)
            return {"output": ops.render(tool, out), "untrusted_content": True, "exit_code": 0 if out.get("ok") else 1,
                    **({} if out.get("ok") else {"error": out.get("error")})}
        stopped = tool == "procedures_run" and out.get("state") == "failed"
        ask = {}
        if tool == "procedures_run" and out.get("state") == "paused" and out.get("approval"):
            ask = {"ask_user": out["approval"], "approval_required": True}
        ran = {"procedure_run": {"run_id": out["run_id"], "state": out["state"]}} if tool == "procedures_run" else {}
        return {"output": ops.render(tool, out), **ran, "exit_code": 1 if stopped else 0, **ask}
    return execute


def handlers() -> Dict[str, Any]:
    from src.procedures.ops import TOOLS
    return {name: executor(name) for name in TOOLS}
