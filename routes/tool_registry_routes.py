"""Routes for the tool catalogue (TOOL-01, TOOL-03 partial): read-only
browsing over `src.tool_registry.snapshot()`, plus a dry-run that validates
arguments without ever executing anything.

Auth mirrors the neighbouring MCP routes (`routes/mcp/mcp_routes.py`):
`require_admin` on every endpoint, because the catalogue can include
admin-configured MCP server names when a live manager is attached, the same
information those routes already gate. `owner` is threaded from
`request.state.current_user` into `snapshot(owner=...)`, which narrows the
built-in half of the catalogue through the existing
`tool_security.blocked_tools_for_owner` denylist — the same authority
`agent_loop.py` already consults, not a second one invented here.
"""

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request

from core.middleware import require_admin
from src import tool_router_ops
from src.contracts.base import now_iso
from src.tool_authority import AUTHORITY
from src.tool_footprint import (
    DEFAULT_SIMILARITY,
    DEFAULT_TOP,
    builtin_exposure,
    compare_footprints,
    footprint_report,
    native_twin,
    source_of as footprint_source_of,
)
from src.tool_registry import by_name, catalog_fingerprint, mcp_status_label, snapshot
from src.tool_schemas import repair_tool_arguments, validate_tool_arguments
from src.tool_utils import get_mcp_manager

logger = logging.getLogger(__name__)


def _owner_of(request: Request):
    return getattr(request.state, "current_user", None)


def _mcp_meta_for(descriptor, mcp_manager):
    """Server name/status for one MCP descriptor, or None for a built-in.

    `descriptor.executor` already carries the server id (`mcp:<server_id>`,
    set by `tool_registry._descriptor_for_mcp_tool`) — reading it back out
    here means this module never has to re-derive server ownership of a
    tool name itself."""
    if not descriptor.executor.startswith("mcp:") or mcp_manager is None:
        return None
    server_id = descriptor.executor.split(":", 1)[1]
    raw = mcp_manager.get_server_status(server_id) if server_id else {"status": "disconnected"}
    return {
        "server_id": server_id,
        "status": mcp_status_label(str(raw.get("status") or "")),
        "raw_status": raw.get("status"),
        "error": raw.get("error"),
    }


def _row_summary(descriptor, mcp_manager):
    row = {
        "name": descriptor.name,
        "version": descriptor.version,
        "description": descriptor.description,
        "effect_class": descriptor.effect_class,
        "required_scopes": list(descriptor.required_scopes),
        "timeout_ms": descriptor.timeout_ms,
        "cancellation": descriptor.cancellation,
        "idempotency": descriptor.idempotency,
        "max_output_bytes": descriptor.max_output_bytes,
        "executor": descriptor.executor,
        "mcp": _mcp_meta_for(descriptor, mcp_manager),
    }
    return row


