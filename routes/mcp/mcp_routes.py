# routes/mcp_routes.py
"""MCP (Model Context Protocol) server management routes."""
import json
import os
import uuid
import urllib.parse
import html
from pathlib import Path
from typing import Any, List, Optional
from fastapi import APIRouter, Body, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse
import logging
import httpx

from core.database import McpServer, SessionLocal
from core.middleware import require_admin
from core.atomic_io import atomic_write_json
from core.log_safety import redact_secrets
from core.platform_compat import restrict_dir_to_owner
from src.constants import DATA_DIR, MCP_OAUTH_DIR
from src.mcp_manager import (
    McpManager,
    new_server_inherits_env,
    read_stderr_tail,
    server_declared_permissions,
    server_inherits_env,
    stderr_log_path,
)
from src import extension_manifest
from src import security_scan

logger = logging.getLogger(__name__)


def _mcp_oauth_base_dir() -> Path:
    """Directory that may contain OAuth files managed by Faustus."""
    return Path(MCP_OAUTH_DIR).resolve(strict=False)


def _resolve_mcp_oauth_path(raw_path, field_name: str) -> str:
    """Resolve an MCP OAuth path and keep it under DATA_DIR/mcp_oauth."""
    raw = str(raw_path or "").strip()
    if not raw:
        return ""

    base = _mcp_oauth_base_dir()
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = base / path
    resolved = path.resolve(strict=False)

    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise HTTPException(
            400,
            f"Invalid OAuth {field_name}: path must stay under {base}",
        ) from exc
    return str(resolved)


def _sanitize_mcp_oauth_config(oauth_cfg):
    """Return an OAuth config copy with file paths confined to mcp_oauth."""
    if not oauth_cfg:
        return oauth_cfg
    if not isinstance(oauth_cfg, dict):
        return {}
    sanitized = dict(oauth_cfg)
    for field_name in ("keys_file", "token_file"):
        if sanitized.get(field_name):
            sanitized[field_name] = _resolve_mcp_oauth_path(
                sanitized[field_name],
                field_name,
            )
    return sanitized


def _mcp_oauth_token_missing(oauth_cfg, *, strict: bool = True) -> bool:
    """Check token existence without letting legacy bad paths break listing."""
    if not isinstance(oauth_cfg, dict):
        return False
    try:
        token_file = _resolve_mcp_oauth_path(oauth_cfg.get("token_file", ""), "token_file")
    except HTTPException:
        if strict:
            raise
        logger.warning("Ignoring MCP OAuth config with unsafe token_file")
        return True
    return bool(token_file and not os.path.exists(token_file))


def _apply_mcp_oauth_env(env: dict, oauth_cfg) -> None:
    """Pass sanitized Gmail package paths to MCP servers that honor them."""
    if not oauth_cfg or not isinstance(env, dict):
        return
    keys_file = oauth_cfg.get("keys_file")
    token_file = oauth_cfg.get("token_file")
    if keys_file:
        env["GMAIL_OAUTH_PATH"] = keys_file
    if token_file:
        env["GMAIL_CREDENTIALS_PATH"] = token_file


def _review_json_error(status: int, error_class: str, detail: str, **extra) -> JSONResponse:
    body = {"error_class": error_class, "detail": detail}
    body.update(extra)
    return JSONResponse(status_code=status, content=body)


def _security_scan_badge(server_id: str) -> Optional[dict]:
    """The compact `{risk_level, risk_score, critical, high, medium, low}`
    shown next to a server in the MCP list, or None when no scan has run
    yet (a server added before SEC-09, or one this manifest lookup fails
    for)."""
    manifest = extension_manifest.get_manifest(server_id)
    scan = (manifest or {}).get("security_scan")
    if not isinstance(scan, dict):
        return None
    counts = scan.get("counts") or {}
    return {
        "risk_level": scan.get("risk_level", "none"),
        "risk_score": scan.get("risk_score", 0),
        "critical": counts.get("critical", 0),
        "high": counts.get("high", 0),
        "medium": counts.get("medium", 0),
        "low": counts.get("low", 0),
    }


def _load_disabled_map():
    """Load per-server disabled tool sets from DB."""
    db = SessionLocal()
    try:
        disabled_map = {}
        for srv in db.query(McpServer).all():
            if srv.disabled_tools:
                try:
                    names = json.loads(srv.disabled_tools)
                    if names:
                        disabled_map[srv.id] = set(names)
                except (json.JSONDecodeError, TypeError):
                    pass
        return disabled_map
    finally:
        db.close()


def _mcp_oauth_redirect_uri() -> str:
    """Shared callback URL for legacy Google and generic MCP OAuth flows."""
    from src.mcp_oauth import REDIRECT_URI
    return REDIRECT_URI


def _mcp_local_sources(command: Optional[str], args) -> List[List[str]]:
    """What each LOCAL file among `command`/`args` runs -- the "server runs a local file" case
    `security_scan.py`'s module docstring asks for, as opposed to `npx some-package`, which has nothing local
    to scan yet: the file and what it imports, or its folder when its imports cannot be followed."""
    out: List[List[str]] = []
    for tok in [command, *(args or [])]:
        if not tok or not isinstance(tok, str):
            continue
        try:
            if not os.path.isfile(tok):
                continue
            sources = security_scan.reachable_sources(tok, max_files=200)
            if sources is None:
                sources = [os.path.dirname(os.path.abspath(tok)) or tok]
            if sources not in out:
                out.append(sources)
        except OSError:
            continue
    return out


def scan_mcp_server_config(*, name: str, transport: str, command: Optional[str],
                            args, env, tool_descriptions: Optional[List[str]] = None):
    """SEC-09: the static pre-scan for one MCP server -- its command/args
    (a `curl ... | sh` or a suspicious proxy env var in the launch line),
    any local script it runs with what that imports, and, once connected, the
    tool descriptions it advertises (prompt-injection markers). Pure and
    offline -- see `src/security_scan.py`."""
    cmd_text = " ".join([str(command or ""), *[str(a) for a in (args or [])]])
    env_text = "\n".join(f"{k}={v}" for k, v in (env or {}).items())
    results = [security_scan.scan_text(
        f"{name}\n{cmd_text}\n{env_text}", kind="mcp_command", filename="<command>")]
    for sources in _mcp_local_sources(command, args):
        results.append(security_scan.scan_paths(sources, kind="generic", max_files=200))
    for i, desc in enumerate(tool_descriptions or []):
        results.append(security_scan.scan_text(
            str(desc or ""), kind="mcp_tool_description", filename=f"<tool #{i}>"))
    return security_scan.combine_results(results)


