"""family_memory_tools.py -- the `family_memory_search` tool executor.

    family_memory_search  read  {query, apps?, kinds?, mode?, match?, order?, since?, limit?}
                                -> compact results (title, app, kind, date, excerpt, URI, locator) + turn sources

A thin executor over `src/family_memory.py`, which holds the scope rule, the deadline, the token budget and the
readable errors. What this tool adds over calling the memory app's own `mopple_recall` through the Hub's MCP
connector (the generic route, which stays as it is): the scope is the chat's (its project, or the active sphere)
and never the model's choice, the answer is held to a token budget, and every result becomes a source of the turn
that Studio draws with its app and opens at the exact place.

Read-only: nothing is written anywhere. The network call runs in a worker thread, so the event loop never waits.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _args(content: Any) -> Dict[str, Any]:
    """Tool content as a dict: JSON text, an already parsed dict, or a bare string taken as the query."""
    if isinstance(content, dict):
        return dict(content)
    text = str(content or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"query": text}
    return dict(parsed) if isinstance(parsed, dict) else {"query": str(parsed)}


class FamilyMemorySearchTool:
    """`family_memory_search`: search the family's central memory in the chat's own scope."""

    async def execute(self, content: Any, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from src import family_memory

        if not family_memory.enabled():
            return {"error": "The family memory search is turned off in Settings (agent_family_memory).",
                    "exit_code": 1, "error_class": "family_memory.disabled"}
        ctx = ctx or {}
        safe_ctx = {k: ctx.get(k) for k in ("owner", "session_id", "project_id")}
        return await asyncio.to_thread(family_memory.search, _args(content), safe_ctx)