def setup_tool_registry_routes():
    router = APIRouter(prefix="/api/tools")

    @router.get("/catalog")
    def catalog(request: Request, q: str = "", executor: str = ""):
        """The whole catalogue this owner can currently reach, optionally
        filtered by a free-text match over name/description/effect and/or an
        exact executor match ('native' | 'fence' | 'mcp:<server_id>')."""
        require_admin(request)
        mcp_manager = get_mcp_manager()
        rows = snapshot(owner=_owner_of(request), mcp_manager=mcp_manager)

        needle = q.strip().lower()
        if needle:
            rows = [
                d for d in rows
                if needle in d.name.lower()
                or needle in d.description.lower()
                or needle in d.effect_class.lower()
                or any(needle in scope.lower() for scope in d.required_scopes)
            ]
        if executor.strip():
            rows = [d for d in rows if d.executor == executor.strip()]

        return {
            "checked_at": now_iso(),
            "fingerprint": catalog_fingerprint(rows),
            "count": len(rows),
            "tools": [_row_summary(d, mcp_manager) for d in rows],
        }

    def _mcp_server_names() -> dict:
        """MCP server id -> its configured name, for the footprint's labels."""
        try:
            from core.database import McpServer, SessionLocal
            with SessionLocal() as db:
                return {str(r.id): str(r.name or "") for r in db.query(McpServer.id, McpServer.name).all()}
        except Exception:  # noqa: BLE001 - labels are a nicety; ids still identify sources
            return {}

    async def _routing(work, *args, **kwargs):
        try:
            return await asyncio.to_thread(work, *args, **kwargs)
        except tool_router_ops.RouterError as error:
            raise HTTPException(400, str(error)) from error

    @router.post("/route")
    async def route(request: Request, body: dict):
        """Which tools a request needs (src/tool_router.py): {text, before?, app?, item?, limit?}. Runs nothing."""
        require_admin(request)
        return await _routing(tool_router_ops.call, "tool_route", body, _owner_of(request) or "")

    @router.get("/router")
    async def router_status(request: Request):
        """The model that chooses the tools: which one, how many tools it knows, how many solved requests it remembers."""
        require_admin(request)
        return await _routing(tool_router_ops.status)

    @router.post("/router/use")
    async def router_use(request: Request, body: dict):
        """Put a trained model in use: {folder}; without a folder, none."""
        require_admin(request)
        return await _routing(tool_router_ops.use, str(body.get("folder") or ""))

    @router.get("/footprint")
    def footprint(request: Request, model: str = "", top: int = DEFAULT_TOP,
                  similarity: float = DEFAULT_SIMILARITY, source: str = ""):
        """What the catalogue costs in the prompt (src/tool_footprint.py):
        tokens per tool, per source (built-in or each MCP server) and per
        exposure, the heaviest tools, descriptions worth trimming, the same
        short name published by several sources, and near-duplicate
        descriptions. Read-only; measured with the context engine's own
        estimator for `model` (the default one when empty). `source` narrows
        the report to `builtin` or one MCP server id."""
        require_admin(request)
        mcp_manager = get_mcp_manager()
        rows = snapshot(owner=_owner_of(request), mcp_manager=mcp_manager)
        wanted = source.strip()
        if wanted:
            rows = [d for d in rows if footprint_source_of(d.executor) == wanted]
        report = footprint_report(rows, model=model.strip(), top=top, similarity=similarity,
                                  exposure_of=builtin_exposure, hidden_of=native_twin,
                                  labels=_mcp_server_names())
        report["checked_at"] = now_iso()
        report["fingerprint"] = catalog_fingerprint(rows)
        report["mcp_attached"] = mcp_manager is not None
        return report

    @router.post("/footprint/compare")
    def footprint_compare(request: Request, body: dict):
        """Compare two saved tools/list responses without consulting the connected catalogue."""
        require_admin(request)
        try:
            return compare_footprints(body.get("before"), body.get("after"))
        except (ValueError, RecursionError) as error:
            raise HTTPException(422, str(error)) from error

    @router.get("/footprint/turns")
    def footprint_turns(request: Request, session_id: str = "", message_id: str = "", limit: int = 5):
        """What saved turns really offered the model (src/turn_tool_offer.py, OBJ-56): per turn the
        distinct tools and their tokens, totals per source, the heaviest and the cost of each round.
        One message, the last turns of a session, or the newest turns of this user; a turn still
        running in `session_id` comes first marked `running`."""
        require_admin(request)
        from src import turn_tool_offer
        out = turn_tool_offer.report(session_id.strip() or None, message_id=message_id.strip() or None,
                                     limit=limit, owner=None if (session_id or message_id) else _owner_of(request))
        live = turn_tool_offer.peek(session_id.strip()) if session_id.strip() and not message_id.strip() else None
        if live:
            out["turns"].insert(0, {"session_id": session_id.strip(), **live})
            out["count"] = len(out["turns"])
        out["checked_at"] = now_iso()
        return out

    @router.get("/catalog/{name}")
    def catalog_entry(name: str, request: Request):
        """One tool's complete descriptor (including its input schema) plus
        its MCP connection state when it has one."""
        require_admin(request)
        mcp_manager = get_mcp_manager()
        rows = snapshot(owner=_owner_of(request), mcp_manager=mcp_manager)
        descriptor = by_name(rows, name)
        if descriptor is None:
            raise HTTPException(404, f"No tool named {name!r} in the catalogue")
        return {
            "checked_at": now_iso(),
            "tool": descriptor.to_mapping(),
            "mcp": _mcp_meta_for(descriptor, mcp_manager),
        }

    @router.get("/authority")
    def authority(request: Request, family: str = "", origin: str = "", exposure: str = ""):
        """The tool authority (H05/H17): one descriptor per core tool with its
        canonical id, aliases, limits, resources, effects and exposure
        (direct | deferred | code_only). Read-only. MCP tools get their
        descriptors when a server is discovered and are not listed here."""
        require_admin(request)
        import src.agent_tools  # noqa: F401  (registers the built-in tools)
        rows = []
        for name in AUTHORITY.names(family=family.strip() or None, origin=origin.strip() or None):
            summary = AUTHORITY.get(name).summary()
            if exposure.strip() and summary["exposure"] != exposure.strip():
                continue
            summary.pop("parameters", None)
            rows.append(summary)
        by_exposure: dict = {}
        for row in rows:
            by_exposure[row["exposure"]] = by_exposure.get(row["exposure"], 0) + 1
        return {"checked_at": now_iso(), "count": len(rows), "by_exposure": by_exposure, "tools": rows}

    @router.get("/authority/parity")
    def authority_parity(request: Request):
        """The machine-checkable statements the authority makes about itself
        (emitted schema equals what the parser accepts, declared limits are
        applied). An empty `issues` list means every statement holds."""
        require_admin(request)
        import src.agent_tools  # noqa: F401
        from src.agent_tools import TOOL_HANDLERS
        issues = [{"tool": i.tool, "check": i.check, "detail": i.detail}
                  for i in AUTHORITY.parity_report(TOOL_HANDLERS)]
        return {"checked_at": now_iso(), "ok": not issues, "issues": issues}

    @router.get("/authority/{name}")
    def authority_entry(name: str, request: Request):
        """One descriptor by wire name, canonical id or alias."""
        require_admin(request)
        import src.agent_tools  # noqa: F401
        resolution = AUTHORITY.resolve(name)
        if resolution is None:
            raise HTTPException(404, f"No tool named {name!r} in the authority")
        return {"checked_at": now_iso(), "resolved_via": resolution.via, "tool": resolution.tool.summary()}

    @router.post("/catalog/{name}/dry-run")
    async def dry_run(name: str, request: Request):
        """Validate `{"arguments": {...}}` against the tool's own schema —
        wrong type, unknown field, out-of-range enum, path-scope escape — and
        report the bounded repairs `repair_tool_arguments` would apply. Never
        calls `execute_tool_block`, a `TOOL_HANDLERS` entry, or anything else
        that would actually run the tool: this endpoint answers "would this
        call be rejected", nothing more.
        """
        require_admin(request)
        rows = snapshot(owner=_owner_of(request), mcp_manager=get_mcp_manager())
        descriptor = by_name(rows, name)
        if descriptor is None:
            raise HTTPException(404, f"No tool named {name!r} in the catalogue")

        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "Body must be JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "Body must be a JSON object")
        arguments = body.get("arguments", {})
        if not isinstance(arguments, dict):
            raise HTTPException(400, "'arguments' must be a JSON object")

        schema_available = bool(descriptor.input_schema.get("properties")) or bool(descriptor.input_schema)
        errors = validate_tool_arguments(name, arguments)
        repaired, repairs = repair_tool_arguments(name, arguments, errors)
        remaining = validate_tool_arguments(name, repaired) if repairs else errors

        return {
            "tool": name,
            "schema_available": schema_available,
            "ok": len(errors) == 0,
            "errors": [
                {"field": e.field, "kind": e.kind, "detail": e.detail, "seen": e.seen}
                for e in errors
            ],
            "repairs": repairs,
            "repaired_arguments": repaired,
            "remaining_errors": [
                {"field": e.field, "kind": e.kind, "detail": e.detail, "seen": e.seen}
                for e in remaining
            ],
        }

    return router