def _apply_extension_governance(
    server_id: str, *, name: str, transport: str, command: str,
    args, env, inherits: bool, declared_permissions=None,
) -> dict:
    """TOOL-04 + SEC-08: the one real hook, called from every place in this
    router that installs or changes an MCP server's configuration (currently
    `add_server` — install — and `set_env_mode` — the one existing route that
    changes a server's access to secrets after install), where a manifest is
    actually recorded and a permission decision is actually evaluated.

    Before this lote both `src.extension_manifest.record_install_or_update`
    and `src.security_policy.evaluate`/`ConsentStore` existed but nothing in
    the real create/update flow ever called them — a manifest only got
    written through the separate manual `POST /servers/{id}/manifest` route
    (still there, unchanged, for a caller that wants to declare something
    this flow could not infer). This closes that gap without adding a THIRD
    permission vocabulary: declared permissions stay `{"network", "files",
    "secrets"}` (`extension_manifest`), mapped onto `ToolEffect` only at the
    `security_policy` boundary via `effects_for_declared_permissions`.

    `declared_permissions` un-declared (`None`) falls back to
    `extension_manifest.suggested_permissions` from the server's own
    transport/command/args/env — an admin who never filled in the (still
    optional) permissions form is not left with an empty manifest. `secrets`
    is always forced True when `inherits` is True: a server that gets the
    whole process environment can read every provider key and the internal
    token in it, which IS the "secrets" permission regardless of what else
    was declared.

    Returns `{"manifest", "diff", "quarantined", "declared_permissions",
    "policy_decision"}`.
    """
    from src import security_policy

    args = list(args or [])
    env = dict(env or {})
    permissions = dict(declared_permissions) if declared_permissions else extension_manifest.suggested_permissions(
        transport=transport, command=command or "", args=args, env=env,
    )
    permissions = {k: bool(permissions.get(k)) for k in extension_manifest.PERMISSION_KEYS}
    if inherits:
        permissions["secrets"] = True

    prior = extension_manifest.get_manifest(server_id)
    result = extension_manifest.record_install_or_update(
        server_id, name=name, command=command or "", args=args,
        dependencies=[], permissions=permissions,
    )

    effect_set = security_policy.effects_for_declared_permissions(permissions)
    if prior is None or not result.get("quarantined"):
        # A fresh install has nothing to have escalated FROM (extension_manifest
        # never quarantines one either — see its own module docstring); an
        # update that added no new permission needs no fresh approval. Either
        # way today's declared permissions are the consented baseline.
        security_policy.consent_store.grant(server_id, "*", effect_set)
    decision = security_policy.evaluate(
        list(effect_set), plugin_id=server_id, tool_name="*",
        consents=security_policy.consent_store,
    )

    # SEC-09: the static pre-scan, attached to the SAME manifest the
    # permission diff above is already reviewed through. A CRITICAL finding
    # quarantines the server (when `security_scan_block_critical` is on)
    # exactly like a permission escalation does -- one "pending approval"
    # state the admin sees, lifted only by an explicit override at approval
    # time (POST /servers/{id}/manifest/approve).
    scan = scan_mcp_server_config(name=name, transport=transport, command=command, args=args, env=env)
    extension_manifest.attach_security_scan(server_id, scan.to_dict())
    from src.settings import get_setting
    security_quarantined = False
    if scan.has_critical() and bool(get_setting("security_scan_block_critical", True)) \
            and not extension_manifest.security_scan_already_approved(server_id, scan.to_dict()):
        if not extension_manifest.is_quarantined_for_permissions(server_id):
            extension_manifest.quarantine_for_security(server_id)
        security_quarantined = True

    return {
        **result, "declared_permissions": permissions, "policy_decision": decision.to_dict(),
        "security_scan": scan.to_dict(), "security_scan_quarantined": security_quarantined,
    }


def scan_connected_tools(mcp_manager: Any, server_id: str, *, name: str, transport: str,
                         command: Optional[str], args, env) -> Optional[dict]:
    """SEC-09 after connecting: scan the tool descriptions the server now
    advertises, attach the result to its manifest and quarantine on a
    critical finding, like the install-time scan does for the launch line.
    Before this only the manual `GET …/security-scan` looked at descriptions,
    and nothing in the app called it (security audit 26-09). Never raises."""
    try:
        tool_descriptions = [
            f"{t.get('name', '')}: {t.get('description', '')}"
            for t in _every_tool(mcp_manager) if t.get("server_id") == server_id
        ]
        if not tool_descriptions:
            return None
        scan = scan_mcp_server_config(
            name=name, transport=transport, command=command, args=args, env=env,
            tool_descriptions=tool_descriptions,
        )
        scan_dict = scan.to_dict()
        extension_manifest.attach_security_scan(server_id, scan_dict)
        from src.settings import get_setting
        quarantined = False
        if scan.has_critical() and bool(get_setting("security_scan_block_critical", True)) \
                and extension_manifest.get_manifest(server_id) is not None \
                and not extension_manifest.is_quarantined_for_permissions(server_id) \
                and not extension_manifest.security_scan_already_approved(server_id, scan_dict):
            extension_manifest.quarantine_for_security(server_id)
            quarantined = True
        return {"security_scan": scan_dict, "security_scan_quarantined": quarantined}
    except Exception as exc:  # noqa: BLE001 - a scan failure never breaks connecting
        logger.warning("[mcp] tool-description scan failed for %s: %s", server_id, exc)
        return None


def _every_tool(manager: Any) -> list:
    """Every tool of every server, also the ones listed under another name
    (an app folded into its host): what one server's own page shows."""
    try:
        return manager.get_all_tools(include_aliases=True)
    except TypeError:                       # a manager without aliases
        return manager.get_all_tools()


def _drop_kept_tools(manager: Any, server_id: str, *, forget: bool = False) -> None:
    """A server the user switched off or removed stops offering its tools."""
    drop = getattr(manager, "drop_saved_tools", None)
    if callable(drop):
        drop(server_id)
    if forget:
        from src import mcp_saved_tools
        mcp_saved_tools.forget(server_id)


def setup_mcp_routes(mcp_manager: McpManager):
    """Setup MCP routes with the provided manager."""

    # B-006: built here, not at import time. A module-level router
    # accumulates a copy of every route on each setup call, each closed
    # over a different manager, and lookups then hit whichever copy they
    # happen to find first.
    router = APIRouter(prefix="/api/mcp", tags=["mcp"])

    @router.get("/audit")
    def audit_servers_config(request: Request, include_disabled: bool = True):
        """Hygiene audit of every configured MCP server (src/mcp_config_audit.py):
        plain-text credentials, plain-http remote URLs, packages run without a
        fixed version, whole drives or the user profile handed out as roots,
        servers that inherit the whole environment, shell wrappers and
        duplicates. Read-only and offline; complements the per-server SEC-09
        content scan (GET /servers/{id}/security-scan)."""
        require_admin(request)
        from src.mcp_config_audit import audit_servers, load_configured_servers
        report = audit_servers(load_configured_servers(), include_disabled=include_disabled)
        from datetime import datetime, timezone
        report["checked_at"] = datetime.now(timezone.utc).isoformat()
        return report

    @router.post("/audit/preview")
    def preview_server_config(request: Request, config: dict = Body(...)):
        """Offline advisory for an unsaved server; never starts or saves it."""
        require_admin(request)
        from src.mcp_config_audit import audit_candidate, load_configured_servers
        return audit_candidate(config, load_configured_servers())

    @router.post("/graphql/preview")
    def preview_graphql_connector(request: Request, config: dict = Body(...)):
        """The tools a local GraphQL endpoint would give the assistant, read by introspection (one read-only tool
        per first-level Query field; Mutation fields only with `mutations: true`), plus the server fields
        (command, args, env) that register it through the REST bridge (bridges/rest_mcp). Nothing is saved or started."""
        require_admin(request)
        import sys
        from bridges.rest_mcp import server as rest_bridge
        base_url = str(config.get("base_url") or "").strip()
        path = "/" + str(config.get("path") or "/graphql").strip().lstrip("/")
        mutations = bool(config.get("mutations"))
        if not base_url or not rest_bridge.is_loopback_base_url(base_url):
            raise HTTPException(400, "base_url must be a loopback address (127.0.0.1, localhost or ::1)")
        headers = rest_bridge.parse_extra_headers(config.get("headers"))
        try:
            schema = rest_bridge.fetch_graphql_schema(base_url, headers or None, path)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Could not read the GraphQL schema from {base_url}{path}: {exc}")
        specs, notes = rest_bridge.graphql_to_tools(schema, path, mutations)
        env = {"REST_BASE_URL": base_url.rstrip("/"), "REST_GRAPHQL_PATH": path}
        if mutations:
            env["REST_GRAPHQL_MUTATIONS"] = "1"
        if headers:  # stored with the server's env, like any other MCP server credential
            env["REST_HEADERS"] = json.dumps(headers)
        script = Path(__file__).resolve().parents[2] / "bridges" / "rest_mcp" / "server.py"
        host = urllib.parse.urlsplit(base_url).netloc
        return {
            "tools": [{"name": s["name"], "description": s["description"], "readonly": bool(s["readonly"]),
                       "params": [{"name": m["orig"], "type": m["gql_type"], "required": bool(m["required"])}
                                  for m in s["params"].values()]} for s in specs],
            "notes": notes,
            "fields": {"name": f"GraphQL {host}", "command": sys.executable, "args": json.dumps([str(script)]),
                       "env": json.dumps(env)},
        }

    @router.get("/servers")
    def list_servers(request: Request):
        """List all configured MCP servers with connection status."""
        require_admin(request)
        db = SessionLocal()
        try:
            servers = db.query(McpServer).all()
            result = []
            for srv in servers:
                status = mcp_manager.get_server_status(srv.id)
                oauth_cfg = json.loads(srv.oauth_config) if srv.oauth_config else None
                needs_oauth = False
                if oauth_cfg:
                    needs_oauth = _mcp_oauth_token_missing(oauth_cfg, strict=False)
                disabled_list = json.loads(srv.disabled_tools) if srv.disabled_tools else []
                total_tools = status.get("tool_count", 0)
                result.append({
                    "id": srv.id,
                    "name": srv.name,
                    "transport": srv.transport,
                    "command": srv.command,
                    "args": json.loads(srv.args) if srv.args else [],
                    "env": json.loads(srv.env) if srv.env else {},
                    "url": srv.url,
                    "is_enabled": srv.is_enabled,
                    "status": status.get("status", "disconnected"),
                    "tool_count": total_tools,
                    "disabled_tool_count": len(disabled_list),
                    "enabled_tool_count": max(0, total_tools - len(disabled_list)),
                    "error": status.get("error"),
                    "auth_url": status.get("auth_url"),
                    "has_oauth": oauth_cfg is not None,
                    "needs_oauth": needs_oauth,
                    # Which environment this server's child process gets, and
                    # where its stderr goes (FAUSTUS). Said out loud on every
                    # read so the UI can show the mode instead of the user
                    # having to guess why a server can or cannot see a variable.
                    "inherit_env": server_inherits_env(srv),
                    "env_mode": "inherited" if server_inherits_env(srv) else "minimal",
                    "stderr_log": stderr_log_path(srv.id) if srv.transport == "stdio" else "",
                    # TOOL-04: a pending permission diff, if this server's
                    # manifest has one — read-only here, approved via
                    # POST /servers/{id}/manifest/approve.
                    "manifest_pending_approval": extension_manifest.is_quarantined_for_permissions(srv.id),
                    # SEC-09: the pre-scan badge -- risk level + finding
                    # count, read off the manifest's last-attached scan
                    # (from install, an env-mode change, or a manual
                    # GET .../security-scan re-scan) without re-scanning on
                    # every list call.
                    "security_scan": _security_scan_badge(srv.id),
                    "security_scan_pending_approval": extension_manifest.is_quarantined_for_security(srv.id),
                    # TOOL-04 / SEC-08: what this server's row itself carries
                    # as declared permissions (None for a server no
                    # install/update hook has ever run for yet).
                    "declared_permissions": server_declared_permissions(srv),
                })
            return result
        finally:
            db.close()

    @router.post("/servers")
    async def add_server(
        request: Request,
        name: str = Form(...),
        transport: str = Form("stdio"),
        command: str = Form(None),
        args: str = Form("[]"),
        env: str = Form("{}"),
        url: str = Form(None),
        oauth_file: str = Form(None),
        oauth_config: str = Form(None),
        inherit_env: str = Form(None),
        declared_permissions: str = Form(None),
    ):
        """Add a new MCP server config and attempt connection. Admin-only:
        registering a stdio server is equivalent to executing arbitrary
        binaries on the host.

        `inherit_env` (FAUSTUS): omitted, the default comes from
        `agent_mcp_min_env` — a new third-party server gets the structural
        variables and its own declared env, not every provider API key in the
        app. Servers added before this existed keep the full environment; only
        NEW ones start minimal.

        `declared_permissions` (TOOL-04 / SEC-08): optional JSON
        `{"network", "files", "secrets"}` — the caller's own declaration.
        Omitted, it falls back to `extension_manifest.suggested_permissions`
        heuristics off the transport/command/args/env actually configured.
        Either way this install is recorded through
        `extension_manifest.record_install_or_update` and evaluated through
        `security_policy` automatically — no separate manual call needed for
        the common case (see `_apply_extension_governance`).
        """
        require_admin(request)
        server_id = str(uuid.uuid4())[:8]
        if inherit_env is None or str(inherit_env).strip() == "":
            inherits = new_server_inherits_env()
        else:
            inherits = str(inherit_env).strip().lower() in ("1", "true", "yes", "on")

        # Validate
        if transport == "stdio" and not command:
            raise HTTPException(400, "command is required for stdio transport")
        if transport == "sse" and not url:
            raise HTTPException(400, "url is required for SSE transport")
        if transport == "http" and not url:
            raise HTTPException(400, "url is required for HTTP transport")

        # Parse JSON fields
        try:
            parsed_args = json.loads(args) if args else []
        except json.JSONDecodeError:
            parsed_args = []
        try:
            parsed_env = json.loads(env) if env else {}
        except json.JSONDecodeError:
            parsed_env = {}
        if not isinstance(parsed_env, dict):
            parsed_env = {}
        parsed_declared_permissions = None
        # `isinstance(..., str)`, not a bare truthiness check: a handler
        # called directly (bypassing FastAPI's own Form parsing — several
        # tests in this repo call these functions straight, per COMUN.md
        # rule 7 / test_mcp_routes_env_mode.py's own docstring) leaves an
        # unpassed Form(...) parameter holding the `fastapi.params.Form`
        # sentinel object itself, which is truthy but not JSON.
        if isinstance(declared_permissions, str) and declared_permissions.strip():
            try:
                candidate = json.loads(declared_permissions)
                if isinstance(candidate, dict):
                    parsed_declared_permissions = candidate
            except json.JSONDecodeError:
                pass

        # Parse OAuth config
        parsed_oauth_config = None
        if oauth_config:
            try:
                parsed_oauth_config = _sanitize_mcp_oauth_config(json.loads(oauth_config))
            except json.JSONDecodeError:
                pass
        _apply_mcp_oauth_env(parsed_env, parsed_oauth_config)

        # Write OAuth credentials file if provided (for Google MCP servers).
        # SEC-1 (B-009): `oauth_file` is a JSON blob that carries the Google
        # `client_secret`. It used to be logged with `!r`, which wrote the
        # secret verbatim into data/logs/app.log on every server registration.
        # Only the fact that credentials were supplied is loggable.
        logger.info(
            "MCP add_server: name=%s transport=%s oauth_credentials=%s",
            name, transport, "provided" if oauth_file else "absent",
        )
        if oauth_file:
            try:
                oauth_data = json.loads(oauth_file)
                oauth_dir = _resolve_mcp_oauth_path(oauth_data.get("dir", ""), "dir")
                oauth_filename = oauth_data.get("filename", "")
                client_id = oauth_data.get("client_id", "")
                client_secret = oauth_data.get("client_secret", "")
                if oauth_dir and oauth_filename and client_id and client_secret:
                    filepath = _resolve_mcp_oauth_path(
                        Path(oauth_dir) / str(oauth_filename),
                        "filename",
                    )
                    parent = os.path.dirname(filepath)
                    os.makedirs(parent, exist_ok=True)
                    restrict_dir_to_owner(parent)
                    creds = {
                        "installed": {
                            "client_id": client_id,
                            "client_secret": client_secret,
                            "redirect_uris": ["http://localhost"],
                            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                            "token_uri": "https://accounts.google.com/o/oauth2/token",
                        }
                    }
                    # Owner-only and atomic: this file *is* the client
                    # secret. The legacy Google package reads it from disk, so
                    # it cannot live in the encrypted store like the generic
                    # OAuth flow does — permissions are the whole defence.
                    atomic_write_json(filepath, creds, indent=2, private=True)
                    logger.info("Wrote OAuth credentials to %s", filepath)
                    parsed_env.pop("GOOGLE_CLIENT_ID", None)
                    parsed_env.pop("GOOGLE_CLIENT_SECRET", None)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to write OAuth file: {e}")

        # Save to DB
        db = SessionLocal()
        try:
            srv = McpServer(
                id=server_id,
                name=name,
                transport=transport,
                command=command,
                args=json.dumps(parsed_args),
                env=json.dumps(parsed_env),
                url=url,
                is_enabled=True,
                oauth_config=json.dumps(parsed_oauth_config) if parsed_oauth_config else None,
                inherit_env=inherits,
            )
            db.add(srv)
            db.commit()
        finally:
            db.close()

        # TOOL-04 / SEC-08: the automatic install hook — records this
        # server's manifest and evaluates its declared permissions through
        # security_policy, then persists what was actually declared (or
        # inferred) back onto the row so `list_servers`/DB reads see it.
        governance = _apply_extension_governance(
            server_id, name=name, transport=transport, command=command,
            args=parsed_args, env=parsed_env, inherits=inherits,
            declared_permissions=parsed_declared_permissions,
        )
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if srv is not None:
                srv.declared_permissions = json.dumps(governance["declared_permissions"])
                db.commit()
        finally:
            db.close()

        # Check if OAuth token already exists — skip connection attempt if not
        needs_oauth = False
        if parsed_oauth_config:
            needs_oauth = _mcp_oauth_token_missing(parsed_oauth_config)

        connected = False
        if not needs_oauth:
            connected = await mcp_manager.connect_server(
                server_id=server_id,
                name=name,
                transport=transport,
                command=command,
                args=parsed_args,
                env=parsed_env,
                url=url,
                inherit_env=inherits,
            )

        status = mcp_manager.get_server_status(server_id)
        needs_auth = status.get("status") == "needs_auth"
        tools_scan = scan_connected_tools(
            mcp_manager, server_id, name=name, transport=transport, command=command,
            args=parsed_args, env=parsed_env,
        ) if connected else None
        if tools_scan:
            governance["security_scan"] = tools_scan["security_scan"]
            governance["security_scan_quarantined"] = (
                governance["security_scan_quarantined"] or tools_scan["security_scan_quarantined"])
        return {
            "id": server_id,
            "name": name,
            "connected": connected,
            "status": "needs_oauth" if needs_oauth else status.get("status", "disconnected"),
            "tool_count": status.get("tool_count", 0),
            "error": "OAuth authorization required" if needs_oauth else status.get("error"),
            "needs_oauth": needs_oauth,
            "needs_auth": needs_auth,
            "auth_url": status.get("auth_url"),
            "inherit_env": inherits,
            "env_mode": "inherited" if inherits else "minimal",
            "stderr_log": stderr_log_path(server_id) if transport == "stdio" else "",
            # TOOL-04: the permission diff computed for this install — always
            # {"added": [...whatever was declared...], "removed": []} for a
            # fresh install (nothing existed to diff against), but "added" is
            # exactly what the UI should show the admin before they trust it.
            "declared_permissions": governance["declared_permissions"],
            "manifest_diff": governance["diff"],
            "manifest_quarantined": governance["quarantined"],
            "policy_decision": governance["policy_decision"],
            # SEC-09: the pre-scan run on this install, and whether it put
            # the server into the same quarantine a permission escalation
            # would (only when it found CRITICAL issues AND
            # security_scan_block_critical is on).
            "security_scan": governance["security_scan"],
            "security_scan_quarantined": governance["security_scan_quarantined"],
        }

    @router.post("/servers/{server_id}/reconnect")
    async def reconnect_server(server_id: str, request: Request):
        """Reconnect to an MCP server."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")

            await mcp_manager.disconnect_server(server_id)

            args = json.loads(srv.args) if srv.args else []
            env = json.loads(srv.env) if srv.env else {}
            inherits = server_inherits_env(srv)
            connected = await mcp_manager.connect_server(
                server_id=server_id,
                name=srv.name,
                transport=srv.transport,
                command=srv.command,
                args=args,
                env=env,
                url=srv.url,
                inherit_env=inherits,
            )

            status = mcp_manager.get_server_status(server_id)
            tools_scan = scan_connected_tools(
                mcp_manager, server_id, name=srv.name, transport=srv.transport, command=srv.command,
                args=args, env=env,
            ) if connected else None
            return {
                **(tools_scan or {}),
                "connected": connected,
                "status": status.get("status", "disconnected"),
                "tool_count": status.get("tool_count", 0),
                "error": status.get("error"),
                "auth_url": status.get("auth_url"),
                "needs_auth": status.get("status") == "needs_auth",
                "inherit_env": inherits,
                "env_mode": "inherited" if inherits else "minimal",
                "stderr_log": stderr_log_path(server_id) if srv.transport == "stdio" else "",
                "stderr_tail": "" if connected else read_stderr_tail(server_id),
            }
        finally:
            db.close()

    @router.post("/servers/{server_id}/refresh-tools")
    async def refresh_server_tools_route(server_id: str, request: Request):
        """Re-read one connected server's tool list without reconnecting it.

        Reports the tools added, removed and modified, and moves the catalog
        the agent prompt and the tool index follow only when it changed. A
        server process that has not been restarted since its code changed
        still answers with its old list; use `/reconnect` to start it again.
        """
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
        finally:
            db.close()
        if srv is None and mcp_manager.get_server_status(server_id).get("status") == "disconnected":
            raise HTTPException(404, "Server not found")
        result = await mcp_manager.refresh_server_tools(server_id)
        if not result.get("ok"):
            raise HTTPException(409, result.get("error") or "Refresh failed")
        return result

    @router.post("/builtin_browser/restart")
    async def restart_builtin_browser_route(request: Request):
        """Restart the built-in Playwright browser server with the current
        settings (browser_profile / browser_headless / browser_vision_caps /
        browser_cdp_endpoint). The server also restarts itself lazily on the
        next browser tool call after a settings change; this applies it now
        and reports whether the new configuration (e.g. a CDP endpoint)
        actually connects. Not a DB-backed server, so the generic reconnect
        route cannot address it."""
        require_admin(request)
        from src.builtin_mcp import browser_launch_args, restart_builtin_browser

        connected = await restart_builtin_browser(mcp_manager)
        status = mcp_manager.get_server_status("builtin_browser")
        return {
            "connected": connected,
            "status": status.get("status", "disconnected"),
            "tool_count": status.get("tool_count", 0),
            "error": status.get("error"),
            "args": browser_launch_args(),
        }

    @router.post("/builtin_devtools/restart")
    async def restart_builtin_devtools_route(request: Request):
        """Apply the `browser_devtools_mcp` setting (and the browser_profile /
        browser_headless / browser_cdp_endpoint settings it shares with
        builtin_browser) to the built-in DevTools server right now, instead
        of waiting for its next tool call. Also the manual way to start it
        after flipping the toggle on, or stop it after flipping it off, since
        — unlike builtin_browser — it does not exist at all while off."""
        require_admin(request)
        from src.builtin_mcp import devtools_launch_args, restart_builtin_devtools

        connected = await restart_builtin_devtools(mcp_manager)
        status = mcp_manager.get_server_status("builtin_devtools")
        return {
            "connected": connected,
            "status": status.get("status", "disconnected"),
            "tool_count": status.get("tool_count", 0),
            "error": status.get("error"),
            "args": devtools_launch_args(),
        }

    @router.patch("/servers/{server_id}")
    async def toggle_server(server_id: str, request: Request, is_enabled: str = Form(...)):
        """Enable or disable an MCP server."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")

            enabled = str(is_enabled).lower() == "true"
            srv.is_enabled = enabled
            db.commit()

            if enabled:
                args = json.loads(srv.args) if srv.args else []
                env = json.loads(srv.env) if srv.env else {}
                await mcp_manager.connect_server(
                    server_id=server_id,
                    name=srv.name,
                    transport=srv.transport,
                    command=srv.command,
                    args=args,
                    env=env,
                    url=srv.url,
                    inherit_env=server_inherits_env(srv),
                )
            else:
                await mcp_manager.disconnect_server(server_id)
                _drop_kept_tools(mcp_manager, server_id)

            return {"id": server_id, "is_enabled": enabled}
        finally:
            db.close()

    @router.patch("/servers/{server_id}/env-mode")
    async def set_env_mode(server_id: str, request: Request, inherit_env: str = Form(...)):
        """Switch one server between the full environment and the minimal one.

        Applied on the next connect, and the server is reconnected here when it
        is enabled so the change is real rather than pending. Admin-only, like
        every other write on this router."""
        require_admin(request)
        inherits = str(inherit_env).strip().lower() in ("1", "true", "yes", "on")
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")
            srv.inherit_env = inherits
            db.commit()
            name, transport, command = srv.name, srv.transport, srv.command
            args = json.loads(srv.args) if srv.args else []
            env = json.loads(srv.env) if srv.env else {}
            url, enabled = srv.url, bool(srv.is_enabled)
            try:
                prior_declared = json.loads(srv.declared_permissions) if srv.declared_permissions else None
            except (TypeError, ValueError):
                prior_declared = None
        finally:
            db.close()

        connected = None
        if enabled:
            await mcp_manager.disconnect_server(server_id)
            connected = await mcp_manager.connect_server(
                server_id=server_id, name=name, transport=transport, command=command,
                args=args, env=env, url=url, inherit_env=inherits,
            )
        status = mcp_manager.get_server_status(server_id)

        # TOOL-04 / SEC-08: the automatic UPDATE hook. Switching a server to
        # the full environment is a real permission escalation — it starts
        # reading every provider key and the internal token, i.e. the
        # `secrets` permission — so it is re-evaluated through the same
        # manifest + policy path an install goes through, on the server's
        # previously declared permissions (network/files carried over, only
        # `secrets` follows `inherits`).
        governance = _apply_extension_governance(
            server_id, name=name, transport=transport, command=command,
            args=args, env=env, inherits=inherits, declared_permissions=prior_declared,
        )
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if srv is not None:
                srv.declared_permissions = json.dumps(governance["declared_permissions"])
                db.commit()
        finally:
            db.close()

        return {
            "id": server_id,
            "inherit_env": inherits,
            "env_mode": "inherited" if inherits else "minimal",
            "connected": connected,
            "status": status.get("status", "disconnected"),
            "error": status.get("error"),
            "stderr_log": stderr_log_path(server_id) if transport == "stdio" else "",
            "declared_permissions": governance["declared_permissions"],
            "manifest_diff": governance["diff"],
            "manifest_quarantined": governance["quarantined"],
            "policy_decision": governance["policy_decision"],
            "security_scan": governance["security_scan"],
            "security_scan_quarantined": governance["security_scan_quarantined"],
        }

    @router.get("/servers/{server_id}/stderr")
    def server_stderr(server_id: str, request: Request, lines: int = 200):
        """The tail of this server's stderr log (FAUSTUS).

        The reason a server did not start is almost always the first thing it
        printed, and in the packaged Windows build there is no console to print
        it to. This is that output, per server, bounded."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv and not mcp_manager.is_builtin(server_id):
                raise HTTPException(404, "Server not found")
        finally:
            db.close()
        capped = max(1, min(int(lines or 200), 2000))
        return {
            "id": server_id,
            "path": stderr_log_path(server_id),
            "tail": read_stderr_tail(server_id, capped),
        }

    @router.get("/servers/{server_id}/degraded-threshold")
    def get_degraded_threshold(server_id: str, request: Request):
        """TOOL-03: the effective degradation thresholds for one server —
        `McpManager._DEGRADED_*` class defaults, overridden by (in
        increasing priority) the persisted `mcp_degraded_thresholds`
        setting and then any in-process override — exactly the resolution
        `McpManager.degraded_threshold_for` already applies when deciding
        whether a CONNECTED server reads as "degraded"."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv and not mcp_manager.is_builtin(server_id):
                raise HTTPException(404, "Server not found")
        finally:
            db.close()
        return {"id": server_id, "thresholds": mcp_manager.degraded_threshold_for(server_id)}

    @router.put("/servers/{server_id}/degraded-threshold")
    async def put_degraded_threshold(server_id: str, request: Request):
        """TOOL-03: set a per-server override of the degradation thresholds.

        Persisted in the `mcp_degraded_thresholds` setting (keyed by
        server_id, survives a restart) and applied to this process
        immediately via `McpManager.set_degraded_threshold` — otherwise a
        saved override would only take effect after the next restart, the
        exact gap this route closes. Body: a JSON object with any subset of
        `error_window_s`, `error_threshold`, `latency_threshold_s`,
        `latency_samples`; an omitted field keeps whatever this server
        already had (class default or an earlier override)."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv and not mcp_manager.is_builtin(server_id):
                raise HTTPException(404, "Server not found")
        finally:
            db.close()

        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "Body must be a JSON object")
        allowed = ("error_window_s", "error_threshold", "latency_threshold_s", "latency_samples")
        kwargs = {}
        for key in allowed:
            if key in body and body[key] is not None:
                try:
                    kwargs[key] = float(body[key])
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{key} must be a number")
        if not kwargs:
            raise HTTPException(400, "No known threshold field given: " + ", ".join(allowed))

        effective = mcp_manager.set_degraded_threshold(server_id, **kwargs)

        from src import settings as settings_mod
        persisted = dict(settings_mod.get_setting("mcp_degraded_thresholds", {}) or {})
        per_server = dict(persisted.get(server_id) or {})
        per_server.update(kwargs)
        persisted[server_id] = per_server
        try:
            settings_mod.update_settings({"mcp_degraded_thresholds": persisted})
        except settings_mod.SettingsError as e:
            raise HTTPException(400, str(e))

        return {"id": server_id, "thresholds": effective}

    @router.delete("/servers/{server_id}")
    async def delete_server(server_id: str, request: Request):
        """Remove an MCP server."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")

            await mcp_manager.disconnect_server(server_id)

            db.delete(srv)
            db.commit()
            _drop_kept_tools(mcp_manager, server_id, forget=True)
            return {"status": "deleted"}
        finally:
            db.close()

    @router.get("/tools")
    def list_tools(request: Request):
        """List all discovered MCP tools across all connected servers."""
        require_admin(request)
        disabled_map = _load_disabled_map()
        return mcp_manager.get_all_tools(disabled_map)

    @router.get("/servers/{server_id}/tools")
    def list_server_tools(server_id: str, request: Request):
        """List all tools for a specific MCP server with enabled/disabled state."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")
            disabled_list = json.loads(srv.disabled_tools) if srv.disabled_tools else []
            disabled_set = set(disabled_list)
        finally:
            db.close()

        all_tools = _every_tool(mcp_manager)
        server_tools = [t for t in all_tools if t["server_id"] == server_id]
        for t in server_tools:
            t["is_disabled"] = t["name"] in disabled_set
        return server_tools

    @router.patch("/servers/{server_id}/tools")
    async def update_disabled_tools(server_id: str, request: Request):
        """Bulk update disabled tools list for a server.

        Expects JSON body: {"disabled": ["tool_name_1", "tool_name_2"]}
        """
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")

            body = await request.json()
            disabled = body.get("disabled", [])
            if not isinstance(disabled, list):
                raise HTTPException(400, "disabled must be a list of tool names")

            srv.disabled_tools = json.dumps(disabled) if disabled else None
            db.commit()

            return {"id": server_id, "disabled_count": len(disabled)}
        finally:
            db.close()

    # ── OAuth flow for Google MCP servers ──────────────────────────

    @router.get("/oauth/authorize/{server_id}")
    def oauth_authorize(server_id: str, request: Request):
        """Show OAuth authorization page with Google sign-in link."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")
            if not srv.oauth_config:
                raise HTTPException(400, "Server has no OAuth config")

            oauth_cfg = _sanitize_mcp_oauth_config(json.loads(srv.oauth_config))
            keys_file = oauth_cfg.get("keys_file", "")
            if not keys_file or not os.path.exists(keys_file):
                raise HTTPException(400, "OAuth keys file not found")

            with open(keys_file, encoding="utf-8") as f:
                keys_data = json.load(f)
            keys = keys_data.get("installed") or keys_data.get("web")
            if not keys:
                raise HTTPException(400, "Invalid OAuth keys file format")

            client_id = keys["client_id"]
            scopes = oauth_cfg.get("scopes", [])

            # For Desktop App creds, default to localhost — the user will
            # paste the resulting URL back if they're on a different device.
            redirect_uri = _mcp_oauth_redirect_uri()

            params = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(scopes),
                "access_type": "offline",
                "prompt": "consent",
                "state": server_id,
            }
            auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)

            # Determine if user is accessing from the same machine
            host = request.headers.get("host", "")
            is_local = host.startswith("localhost") or host.startswith("127.0.0.1")

            if is_local:
                # Same machine — just redirect, callback will work directly
                return RedirectResponse(auth_url)
            else:
                # Remote device — show paste-back page
                return HTMLResponse(_oauth_authorize_page(auth_url, server_id, redirect_uri))
        finally:
            db.close()

    @router.get("/oauth/callback")
    async def oauth_callback(code: str, state: str, request: Request):
        """Handle OAuth callback. Generic MCP OAuth flows resolve via the
        pending-state registry; Google flows fall through to the legacy path."""
        require_admin(request)
        from src.mcp_oauth import resolve_pending
        if resolve_pending(state, code):
            return HTMLResponse(_oauth_result_page(
                "Authorization Successful",
                "The MCP server is connecting. You can close this window and return to Faustus.",
                success=True,
            ))
        # Legacy Google path: state is the server_id
        return await _exchange_and_connect(state, code, request)

    @router.post("/oauth/exchange/{server_id}")
    async def oauth_exchange(server_id: str, request: Request, callback_url: str = Form(...)):
        """Manual code exchange — user pastes the callback URL from their browser."""
        require_admin(request)
        try:
            parsed = urllib.parse.urlparse(callback_url)
            params = urllib.parse.parse_qs(parsed.query)
            code = params.get("code", [None])[0]
            if not code:
                return HTMLResponse(_oauth_result_page("Error", "No authorization code found in the URL. Make sure you copied the full URL from your browser."), status_code=400)
        except Exception:
            return HTMLResponse(_oauth_result_page("Error", "Invalid URL format."), status_code=400)

        # Generic MCP OAuth: if the pasted URL carries a state we are waiting on,
        # resolve it directly (the background connect finishes the handshake).
        state = params.get("state", [None])[0]
        from src.mcp_oauth import resolve_pending
        if state and resolve_pending(state, code):
            return HTMLResponse(_oauth_result_page(
                "Authorization Successful",
                "The MCP server is connecting. You can close this window and return to Faustus.",
                success=True,
            ))

        return await _exchange_and_connect(server_id, code, request)

    async def _exchange_and_connect(server_id: str, code: str, request: Request):
        """Exchange auth code for tokens and connect the MCP server."""
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                return HTMLResponse(_oauth_result_page("Error", "Server not found."), status_code=404)
            if not srv.oauth_config:
                return HTMLResponse(_oauth_result_page("Error", "No OAuth config."), status_code=400)

            oauth_cfg = _sanitize_mcp_oauth_config(json.loads(srv.oauth_config))
            keys_file = oauth_cfg.get("keys_file", "")
            token_file = oauth_cfg.get("token_file", "")
            if not keys_file or not token_file:
                raise HTTPException(400, "OAuth keys/token file not configured")

            with open(keys_file, encoding="utf-8") as f:
                keys_data = json.load(f)
            keys = keys_data.get("installed") or keys_data.get("web")
            client_id = keys["client_id"]
            client_secret = keys["client_secret"]

            redirect_uri = _mcp_oauth_redirect_uri()

            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "code": code,
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "redirect_uri": redirect_uri,
                        "grant_type": "authorization_code",
                    },
                )

            if resp.status_code != 200:
                # The error body echoes back request parameters, `client_secret`
                # among them when the request itself was malformed.
                err = redact_secrets(resp.text)[:500]
                logger.error("OAuth token exchange failed (%s): %s", resp.status_code, err)
                return HTMLResponse(_oauth_result_page("Authorization Failed", f"Google returned an error: {err}"), status_code=400)

            tokens = resp.json()
            logger.info(f"OAuth tokens received for server {server_id}")

            # Save tokens to the file the MCP package expects
            token_parent = os.path.dirname(token_file)
            os.makedirs(token_parent, exist_ok=True)
            restrict_dir_to_owner(token_parent)
            atomic_write_json(token_file, tokens, indent=2, private=True)
            logger.info("Saved OAuth tokens to %s", token_file)

            # Attempt to connect the MCP server now
            args = json.loads(srv.args) if srv.args else []
            env = json.loads(srv.env) if srv.env else {}
            connected = await mcp_manager.connect_server(
                server_id=server_id,
                name=srv.name,
                transport=srv.transport,
                command=srv.command,
                args=args,
                env=env,
                url=srv.url,
                inherit_env=server_inherits_env(srv),
            )

            if connected:
                status = mcp_manager.get_server_status(server_id)
                tool_count = status.get("tool_count", 0)
                return HTMLResponse(_oauth_result_page(
                    "Authorization Successful",
                    f"{srv.name} connected with {tool_count} tools. You can close this window.",
                    success=True,
                ))
            else:
                status = mcp_manager.get_server_status(server_id)
                return HTMLResponse(_oauth_result_page(
                    "Authorized but Connection Failed",
                    f"Tokens saved, but the server failed to connect: {status.get('error', 'unknown error')}. Try reconnecting from Settings.",
                ))
        except HTTPException as e:
            logger.warning(f"OAuth callback rejected: {e.detail}")
            return HTMLResponse(_oauth_result_page("Error", str(e.detail)), status_code=e.status_code)
        except Exception as e:
            logger.exception(f"OAuth callback error: {e}")
            return HTMLResponse(_oauth_result_page("Error", str(e)), status_code=500)
        finally:
            db.close()

    # ── TOOL-03: cursor-paginated tools/list ─────────────────────────────
    #
    # Additive next to the existing `/servers/{id}/tools` (which serves the
    # cached, connect-time snapshot with enabled/disabled state) — this one
    # goes live to the session, cursor by cursor, for a server whose full
    # listing the cache never fit.

    @router.get("/servers/{server_id}/tools/page")
    async def list_server_tools_page(server_id: str, request: Request, cursor: str = Query("")):
        require_admin(request)
        return await mcp_manager.list_tools_page(server_id, cursor or None)

    # ── TOOL-04: per-server extension manifest ───────────────────────────
    #
    # Version, command hash and DECLARED permissions per installed MCP
    # server/plugin (src/extension_manifest.py, new this lote). An update
    # that asks for a permission the stored manifest did not have quarantines
    # the server (reusing the same `disabled_tools` gate
    # src/safe_mode.py's MCP quarantine already uses) until explicitly
    # approved here.

    @router.get("/servers/{server_id}/manifest")
    def get_server_manifest(server_id: str, request: Request):
        require_admin(request)
        manifest = extension_manifest.get_manifest(server_id)
        return {"server_id": server_id, "manifest": manifest, "installed": manifest is not None}

    @router.post("/servers/{server_id}/manifest")
    async def record_server_manifest(server_id: str, request: Request):
        """Record (or update) this server's manifest from what is actually
        configured for it — the caller declares name/version/dependencies/
        permissions; command+args are read off the stored `McpServer` row
        when the body does not override them, so the hash reflects what will
        really run."""
        require_admin(request)
        body = await request.json()
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv:
                raise HTTPException(404, "Server not found")
            command = str(body.get("command") or srv.command or "")
            args = body.get("args")
            if args is None:
                args = json.loads(srv.args) if srv.args else []
            name = str(body.get("name") or srv.name or server_id)
        finally:
            db.close()
        result = extension_manifest.record_install_or_update(
            server_id, name=name, version=str(body.get("version") or ""),
            command=command, args=args, dependencies=body.get("dependencies") or [],
            permissions=body.get("permissions") or {},
        )
        return result

    async def _start_after_approval(server_id: str) -> Optional[bool]:
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if srv is None or not srv.is_enabled:
                return None
            args = json.loads(srv.args) if srv.args else []
            env = json.loads(srv.env) if srv.env else {}
            config = dict(name=srv.name, transport=srv.transport, command=srv.command,
                          args=args, env=env, url=srv.url, inherit_env=server_inherits_env(srv))
        finally:
            db.close()
        try:
            return await mcp_manager.connect_server(server_id=server_id, **config)
        except Exception as exc:  # noqa: BLE001 - the approval itself stands
            logger.warning("[mcp] could not start %s after approval: %s", server_id, exc)
            return False

    @router.post("/servers/{server_id}/manifest/approve")
    async def approve_server_manifest(server_id: str, request: Request):
        """Explicit admin acceptance of whatever this server is quarantined
        for. Two distinct reasons share the same `pending_approval` gate:

        * a permission diff (`extension_manifest.record_install_or_update`)
          — lifted as before, no body required.
        * a SEC-09 CRITICAL security-scan finding
          (`extension_manifest.quarantine_for_security`) — lifted only when
          the request body carries `{"override": true}` (the UI's confirm
          checkbox), so approving is never one click on a page that also
          shows a critical warning.

        Either way also (SEC-08) grants fresh consent for the manifest's
        permission set so :func:`security_policy.evaluate` stops reporting
        this server's tools as unconsented."""
        require_admin(request)
        body: dict = {}
        try:
            raw = await request.body()
            if raw:
                body = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError, TypeError):
            # AttributeError/TypeError: some callers (this router's own test
            # suite, per its docstring) drive the handler directly with a
            # bare sentinel `request` that has no `.body()` -- exactly like
            # a request with no body, not an error.
            body = {}
        override = bool(body.get("override")) if isinstance(body, dict) else False

        was_security_hold = extension_manifest.is_quarantined_for_security(server_id)
        if was_security_hold:
            if not override:
                manifest = extension_manifest.get_manifest(server_id) or {}
                return _review_json_error(
                    409, "mcp.security_scan_block_critical",
                    "This server's security pre-scan found CRITICAL issues. "
                    "Approving requires an explicit override.",
                    security_scan=manifest.get("security_scan"),
                )
            try:
                manifest = extension_manifest.approve_security_scan(server_id)
            except ValueError as e:
                raise HTTPException(404, str(e))
        else:
            try:
                manifest = extension_manifest.approve_new_permissions(server_id)
            except ValueError as e:
                raise HTTPException(404, str(e))
        from src import security_policy
        effect_set = security_policy.effects_for_declared_permissions(manifest.get("permissions"))
        security_policy.consent_store.grant(server_id, "*", effect_set)
        started = None
        if was_security_hold:
            # It was never started while on hold (McpManager.connect_server):
            # start it now that an admin has accepted the findings.
            started = await _start_after_approval(server_id)
        return {"server_id": server_id, "manifest": manifest, "started": started}

    @router.get("/servers/{server_id}/security-scan")
    async def get_server_security_scan(server_id: str, request: Request):
        """SEC-09: re-run the pre-scan right now (command/args, local
        script directory, and — when connected — the tools this server
        currently advertises) and attach the fresh result to its manifest,
        instead of only ever reading the one taken at install time."""
        require_admin(request)
        db = SessionLocal()
        try:
            srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not srv and not mcp_manager.is_builtin(server_id):
                raise HTTPException(404, "Server not found")
            if srv is not None:
                name, transport, command = srv.name, srv.transport, srv.command
                args = json.loads(srv.args) if srv.args else []
                env = json.loads(srv.env) if srv.env else {}
            else:
                name, transport, command, args, env = server_id, "stdio", None, [], {}
        finally:
            db.close()

        tool_descriptions = [
            f"{t.get('name', '')}: {t.get('description', '')}"
            for t in _every_tool(mcp_manager) if t.get("server_id") == server_id
        ]
        scan = scan_mcp_server_config(
            name=name, transport=transport, command=command, args=args, env=env,
            tool_descriptions=tool_descriptions,
        )
        scan_dict = scan.to_dict()
        # A manifest may not exist yet for a builtin/legacy server; attach
        # is then a no-op (documented in extension_manifest.py) and the
        # scan is still returned -- a re-scan must never fail because
        # nothing was installed through the manifest flow.
        extension_manifest.attach_security_scan(server_id, scan_dict)
        from src.settings import get_setting
        if scan.has_critical() and bool(get_setting("security_scan_block_critical", True)) \
                and extension_manifest.get_manifest(server_id) is not None \
                and not extension_manifest.is_quarantined_for_permissions(server_id) \
                and not extension_manifest.security_scan_already_approved(server_id, scan_dict):
            extension_manifest.quarantine_for_security(server_id)
        released = None
        if not scan.has_critical() and extension_manifest.is_quarantined_for_security(server_id):
            # The hold was for a critical finding a fresh scan of the same
            # server no longer makes (the code changed, or the rule got more
            # precise): lift it and start the server, which it never was.
            try:
                manifest = extension_manifest.approve_security_scan(server_id)
                from src import security_policy
                security_policy.consent_store.grant(
                    server_id, "*", security_policy.effects_for_declared_permissions(manifest.get("permissions")))
                released = await _start_after_approval(server_id)
            except ValueError:
                released = None
        out = {"server_id": server_id, "security_scan": scan_dict,
               "pending_approval": extension_manifest.is_quarantined_for_security(server_id)}
        if released is not None:
            out["released"] = True
            out["started"] = released
        return out

    return router


def _oauth_authorize_page(
    auth_url: str,
    server_id: str,
    redirect_uri: str,
) -> str:
    """Page with Google sign-in link and URL paste-back form for remote access."""
    # Escape values interpolated into the page: `server_id` comes from the OAuth
    # state and is not trusted.
    auth_url = html.escape(auth_url, quote=True)
    server_id = html.escape(server_id, quote=True)
    redirect_uri = html.escape(redirect_uri, quote=True)
    return f"""<!DOCTYPE html>
<html><head>
<meta charset="UTF-8"><title>Authorize — Faustus</title>
<style>
  body {{ font-family: 'Fira Code', monospace; background: #0f0f0f; color: #e0e0e0;
    display: flex; justify-content: center; align-items: center; min-height: 100vh; }}
  .card {{ background: #1a1a1a; border: 1px solid #333; border-radius: 12px;
    padding: 2rem; max-width: 480px; text-align: center; }}
  h2 {{ color: #e06c75; margin-bottom: 0.5rem; font-size: 1.1rem; }}
  p {{ color: #aaa; font-size: 0.82rem; line-height: 1.6; margin: 0.8rem 0; }}
  .step {{ text-align: left; color: #ccc; font-size: 0.82rem; line-height: 1.7; margin: 1rem 0; }}
  .step b {{ color: #e06c75; }}
  a.auth-link {{
    display: inline-block; margin: 1rem 0; padding: 0.6rem 1.5rem;
    background: #e06c75; color: #fff; text-decoration: none; border-radius: 6px;
    font-weight: 600; font-size: 0.9rem;
  }}
  a.auth-link:hover {{ background: #c55; }}
  input[type=text] {{
    width: 100%; padding: 0.5rem; margin: 0.5rem 0;
    background: #0f0f0f; border: 1px solid #333; border-radius: 6px;
    color: #e0e0e0; font-family: 'Fira Code', monospace; font-size: 0.8rem;
  }}
  input:focus {{ outline: none; border-color: #e06c75; }}
  button {{
    padding: 0.5rem 1.5rem; border: none; border-radius: 6px;
    background: #e06c75; color: #fff; font-weight: 600; cursor: pointer;
    font-family: 'Fira Code', monospace; font-size: 0.85rem; margin-top: 0.3rem;
  }}
  button:hover {{ background: #c55; }}
  .divider {{ border-top: 1px solid #333; margin: 1.2rem 0; }}
</style></head>
<body><div class="card">
  <h2>Authorize Google Account</h2>
  <div class="step">
    <b>1.</b> Click the button below to sign in with Google<br>
    <b>2.</b> After approving, your browser will show an error page — that's normal<br>
    <b>3.</b> Copy the full URL from your browser's address bar<br>
    <b>4.</b> Paste it below and click Connect
  </div>
  <a class="auth-link" href="{auth_url}" target="_blank" rel="noopener">Sign in with Google</a>
  <div class="divider"></div>
  <!-- Relative action: the browser resolves it against the origin this page was
       served from, so the form follows the user through any proxy without the
       app having to know the scheme or the host. An absolute http:// action is
       blocked as mixed content on exactly the HTTPS deployments that need
       paste-back, and request.url.scheme cannot be trusted to spot them —
       uvicorn only honours X-Forwarded-Proto from a peer in
       --forwarded-allow-ips, which defaults to 127.0.0.1 and excludes a proxy
       arriving over the Docker bridge. -->
  <form method="POST" action="/api/mcp/oauth/exchange/{server_id}">
    <p>Paste the URL from your browser after signing in:</p>
    <input type="text" name="callback_url" placeholder="{redirect_uri}?code=..." required>
    <br><button type="submit">Connect</button>
  </form>
</div></body></html>"""


def _oauth_result_page(title: str, message: str, success: bool = False) -> str:
    """Generate a simple HTML page for the OAuth result."""
    safe_title = html.escape(title)
    safe_message = html.escape(message)
    color = "#00661a" if success else "#e06c75"
    icon = "&#10003;" if success else "&#10007;"
    return f"""<!DOCTYPE html>
<html><head>
<meta charset="UTF-8"><title>{safe_title}</title>
<style>
  body {{ font-family: 'Fira Code', monospace; background: #0f0f0f; color: #e0e0e0;
    display: flex; justify-content: center; align-items: center; min-height: 100vh; }}
  .card {{ background: #1a1a1a; border: 1px solid #333; border-radius: 12px;
    padding: 2rem; max-width: 420px; text-align: center; }}
  .icon {{ font-size: 3rem; color: {color}; margin-bottom: 1rem; }}
  h2 {{ color: {color}; margin-bottom: 0.5rem; font-size: 1.1rem; }}
  p {{ color: #aaa; font-size: 0.85rem; line-height: 1.5; }}
</style></head>
<body><div class="card">
  <div class="icon">{icon}</div>
  <h2>{safe_title}</h2>
  <p>{safe_message}</p>
</div></body></html>"""
