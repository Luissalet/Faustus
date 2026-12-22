# app.py — slim orchestrator
# Importing the app makes a million objects that all stay: looking for garbage
# among them on the way was a tenth of the start. Back on at the end of the file.
import gc
gc.disable()
import mimetypes
import os
import sys
import asyncio
import time

# On Windows, asyncio.create_subprocess_exec/shell require the ProactorEventLoop.
# When started via `python -m uvicorn` from a terminal, uvicorn sets this
# automatically. But the VS Code debugger (and other non-uvicorn entrypoints)
# use the default SelectorEventLoop, which raises NotImplementedError on any
# subprocess call. Force ProactorEventLoop here so the right loop is always
# used, regardless of how the process is launched.
if sys.platform == "win32":
    from src.windows_asyncio import configure_windows_asyncio

    configure_windows_asyncio()


def register_static_mime_types() -> None:
    """Force stable JS module MIME types across platforms.

    Some native Windows setups inherit stale/incorrect registry mappings for
    ``.js``/``.mjs``, which can make Starlette serve ES modules with a non-JS
    ``Content-Type`` and cause the UI to load but fail on click. Re-register the
    standard MIME types at startup so static assets are served consistently.
    """

    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("application/javascript", ".mjs")


register_static_mime_types()

# Windows: force HuggingFace/fastembed to COPY model files instead of symlinking.
# On a network-share/UNC data dir Windows can't follow HF's symlinks ([WinError
# 1463]), so the ONNX embedding model fails to load. huggingface_hub reads this
# at import time, so set it before anything pulls it in. (Mirrored in
# src/embeddings.py for non-server entrypoints.)
if os.name == "nt":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from dotenv import load_dotenv
# encoding="utf-8-sig" tolerates a UTF-8 BOM in .env — a common Windows gotcha
# when the file is saved from Notepad. Without this, the first key parses as
# "﻿AUTH_ENABLED" instead of "AUTH_ENABLED", so AUTH_ENABLED=false (etc.)
# is silently ignored and the user is unexpectedly forced to log in (issue #142).
# utf-8-sig reads plain UTF-8 (no BOM) identically, so this is safe everywhere.
load_dotenv(encoding="utf-8-sig")

import asyncio
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Response
from fastapi.responses import JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

# Core imports
from core.constants import (
    BASE_DIR, STATIC_DIR, SESSIONS_FILE,
    REQUEST_TIMEOUT, OPENAI_API_KEY, AUTH_FILE,
)
from core.database import SessionLocal, ApiToken
from core.middleware import (
    SecurityHeadersMiddleware,
    get_application_route_path,
    is_cors_preflight,
    path_is_route_or_child,
    with_asgi_root_path,
)
from core.auth import AuthManager, normalize_known_username
from core.authz import api_token_allowed
from core.exceptions import (
    SessionNotFoundError, InvalidFileUploadError,
    LLMServiceError, WebSearchError,
)

import bcrypt as _bcrypt

from src.app_helpers import abs_join, serve_html_with_nonce
from src.generated_images import GENERATED_IMAGE_HEADERS, resolve_generated_image_path
from src.owner_identity import auth_disabled
from starlette.responses import RedirectResponse

# ========= LOGGING =========
import logging.handlers
from core.constants import DATA_DIR

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)
_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

# Clear existing handlers to avoid duplicates
for _h in list(_root_logger.handlers):
    _root_logger.removeHandler(_h)

_console_h = logging.StreamHandler()
_console_h.setFormatter(_formatter)
_root_logger.addHandler(_console_h)

try:
    # Under pytest the app is imported by hundreds of tests in the same
    # checkout the owner runs an instance from: their records filled that
    # instance's app.log and fought it for the log rotation (WinError 32).
    if "pytest" in sys.modules:
        raise RuntimeError("file logging is off under pytest")
    _log_dir = os.path.join(DATA_DIR, "logs")
    os.makedirs(_log_dir, exist_ok=True)
    _log_file = os.path.join(_log_dir, "app.log")

    # RotatingFileHandler is not multi-process safe (e.g. if uvicorn is run with --workers N).
    # Faustus is single-process by convention, so this is acceptable, but be aware that
    # concurrent log rotation issues can arise if multiple workers are configured.
    _file_h = logging.handlers.RotatingFileHandler(
        _log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    _file_h.setFormatter(_formatter)
    _root_logger.addHandler(_file_h)
except Exception as e:
    if "pytest" not in sys.modules:
        _root_logger.warning(f"Failed to initialize file logging handler (falling back to console-only): {e}")

logger = logging.getLogger(__name__)

# SEC-1 (B-009): every handler above redacts secret-looking values before the
# record reaches the console or `data/logs/app.log`. Called again on startup,
# once uvicorn has installed its own handlers.
from core.log_safety import install_secret_redaction

install_secret_redaction()

# ========= APP =========
# Lifespan is defined below (after all helpers it references are in scope)
# and passed to FastAPI so we can use the modern context-manager lifecycle
# instead of the deprecated @app.on_event("startup"/"shutdown") decorators.
from core import quick_routes

quick_routes.install()
app = FastAPI(
    title="AI Chat Application",
    description="Comprehensive AI chat with memory, research, and multi-modal capabilities",
    version="1.0.0",
)
quick_routes.include_directly(app)


# ========= OPENAPI VERSION EXTENSION (OPS-06) =========
# `src.api_version.openapi_version_extension()` has existed since the lot
# that built it (`src/api_version.py`, tests/test_p1_ops_ops06_api_version.py)
# but nothing ever merged it into the document FastAPI serves at
# `/openapi.json` — this is that one-line wiring, cached the same way
# FastAPI's own `.openapi()` caches (`app.openapi_schema`), so it costs
# nothing beyond the first call. `get_openapi(...)` still builds the base
# document; this only adds `x-*` fields to `info`, so every existing
# consumer of the schema keeps working exactly as before.
def _openapi_with_version_extension():
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi
    from src import api_version as _api_version

    schema = get_openapi(
        title=app.title, version=app.version, description=app.description,
        routes=app.routes,
    )
    schema.setdefault("info", {}).update(_api_version.openapi_version_extension())
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _openapi_with_version_extension

# ========= BACKGROUND TASK OWNERSHIP =========
# B-013. Everything this process starts in the background — the startup loops,
# the background-job monitor, the per-request foreground-gate nudges — is
# spawned through this one supervisor, so `_shutdown_event` has a single place
# to ask what is still running and a single place to stop it. Created at import
# time because the middlewares below spawn through it on the very first
# request, which can precede nothing but startup itself.
from src.task_supervisor import TaskSupervisor

background_supervisor = TaskSupervisor("faustus")
app.state.task_supervisor = background_supervisor

# How long shutdown lets in-flight background work land before cancelling it.
# Sized for an HTTP delivery or a commit already under way, not for a backup:
# a backup is meant to be reported as interrupted rather than waited out, since
# the alternative is holding the port open for minutes on every restart.
try:
    SHUTDOWN_DRAIN_TIMEOUT_S = float(os.getenv("ODYSSEUS_SHUTDOWN_DRAIN_SECONDS", "5") or 5)
except (TypeError, ValueError):
    SHUTDOWN_DRAIN_TIMEOUT_S = 5.0

# ========= CORS =========
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
allowed_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost,http://127.0.0.1").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=CORS_ALLOW_METHODS,
    allow_headers=[
        "Accept",
        "Authorization",
        "Content-Type",
        "X-API-Key",
        "X-Auth-Token",
        "X-Odysseus-Internal-Token",
        "X-Odysseus-Owner",
        "X-Requested-With",
        "X-TZ-Offset",
    ],
)

# ========= RESPONSE COMPRESSION (gzip) =========
# The frontend's text assets (style.css, index.html, the JS bundles) shipped
# uncompressed on every cold load. gzip cuts CSS/JS/HTML by ~75-85% on the wire
# with no behavioural change. Starlette's GZipMiddleware excludes
# `text/event-stream` by default, so the SSE streams (chat, shell, research,
# model-probe — all served with media_type="text/event-stream") are never
# compressed or buffered; only complete bodies over minimum_size are. The
# security-header middleware composes cleanly on top.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

# ========= SECURITY HEADERS MIDDLEWARE =========
app.add_middleware(SecurityHeadersMiddleware)


# ========= REQUEST TIMEOUT (FALLBACK FOR HUNG HANDLERS) =========
# If a single request takes longer than REQUEST_HARD_TIMEOUT, abort it and
# return 504 instead of holding the event loop hostage. Whitelisted paths
# (streaming, long-running shell exec, research) are exempt because they
# legitimately stay open. Without this, a single hung subprocess.run or
# missing-timeout httpx call locks up the entire server for everyone.
import asyncio as _asyncio
from starlette.middleware.base import BaseHTTPMiddleware as _BaseHTTPMiddleware
from starlette.responses import JSONResponse as _JSONResponse

REQUEST_HARD_TIMEOUT = float(os.getenv("REQUEST_HARD_TIMEOUT", "45"))
_TIMEOUT_EXEMPT_PREFIXES = (
    "/api/chat",            # streaming
    "/api/global-model/v1/chat/completions",  # global LLM prefill/nonstream may take minutes
    "/api/shell/stream",    # SSE
    "/api/research",        # multi-minute jobs
    "/api/app-dock/events",  # SSE: the host listens for the whole time the chat is open
    "/api/surfaces/events",  # SSE: Pizarra / Hoja windows listen while the chat is open
    "/api/live/events",  # SSE: both of them, for all the chats a browser has open
    "/api/panels",  # panel_check opens a headless browser; loop cards run measuring commands N times
    "/api/miniapps",  # checking an app opens a headless browser
    "/api/loop-cards",
    "/api/loop-improve",  # improvement runs and the prompt mirror read and write job files
    "/api/goldfish",
    "/api/delivery-packages",  # copies, zips and reopens every file twice; large 3D/video deliveries take minutes
    "/api/model/download",  # tmux setup may run pip installs
    "/api/model/probe",     # SSE; iterates models with up to 8s timeout each
    "/api/model-endpoints", # /probe sub-route also iterates models
    "/api/cookbook/setup",  # remote pacman/apt installs
    "/api/upload",          # large files
    "/api/image",           # diffusion proxies (inpaint/harmonize/upscale/etc.) — own 120s httpx timeout
    "/api/memory/audit",    # retains own 120s LLM inactivity timeout
    "/api/memory/import",   # reads the file, then one LLM pass over it - a local 9B model needs more than 45s
    "/api/memory/extract",  # same: one LLM pass over the whole conversation
    "/api/calendar/quick-parse",  # one LLM call on the utility model; a local 9B needs more than 45s
    "/api/workspace/pick",  # waits on the user in a native OS dialog; own 600s timeout
    "/api/whatsapp/assist", # one LLM pass over a chat on the local model; a cold 27B needs minutes (seen live: 504 at 45s)
    "/api/whatsapp/transcribe",  # a voice note through local Whisper; the first call loads the model
    "/api/whatsapp/upload", # a 25 MB attachment plus an ffmpeg pass for voice notes
    "/api/bug-hunt",        # writes and runs tests with the model; minutes on a local 27B (seen live: 504 at 45s)
    "/api/blender/run",     # a headless Blender render; its own blender_timeout_seconds (300 s by default)
    "/api/workflows/runs",  # advancing a run executes its nodes, model nodes included, in the request
    "/api/engines/heal",    # restarting a stuck local model server waits for the model to load again
    "/api/visual-index/add",    # renders and embeds every strip; a cold embedder loads its model first (seen live: 504 at 45s)
    "/api/visual-index/tiles",  # reading a strip asks the vision model, which may have to load
)
# Session-scoped long calls: `/api/session/{id}/condense` is one LLM pass over a
# hand-picked range on the session's own model — a cold local 27B needs minutes
# to load before it can summarize anything (seen live: 504 at 45s, nothing
# condensed). Matched by suffix because the session id sits in the middle.
_TIMEOUT_EXEMPT_SUFFIXES = ("/condense",)


class _RequestTimeoutMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path or ""
        if any(path.startswith(p) for p in _TIMEOUT_EXEMPT_PREFIXES) or path.endswith(_TIMEOUT_EXEMPT_SUFFIXES):
            return await call_next(request)
        try:
            return await _asyncio.wait_for(call_next(request), timeout=REQUEST_HARD_TIMEOUT)
        except _asyncio.TimeoutError:
            return _JSONResponse(
                {"detail": f"Request exceeded {REQUEST_HARD_TIMEOUT:.0f}s timeout"},
                status_code=504,
            )


class _InteractiveActivityMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        from src.interactive_gate import should_track_interactive_request, track_interactive_request

        path = request.url.path or ""
        if not should_track_interactive_request(path, request.method):
            return await call_next(request)
        async def _stop_background():
            try:
                await task_scheduler.stop_background_tasks_for_foreground(reason=f"foreground request {request.method} {path}")
            except Exception:
                logging.getLogger("app.foreground_gate").debug("foreground task stop failed", exc_info=True)
        background_supervisor.spawn(_stop_background(), name="foreground-gate-stop")
        async with track_interactive_request(path, request.method):
            return await call_next(request)


class _SlowRequestLogMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = getattr(response, "status_code", 0) or 0
            return response
        finally:
            elapsed = time.perf_counter() - start
            try:
                threshold = float(os.getenv("ODYSSEUS_SLOW_REQUEST_LOG_SECONDS", "0.75") or "0.75")
            except Exception:
                threshold = 0.75
            if elapsed >= threshold:
                logging.getLogger("app.slow_request").warning(
                    "slow_request method=%s path=%s status=%s elapsed=%.3fs",
                    request.method,
                    request.url.path,
                    status,
                    elapsed,
                )


app.add_middleware(_RequestTimeoutMiddleware)
app.add_middleware(_InteractiveActivityMiddleware)
app.add_middleware(_SlowRequestLogMiddleware)
# Who waits for each request, for the queue of the model (src/model_line.py).
from src.hoard_link import modelq as _modelq  # noqa: E402

app.add_middleware(_modelq.Middleware)
_modelq.watch_httpx("faustus")          # a probe or a check made with a client of its own says whose it is too

# ========= AUTH =========
from routes.auth_routes import setup_auth_routes, SESSION_COOKIE

if auth_disabled():
    from core.local_auth import LocalWorkspaceAccess
    auth_manager = LocalWorkspaceAccess()
else:
    auth_manager = AuthManager()
app.state.auth_manager = auth_manager
AUTH_ENABLED = not auth_disabled()
LOCALHOST_BYPASS = os.getenv("LOCALHOST_BYPASS", "false").lower() == "true"
if LOCALHOST_BYPASS:
    logger.warning("LOCALHOST_BYPASS is enabled, loopback requests bypass authentication. Do not expose this instance to a network.")

if AUTH_ENABLED:
    from src.dojo.teacher import authenticate_hub_teacher, uses_hub_bearer

    AUTH_EXEMPT_EXACT = {
        "/api/auth/setup",
        "/api/auth/signup",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/status",
        "/api/auth/features",
        "/api/auth/settings",
        "/api/auth/integrations/presets",
        "/api/health",
        "/api/version",
        # Spotify's OAuth redirect: the handler only exchanges a code together
        # with the single-use state + PKCE verifier of a login the owner started.
        "/api/spotify/callback",
        "/login",
        # PWA install/update surface (routes/pwa_routes.py): a service
        # worker registration and the manifest fetch both happen before any
        # session cookie exists — the very first visit to the public shell.
        "/sw.js",
        "/manifest.webmanifest",
    }
    AUTH_EXEMPT_PREFIXES = ["/static"]
    # Dynamic paths whose own handler proves identity via a path-embedded
    # secret instead of the session/bearer auth. The route handler at
    # routes/task_routes.py validates the per-task `webhook_token` itself
    # and returns 404 on mismatch, so the path is the credential — the
    # UI labels these URLs "no auth needed" precisely because external
    # callers (Zapier, n8n, curl) can't supply a session cookie. Without
    # this exemption AuthMiddleware rejects every POST with 401 before
    # the token is ever checked.
    import re as _re
    AUTH_EXEMPT_PATTERNS = [
        _re.compile(r"^/api/tasks/[^/]+/webhook/[^/]+/?$"),
    ]

    def _is_auth_exempt(path: str) -> bool:
        if path in AUTH_EXEMPT_EXACT:
            return True
        if any(path_is_route_or_child(path, p) for p in AUTH_EXEMPT_PREFIXES):
            return True
        return any(p.match(path) for p in AUTH_EXEMPT_PATTERNS)

    # In-memory token cache: prefix → list[(token_id, token_hash, owner, scopes)]. The DB
    # query was running on every API-bearer request and scanning bcrypt
    # checks linearly. With this cache, we hit the DB only when the cache
    # version bumps (token created/revoked) — see _token_cache_invalidate
    # in app.state, called by routes/api_token_routes.
    _token_cache: dict = {}
    _token_cache_lock = _asyncio.Lock()
    _token_cache_dirty = True

    def _token_cache_invalidate():
        nonlocal_dict = app.state.__dict__
        nonlocal_dict["_token_cache_dirty"] = True
    app.state.invalidate_token_cache = _token_cache_invalidate
    app.state._token_cache = _token_cache
    app.state._token_cache_dirty = True

    def _refresh_token_cache():
        """Rebuild the prefix→[(id,hash)] map from the DB."""
        from collections import defaultdict
        new_map = defaultdict(list)
        db = SessionLocal()
        try:
            rows = db.query(ApiToken).filter(ApiToken.is_active == True).all()
            for r in rows:
                owner_key = normalize_known_username(auth_manager.users, getattr(r, "owner", None))
                if not owner_key:
                    logger.warning(
                        "Ignoring active API token '%s' for unknown auth user '%s'",
                        getattr(r, "id", ""),
                        getattr(r, "owner", None),
                    )
                    continue
                scopes = [s.strip() for s in (getattr(r, "scopes", "") or "chat").split(",") if s.strip()]
                new_map[r.token_prefix].append((r.id, r.token_hash, owner_key, scopes))
        finally:
            db.close()
        _token_cache.clear()
        _token_cache.update(new_map)
        app.state._token_cache_dirty = False

    # Headers that prove a request was forwarded by a proxy/tunnel (cloudflared,
    # nginx, Caddy, Tailscale Funnel, …). cloudflared connects to the app FROM
    # 127.0.0.1, so without this check every tunneled request would look like
    # loopback and could bypass auth.
    _PROXY_FWD_HEADERS = (
        "cf-connecting-ip", "cf-ray", "cf-visitor",
        "x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded",
    )

    def _first_admin_username() -> Optional[str]:
        """The operator the LOCALHOST_BYPASS caller acts as: the first admin
        in auth.json (creation order), else the first user, else None (no
        users yet — the unconfigured path below handles that)."""
        try:
            users = auth_manager.users
        except Exception:
            return None
        for name, data in users.items():
            if isinstance(data, dict) and data.get("is_admin"):
                return name
        return next(iter(users), None)

    def _is_trusted_loopback(request: Request) -> bool:
        """True ONLY for a DIRECT loopback connection with no proxy/tunnel
        forwarding headers. A bare ``client.host in ('127.0.0.1','::1')`` check is
        unsafe behind a Cloudflare tunnel / reverse proxy: those connect from
        loopback, so a remote visitor would otherwise inherit local trust and
        slip past LOCALHOST_BYPASS or spoof the internal-tool path. Faustus's own
        in-process agent loopback calls carry none of these headers, so they still
        qualify."""
        host = request.client.host if request.client else None
        if host not in ("127.0.0.1", "::1"):
            return False
        for _h in _PROXY_FWD_HEADERS:
            if request.headers.get(_h):
                return False
        return True

    class AuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            path = get_application_route_path(request.scope)
            # A genuine CORS preflight (OPTIONS + Access-Control-Request-Method)
            # carries no credentials by design and must reach CORSMiddleware to be
            # answered. AuthMiddleware is the outermost middleware, so gating the
            # preflight on auth 401s it before CORS can respond -- which blocks
            # every cross-origin browser/WebView client before the real request
            # is sent. Let real preflights through (only OPTIONS w/ the ACRM
            # header; never a credentialed request).
            if is_cors_preflight(request.method, request.headers):
                return await call_next(request)
            if _is_auth_exempt(path):
                return await call_next(request)
            production_choice = (request.method == "POST" and path.startswith("/api/agora/x/")
                                 and is_production_choice(path.removeprefix("/api/agora/x/")))
            if production_choice and request.headers.get("Authorization"):
                return JSONResponse({"ok": False, "error": "Only the person's page can decide a production gate"},
                                    status_code=403)
            # In-process internal-tool token bypass. Used by the agent
            # tool layer when it HTTP-loopbacks to admin-gated routes
            # (no admin cookie available in that context). Restricted to
            # loopback clients + matching token to keep it locked down.
            try:
                from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN as _ITT, INTERNAL_TOOL_USER
                _hdr = request.headers.get(INTERNAL_TOOL_HEADER)
                if _hdr and secrets.compare_digest(_hdr, _ITT) and _is_trusted_loopback(request):
                    # Impersonation: when the agent's loopback call sets
                    # X-Odysseus-Owner, attribute the request to that user only
                    # if they exist. Authorization checks remain separate; this
                    # is just owner attribution for notes/calendar/etc.
                    _impersonate = (request.headers.get("X-Odysseus-Owner") or "").strip()
                    _auth_mgr = getattr(request.app.state, "auth_manager", None) or auth_manager
                    if _impersonate and _impersonate in getattr(_auth_mgr, "users", {}):
                        request.state.current_user = _impersonate
                    else:
                        request.state.current_user = INTERNAL_TOOL_USER
                    request.state.api_token = False
                    return await call_next(request)
            except Exception as _e:
                logger.warning("Internal tool auth header check failed", exc_info=_e)
            # The Hub forwards Dojo operations using its service credential.
            if uses_hub_bearer(request):
                try:
                    await _asyncio.to_thread(authenticate_hub_teacher, request)
                except HTTPException as exc:
                    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
                return await call_next(request)

            # Allow DIRECT localhost requests (internal service calls from
            # heartbeats etc.). Tunnel/proxy-forwarded requests are excluded by
            # _is_trusted_loopback so LOCALHOST_BYPASS can't be abused over a
            # Cloudflare tunnel / reverse proxy. Keep LOCALHOST_BYPASS=false for
            # network-exposed deployments regardless.
            if LOCALHOST_BYPASS and not production_choice and _is_trusted_loopback(request):
                # The bypass means "this loopback caller is the operator":
                # act as the first admin. Without a user on the request every
                # route with its own `get_current_user` check (email state,
                # research, projects, cookbook, diagnostics…) answered 401/403,
                # and the SPA's global 401 handler bounced the browser to
                # /login — which the bypass sent straight back to / — in a
                # reload loop. Seen live on the 7001 test instance.
                _bypass_user = _first_admin_username()
                if _bypass_user:
                    request.state.current_user = _bypass_user
                return await call_next(request)
            if not auth_manager.is_configured:
                # No users yet — redirect to login for first-time setup
                if not path.startswith("/api/"):
                    return RedirectResponse(
                        url=with_asgi_root_path(request.scope, "/login"),
                        status_code=302,
                    )
                return JSONResponse(status_code=401, content={"error": "Setup required"})

            # --- The Hub's own token, for exactly one read-only route ---
            # The Hub reads GET /api/family/fleet with the credential it shares with the family. That is not an
            # ``ody_`` API token and not a session cookie, so without this branch the request ends in a 401
            # before the handler can look at it. Anything else that carries that bearer (another method, another
            # path) gets no special treatment; a wrong bearer on this route is refused here.
            # The Hub's front page also shows the night's pieces and carries the person's decision on them.
            auth_header = request.headers.get("authorization", "")
            _night = path == "/api/night-shift" or path.startswith("/api/night-shift/")
            # ...and the mini apps: the Desk lists them, shows them and asks for new ones.
            _night = _night or path == "/api/miniapps" or path.startswith(("/api/miniapps/", "/api/family/things", "/api/family/material"))
            if ((_night or request.method == "GET" and path == "/api/family/fleet") and auth_header.startswith("Bearer ")
                    and not auth_header.startswith("Bearer ody_")):
                from src import hoard_hub as _hub_credential
                if await _asyncio.to_thread(_hub_credential.hub_bearer_matches, auth_header):
                    request.state.current_user = _first_admin_username() if _night else "hoard-hub"
                    request.state.api_token = False
                    return await call_next(request)
                return JSONResponse(status_code=401, content={"error": "Invalid Hub token"})

            # --- Bearer token auth (API tokens for external integrations) ---
            if auth_header.startswith("Bearer ody_"):
                raw_token = auth_header[7:]
                # Sanity check: tokens are "ody_" + 43 chars of base64
                if len(raw_token) < 12 or len(raw_token) > 100:
                    return JSONResponse(status_code=401, content={"error": "Invalid API token"})
                prefix = raw_token[:8]
                try:
                    if app.state._token_cache_dirty:
                        async with _token_cache_lock:
                            if app.state._token_cache_dirty:
                                await _asyncio.to_thread(_refresh_token_cache)
                    candidates = list(_token_cache.get(prefix, ()))
                    matched_id = None
                    matched_owner = None
                    matched_scopes = []
                    for tid, thash, owner, scopes in candidates:
                        if _bcrypt.checkpw(raw_token.encode(), thash.encode()):
                            matched_id = tid
                            matched_owner = owner
                            matched_scopes = scopes or []
                            break
                    if matched_id:
                        # AUTH-1 (B-011): deny by default. The middleware used
                        # to stamp the scopes and let the request through,
                        # leaving the check to whichever endpoint remembered —
                        # four of them did. `core/authz.py` says which routes a
                        # token may reach at all; the endpoint still decides the
                        # finer question of WHICH scope.
                        _allowed, _why = api_token_allowed(
                            request.method, path, matched_scopes)
                        if not _allowed:
                            logger.info(
                                "API token %s refused for %s %s: %s",
                                matched_id, request.method, path, _why,
                            )
                            return JSONResponse(status_code=403, content={"error": _why})
                        # Update last_used_at off the hot path. Doing it
                        # inline used to keep the request open across an
                        # extra commit; do it fire-and-forget instead.
                        async def _touch_last_used(tid: str):
                            def _do():
                                _db = SessionLocal()
                                try:
                                    _db.query(ApiToken).filter(ApiToken.id == tid).update(
                                        {"last_used_at": datetime.utcnow()}
                                    )
                                    _db.commit()
                                finally:
                                    _db.close()
                            try:
                                await _asyncio.to_thread(_do)
                            except Exception as _e:
                                logger.debug("Failed to update token last_used_at", exc_info=_e)
                        _asyncio.create_task(_touch_last_used(matched_id))
                        # Keep bearer-token callers out of normal cookie/user
                        request.state.current_user = "api"
                        request.state.api_token = True
                        request.state.api_token_id = matched_id
                        request.state.api_token_owner = matched_owner
                        request.state.api_token_scopes = matched_scopes
                        return await call_next(request)
                except Exception:
                    logger.warning("API token auth error", exc_info=False)
                # Invalid bearer token — reject immediately
                return JSONResponse(status_code=401, content={"error": "Invalid API token"})

            # --- Cookie-based session auth ---
            token = request.cookies.get(SESSION_COOKIE)
            if not auth_manager.validate_token(token):
                if path.startswith("/api/"):
                    return JSONResponse(status_code=401, content={"error": "Not authenticated"})
                return RedirectResponse(
                    url=with_asgi_root_path(request.scope, "/login"),
                    status_code=302,
                )

            # Attach current username to request state for downstream routes
            request.state.current_user = auth_manager.get_username_for_token(token)
            request.state.api_token = False
            return await call_next(request)

    app.add_middleware(AuthMiddleware)
    logger.info("Auth middleware enabled (AUTH_ENABLED=true)")
else:
    logger.info("Auth middleware disabled (set AUTH_ENABLED=true to enable)")

# ========= STATIC FILES =========
os.makedirs(STATIC_DIR, exist_ok=True)


class _RevalidatingStatic(StaticFiles):
    """Serve static assets normally, but force the browser to REVALIDATE
    source files (.js/.css/.html) on every load instead of serving a stale
    copy from disk cache. The app ships raw ES modules with no build step or
    versioned URLs, so browsers were caching modules across deploys — a code
    change wouldn't appear without a manual hard-refresh. `no-cache` keeps the
    cached bytes but requires a conditional request; unchanged files still
    return a cheap 304 (ETag/Last-Modified are preserved)."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if path.endswith((".js", ".css", ".html")):
            resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _RevalidatingStatic(directory=STATIC_DIR), name="static")

# ========= GENERATED IMAGES =========
@app.get("/api/generated-image/{filename}")
async def serve_generated_image(filename: str, request: Request):
    """Serve generated images from the data directory."""
    img_path = resolve_generated_image_path(filename)
    # SECURITY: filename is the only key, so anyone who knows / guesses a
    # 12-hex content hash could pull another user's image bytes. Require
    # auth and verify ownership via the gallery row (when one exists).
    try:
        from src.auth_helpers import get_current_user
        from core.database import SessionLocal as _SL, GalleryImage as _GI
        _user = get_current_user(request)
        if _user:
            _db = _SL()
            try:
                _row = _db.query(_GI).filter(_GI.filename == filename).first()
                # Generated-but-not-yet-imported images have no row → allow.
                # Row exists with a different owner → 404 (don't confirm existence).
                if _row is not None and _row.owner and _row.owner != _user:
                    raise HTTPException(status_code=404, detail="Image not found")
            finally:
                _db.close()
    except HTTPException:
        raise
    except Exception as _e:
        logger.warning("Image ownership verification failed for %r", filename, exc_info=_e)
    ext = filename.rsplit('.', 1)[-1].lower()
    mime = {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "webp": "image/webp", "gif": "image/gif",
        "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
        "mkv": "video/x-matroska", "m4v": "video/mp4",
    }.get(ext, "application/octet-stream")
    # Generated-image filenames are content hashes → the bytes for a given
    # filename never change. Cache them hard so the gallery doesn't
    # re-download every full-size image each time it's opened. `immutable`
    # tells the browser it never needs to revalidate within the max-age.
    return FileResponse(
        str(img_path),
        media_type=mime,
        headers=GENERATED_IMAGE_HEADERS,
    )

# ========= YOUTUBE INIT =========
from services.youtube import init_youtube
init_youtube()

# ========= RAG (vector document RAG) =========
# VectorRAG (ChromaDB-backed personal-document semantic search). Initialized
# lazily via get_rag_manager() — returns None if ChromaDB isn't reachable
# (no server running on the configured host:port), in which case personal-doc
# routes return a clean 503 instead of busy-retrying every request.
#
# Note: this was previously hardcoded off because chromadb 1.4.1 / pydantic
# 2.12 were mutually incompatible at the time. With the current pins
# (chromadb 1.5.x + pydantic 2.13.x) the init works and Personal Docs
# (POST /api/personal/add_directory etc.) is functional again.
from src.rag_singleton import get_rag_manager
rag_manager = get_rag_manager()
rag_available = rag_manager is not None
if rag_available:
    logger.info("Vector document RAG initialized")
else:
    logger.info(
        "Vector document RAG not available at startup "
        "(ChromaDB may not be reachable yet — routes will retry lazily)"
    )

# ========= IMPORT CONFIG =========
from src.config import config

# ========= COMPONENT INITIALIZATION =========
from src.app_initializer import initialize_managers

components = initialize_managers(BASE_DIR, rag_manager)

session_manager   = components["session_manager"]
from src.assistant_log import set_session_manager as _set_asst_sm
_set_asst_sm(session_manager)
# Set the global session manager singleton (used by core.models.Session.add_message)
from core.models import set_session_manager_instance
set_session_manager_instance(session_manager)
app.state.session_manager = session_manager
memory_manager    = components["memory_manager"]
memory_vector     = components.get("memory_vector")
upload_handler    = components["upload_handler"]
app.state.upload_handler = upload_handler
personal_docs_mgr = components["personal_docs_manager"]
app.state.personal_docs_manager = personal_docs_mgr
api_key_manager   = components["api_key_manager"]
preset_manager    = components["preset_manager"]
chat_processor    = components["chat_processor"]
research_handler  = components["research_handler"]
app.state.research_handler = research_handler
chat_handler      = components["chat_handler"]
model_discovery   = components["model_discovery"]
skills_manager    = components["skills_manager"]

# TTS
from services.tts import get_tts_service

tts_service = get_tts_service()
logger.info("TTS service initialized (provider managed via admin settings)")

# ========= EXCEPTION HANDLERS =========
@app.exception_handler(SessionNotFoundError)
async def session_not_found_handler(request: Request, exc: SessionNotFoundError):
    return JSONResponse(status_code=404, content={"error": "SESSION_NOT_FOUND", "message": str(exc)})

@app.exception_handler(InvalidFileUploadError)
async def invalid_file_upload_handler(request: Request, exc: InvalidFileUploadError):
    return JSONResponse(status_code=400, content={"error": "INVALID_FILE_UPLOAD", "message": str(exc)})

@app.exception_handler(LLMServiceError)
async def llm_service_error_handler(request: Request, exc: LLMServiceError):
    return JSONResponse(status_code=502, content={"error": "LLM_SERVICE_ERROR", "message": str(exc)})

@app.exception_handler(WebSearchError)
async def web_search_error_handler(request: Request, exc: WebSearchError):
    return JSONResponse(status_code=502, content={"error": "WEB_SEARCH_ERROR", "message": str(exc)})

# ========= WEBHOOK MANAGER =========
from src.webhook_manager import WebhookManager

webhook_manager = WebhookManager(api_key_manager=api_key_manager)

# ========= INCLUDE ROUTERS =========

# Auth
auth_router = setup_auth_routes(auth_manager)
app.include_router(auth_router)


@app.post("/api/activity/heartbeat")
async def activity_heartbeat():
    from src.interactive_gate import (
        mark_browser_activity,
        maybe_stop_background_tasks_for_heartbeat,
    )

    await mark_browser_activity()

    async def _stop_background():
        try:
            await maybe_stop_background_tasks_for_heartbeat(
                task_scheduler.stop_background_tasks_for_foreground
            )
        except Exception:
            logging.getLogger("app.foreground_gate").debug(
                "heartbeat task stop failed",
                exc_info=True,
            )

    background_supervisor.spawn(_stop_background(), name="heartbeat-gate-stop")
    return {"ok": True}


# Uploads
from routes.upload_routes import setup_upload_routes
upload_router, upload_cleanup_func = setup_upload_routes(upload_handler)
app.include_router(upload_router)
upload_cleanup_task = None

# Emoji SVG proxy (same-origin, lazy-cached Twemoji) — lets the chat render
# emojis as flat SVG instead of system color glyphs.
from routes.emoji_routes import setup_emoji_routes
app.include_router(setup_emoji_routes())
from routes.sandbox_routes import setup_sandbox_routes
app.include_router(setup_sandbox_routes())

# Sessions
from routes.session_routes import setup_session_routes
session_config = {"REQUEST_TIMEOUT": REQUEST_TIMEOUT, "OPENAI_API_KEY": OPENAI_API_KEY, "SESSIONS_FILE": SESSIONS_FILE}
app.include_router(setup_session_routes(
    session_manager,
    session_config,
    webhook_manager=webhook_manager,
    upload_handler=upload_handler,
))

# Admin Danger Zone wipes (Settings → System → Danger Zone)
from routes.conversation_objective_routes import setup_conversation_objective_routes
app.include_router(setup_conversation_objective_routes())

from routes.admin_wipe.admin_wipe_routes import setup_admin_wipe_routes
app.include_router(setup_admin_wipe_routes(session_manager))

# Memory
from routes.memory.memory_routes import setup_memory_routes
memory_router = setup_memory_routes(memory_manager, session_manager, memory_vector=memory_vector)
app.include_router(memory_router)
# The bundled skill library and the selector live under /api/skills/... too:
# registered BEFORE the skills router so its `/{skill_id}` catch-all never
# swallows `/library` or `/selector`.
from routes.skill_library_routes import setup_skill_library_routes
app.include_router(setup_skill_library_routes())
from routes.skill_selector_routes import setup_skill_selector_routes
app.include_router(setup_skill_selector_routes())
from routes.skills_routes import setup_skills_routes
app.include_router(setup_skills_routes(skills_manager))
from routes.instruction_portability_routes import setup_instruction_portability_routes
app.include_router(setup_instruction_portability_routes(skills_manager, session_manager))
# Bring Claude Code / Codex / Cursor setups in; named delegation routes; the
# conversations MCP server's client config.
from routes.agent_import_routes import setup_agent_import_routes
from routes.delegation_routes_api import setup_delegation_routes_routes
from routes.conversations_mcp_routes import setup_conversations_mcp_routes
app.include_router(setup_agent_import_routes(memory_manager, memory_vector, skills_manager))
app.include_router(setup_delegation_routes_routes())
app.include_router(setup_conversations_mcp_routes())
from routes.spotify_routes import setup_spotify_routes
app.include_router(setup_spotify_routes())
# Harness refinement proposals (src/harness_refinement/): pending edits to the
# project instructions, a skill, a memory or a sub-agent spec. Approve/reject/undo
# are human-only (require_human).
from routes.harness_proposals_routes import setup_harness_proposals_routes
app.include_router(setup_harness_proposals_routes(memory_vector=memory_vector))
# Design check of UI edits with the design workshop's rules (src/design_hook).
from routes.design_hook_routes import setup_design_hook_routes
app.include_router(setup_design_hook_routes())
# Stack of whatever blocks the event loop for seconds (src/loop_watchdog).
from routes.loop_watchdog_routes import setup_loop_watchdog_routes
app.include_router(setup_loop_watchdog_routes())
# A25: git-backed skill sources (pinned revision, verified update, rollback).
from routes.skill_source_routes import setup_skill_source_routes
app.include_router(setup_skill_source_routes())

# Phase 0 contracts: the backend catalogue and a pure manifest validator.
# Read-only by construction — no DB, no filesystem, no process.
from routes.contracts_routes import setup_contracts_routes
app.include_router(setup_contracts_routes())

# ARCH-03: the effective configuration explainer (global -> project ->
# role/preset -> model -> turn), and the prompt-blocks preview built off the
# same assembly a real turn uses. Read-only, like the contracts routes above.
from routes.config_routes import setup_config_routes
app.include_router(setup_config_routes())

# TOOL-01: the one catalogue of everything the agent can be offered, and a
# dry-run that validates arguments without ever executing.
from routes.tool_registry_routes import setup_tool_registry_routes
app.include_router(setup_tool_registry_routes())

# Approval cards. Reading and requesting are admin (the tool layer opens
# them); granting and denying are require_human, which the agent's loopback
# token does not open.
from routes.approvals_routes import setup_approvals_routes
app.include_router(setup_approvals_routes())
from routes.approval_inbox_routes import setup_approval_inbox_routes
app.include_router(setup_approval_inbox_routes())
from routes.dojo_routes import setup_dojo_routes
app.include_router(setup_dojo_routes(skills_manager, memory_manager, memory_vector))

# Shadow mode / confidence-tiered auto-approval (feature 2): read-only stats
# are admin, changing the mode setting or a family's promotion is
# require_human -- same split as the approval cards just above.
from routes.approval_autonomy_routes import setup_approval_autonomy_routes
app.include_router(setup_approval_autonomy_routes())
from routes.spend_cap_routes import setup_spend_cap_routes
app.include_router(setup_spend_cap_routes())
from routes.model_hedge_routes import setup_model_hedge_routes
app.include_router(setup_model_hedge_routes())

# Asyncio task snapshot for diagnosing a turn that hangs inside the process
# (a lock or slot wait with the model server idle). Admin only, read-only.
from routes.debug_tasks_routes import setup_debug_tasks_routes
app.include_router(setup_debug_tasks_routes())

# Durable workflows. Admin, like the rest of the tool layer: the place a
# person is actually required is a `human_approval` node inside the run, and
# that is gated by require_human on the approvals routes.
from routes.workflows_routes import setup_workflows_routes
app.include_router(setup_workflows_routes())
# A26-A30: harness evolution — propose/validate/evaluate/promote a
# CandidatePatch against the running harness's own versioned revisions.
from routes.evolution_routes import setup_evolution_routes
app.include_router(setup_evolution_routes())

# The Context Engine: what a model is told, and the ledger of what it was told.
# Reads are owner-scoped and open to the tool layer; writes are admin. The two
# that are require_human are the two the model does not get to decide: importing
# project notes for real (they become standing context in every later prompt)
# and running the maintenance pass (it prunes the ledger and vacuums the store).
# `POST /compile` stamps the session's owner over anything the body carries —
# without that, an administrative compile endpoint is a way to read somebody
# else's memory by asking for it.
from routes.context_engine_routes import setup_context_engine_routes
app.include_router(setup_context_engine_routes())

# The second brain: a markdown vault (`src/brain/`) mirroring memories,
# personal notes and typed entities into human-editable files, plus free
# notes, a note graph and entity relations over time. Owner-scoped like the
# memory routes above — any authenticated user reads and writes their own
# vault; only PUT /settings (an admin-wide default) is admin-only.
from routes.brain_routes import setup_brain_routes
app.include_router(setup_brain_routes())

# Observations: a short note per useful tool call, written by the small model in the
# background, searchable in three steps (src/observations; settings agent_observations_*).
# `install()` attaches its listeners to the lifecycle hooks (post_tool, turn_start, turn_end,
# session_start); the HTTP routes read the same store.
from routes.observations_routes import setup_observations_routes
from src import observations as _observations
app.include_router(setup_observations_routes())
_observations.install()

# One query across chats, brain, notes, documents, gallery, skills and the
# board, mixed by rank (Ctrl+K "Everywhere"; src/unified_search.py).
from routes.unified_search_routes import setup_unified_search_routes
app.include_router(setup_unified_search_routes())

# Staged review of a working tree: diff, static analysis on the added lines,
# the related tests, then a model that reads all of that (src/staged_review.py).
from routes.staged_review_routes import setup_staged_review_routes
app.include_router(setup_staged_review_routes())

# `/github` in the composer: labels, release notes and release checks with gh
# (src/github_ops.py); the label sync is a remote write behind policy + approval.
from routes.github_routes import setup_github_routes
app.include_router(setup_github_routes())

# find_symbol/callers/tests_for HTTP surface (Lote 38, IDX-02/IDX-03).
from routes.code_index_routes import setup_code_index_routes
app.include_router(setup_code_index_routes())

# OBS-01: the HTTP door onto `src.agent_runs.trace_for_call` — reconstruct
# a call_id's events/artifact/receipt without importing the module directly.
from routes.observability_routes import setup_observability_routes
app.include_router(setup_observability_routes())

# Trajectory gate: declarative, CI-style assertions over one recorded agent
# run (src/trajectory_gate.py) — GET/POST /api/agent-runs/{run_id}/gate.
from routes.trajectory_gate_routes import setup_trajectory_gate_routes
app.include_router(setup_trajectory_gate_routes())

# OPS-07 / EVAL-03: remote-run cost report and the chaos-fixture dry-run door.
from routes.ops_routes import setup_ops_routes
app.include_router(setup_ops_routes())

# Agora #206: adversarial prompt-injection battery (admin, async job).
from routes.eval_injection_routes import setup_eval_injection_routes
app.include_router(setup_eval_injection_routes())

# Media renders on a separate engine. There is deliberately no endpoint that
# takes a graph: a caller picks an approved template and fills its declared
# inputs, and that is the whole surface.
from routes.media_routes import setup_media_routes
app.include_router(setup_media_routes())
from routes.local_video_routes import setup_local_video_routes
app.include_router(setup_local_video_routes())
from routes.artifact_routes import setup_artifact_routes
app.include_router(setup_artifact_routes())

# MEDIA-03: non-destructive image editing (layers/ops/export) on top of
# src/media_edit_projects.py. A separate router from media_routes on purpose
# (see routes/media_edit_routes.py's module docstring).
from routes.media_edit_routes import setup_media_edit_routes
app.include_router(setup_media_edit_routes())

# CONN-01: the connection center's HTTP surface (scopes/revoke/call) on top
# of the existing src/integrations.py credential store.
from routes.integrations_routes import setup_integrations_routes
app.include_router(setup_integrations_routes())
from routes.channel_connection_routes import setup_channel_connection_routes
app.include_router(setup_channel_connection_routes())

# "Prove it": a change set is assembled from records Faustus already keeps and
# judged by src/prove.py. Nothing is stored — asking twice about the same job
# gives the same fingerprint, which is what makes it a report.
from routes.changesets_routes import setup_changesets_routes, setup_doctor_routes
app.include_router(setup_changesets_routes())
from routes.budget_routes import setup_budget_routes
app.include_router(setup_budget_routes())
from routes.period_budget_routes import setup_period_budget_routes
app.include_router(setup_period_budget_routes())
from routes.stalled_routes import setup_stalled_routes
app.include_router(setup_stalled_routes(lambda: task_scheduler))
# Creator plan (docs/spec/creator/): documents/profile (WP02) and model
# identity (WP06). Both answer 404 unless `creator_enabled`.
from routes.creator_routes import setup_creator_routes
app.include_router(setup_creator_routes())
from routes.model_identity_routes import setup_model_identity_routes
app.include_router(setup_model_identity_routes())
from routes.creator_library_routes import setup_creator_library_routes  # WP03
app.include_router(setup_creator_library_routes())
from routes.creator_capability_routes import setup_creator_capability_routes  # WP07
app.include_router(setup_creator_capability_routes())
from routes.creator_model_explorer_routes import setup_creator_model_explorer_routes  # WP08
app.include_router(setup_creator_model_explorer_routes())
from routes.creator_preflight_routes import setup_creator_preflight_routes  # WP09
app.include_router(setup_creator_preflight_routes())
from routes.creator_resources_routes import setup_creator_resources_routes  # WP30
app.include_router(setup_creator_resources_routes())
from routes.creator_ingest_routes import setup_creator_ingest_routes  # WP04
app.include_router(setup_creator_ingest_routes())
from routes.creator_adapter_routes import setup_creator_adapter_routes  # WP10
app.include_router(setup_creator_adapter_routes())
from routes.creator_goal_routes import setup_creator_goal_routes  # WP27
app.include_router(setup_creator_goal_routes())
from routes.creator_plugin_routes import setup_creator_plugin_routes  # WP32
app.include_router(setup_creator_plugin_routes())
from routes.creator_preset_routes import setup_creator_preset_routes  # WP41
app.include_router(setup_creator_preset_routes())
from routes.creator_recipe_routes import setup_creator_recipe_routes  # WP11
app.include_router(setup_creator_recipe_routes())
from routes.creator_timeline_routes import setup_creator_timeline_routes  # WP13
app.include_router(setup_creator_timeline_routes())
from routes.creator_plan_routes import setup_creator_plan_routes  # WP22
app.include_router(setup_creator_plan_routes())
from routes.creator_asr_routes import setup_creator_asr_routes  # WP15
app.include_router(setup_creator_asr_routes())
from routes.creator_render_routes import setup_creator_render_routes  # WP14
app.include_router(setup_creator_render_routes())
from routes.creator_canvas_routes import setup_creator_canvas_routes  # WP20
app.include_router(setup_creator_canvas_routes())
from routes.creator_subtitle_routes import setup_creator_subtitle_routes  # WP16
app.include_router(setup_creator_subtitle_routes())
from routes.creator_voice_routes import setup_creator_voice_routes, setup_creator_consent_routes  # WP18
app.include_router(setup_creator_voice_routes())
app.include_router(setup_creator_consent_routes())
from routes.creator_music_routes import setup_creator_music_routes  # WP24
app.include_router(setup_creator_music_routes())

# What this machine can actually do. Every probe already existed; this is the
# one place that asks them all and puts the fix in the sentence.
app.include_router(setup_doctor_routes())

# Chat
from routes.chat_routes import setup_chat_routes
from routes.hoard_copilot_routes import setup_hoard_copilot_routes
app.include_router(setup_hoard_copilot_routes(session_manager))
chat_router = setup_chat_routes(
    session_manager, chat_handler, chat_processor,
    memory_manager, research_handler, upload_handler,
    memory_vector=memory_vector,
    webhook_manager=webhook_manager,
    skills_manager=skills_manager,
)
app.include_router(chat_router)
from src.group_orchestrator import GroupCoordinator, NativeGroupBridge
from routes.group_routes import setup_group_routes
_group_chat_endpoint = next(route.endpoint for route in chat_router.routes if route.path == "/api/chat_stream")
# AG-UI 1.0: any AG-UI client drives a Faustus turn through the same chat endpoint.
from routes.agui_routes import setup_agui_routes
app.include_router(setup_agui_routes(session_manager, _group_chat_endpoint, app))
_group_bridge = NativeGroupBridge(session_manager, _group_chat_endpoint, app)
group_coordinator = GroupCoordinator(_group_bridge, _group_bridge)
app.include_router(setup_group_routes(group_coordinator))

# Research (background deep-research tasks)
from routes.research.research_routes import setup_research_routes
app.include_router(setup_research_routes(research_handler, session_manager=session_manager))

# ACT-05: GET /api/queue merges agent-run/bg-job/research/media-render queues
# into one owner-scoped list; POST .../priority reorders the one of them
# (agent runs) that actually has an ordered queue to reorder.
from routes.queue_routes import setup_queue_routes
app.include_router(setup_queue_routes(research_handler, session_manager=session_manager))

# History
from routes.history.history_routes import setup_history_routes
app.include_router(setup_history_routes(session_manager, upload_handler=upload_handler, include_compact=False))

# Search
from routes.search.search_routes import setup_search_routes
app.include_router(setup_search_routes(config))

# Presets
from routes.preset_routes import setup_preset_routes
app.include_router(setup_preset_routes(preset_manager))

# P1 UX-10: reusable prompt templates
from routes.prompts_routes import setup_prompt_routes
app.include_router(setup_prompt_routes())

# P1 ACT-02: notification preferences, dedupe and the in-app tray's feed
from routes.notifications_routes import setup_notification_routes
app.include_router(setup_notification_routes())

# Diagnostics
from routes.diagnostics_routes import setup_diagnostics_routes
app.include_router(setup_diagnostics_routes(rag_manager, rag_available, research_handler, memory_vector))

# RAG trace: what the chat retrieves for a question and what the default model answers with it
from routes.rag_trace_routes import setup_rag_trace_routes
app.include_router(setup_rag_trace_routes())

from routes.command_guard_routes import setup_command_guard_routes
app.include_router(setup_command_guard_routes())

from routes.tool_arg_policy_routes import setup_tool_arg_policy_routes
app.include_router(setup_tool_arg_policy_routes())
from routes.lifecycle_hooks_routes import setup_lifecycle_hooks_routes
app.include_router(setup_lifecycle_hooks_routes())
from routes.project_rules_routes import setup_project_rules_routes
app.include_router(setup_project_rules_routes())
from routes.instincts_routes import setup_instincts_routes
app.include_router(setup_instincts_routes())

from routes.privacy_routes import setup_privacy_routes
app.include_router(setup_privacy_routes())

# Cleanup
from routes.cleanup.cleanup_routes import setup_cleanup_routes
app.include_router(setup_cleanup_routes(session_manager))

# Personal docs
from routes.personal_routes import setup_personal_routes
app.include_router(setup_personal_routes(personal_docs_mgr, rag_manager, rag_available))

# Embedding model management
from routes.embedding_routes import setup_embedding_routes
app.include_router(setup_embedding_routes())

# Models
from routes.model_routes import setup_model_routes
app.include_router(setup_model_routes(model_discovery))

# GitHub Copilot device-flow login
from routes.copilot_routes import setup_copilot_routes
app.include_router(setup_copilot_routes())

# ChatGPT Subscription device-flow login
from routes.chatgpt_subscription_routes import setup_chatgpt_subscription_routes
app.include_router(setup_chatgpt_subscription_routes())

# TTS
from routes.tts_routes import setup_tts_routes
app.include_router(setup_tts_routes(tts_service))

# STT
from services.stt import get_stt_service
stt_service = get_stt_service()
from routes.stt_routes import setup_stt_routes
app.include_router(setup_stt_routes(stt_service))
logger.info("STT service initialized (provider managed via settings)")

# Streaming voice sessions over the ordinary chat (audio in, transcripts, speech out).
from services.voice_stream import VoiceSessionManager, native_turn_starter, session_owner_check
from routes.voice_stream_routes import setup_voice_stream_routes
voice_sessions = VoiceSessionManager(
    stt=stt_service, tts=tts_service,
    start_turn=native_turn_starter(app, _group_chat_endpoint),
    session_check=session_owner_check(session_manager),
)
app.state.voice_sessions = voice_sessions
app.include_router(setup_voice_stream_routes(voice_sessions))

# Voice turn latency timeline (speech end -> text -> first token -> first audio).
from routes.voice_timeline_routes import setup_voice_timeline_routes
app.include_router(setup_voice_timeline_routes())

# Dictate anywhere (push-to-talk paste into whatever app has focus, Windows-only)
from routes.dictation_routes import setup_dictation_routes
app.include_router(setup_dictation_routes(stt_service))

# Meeting notes (record/upload -> chunked transcript -> local-model notes)
from routes.meetings_routes import setup_meetings_routes
app.include_router(setup_meetings_routes())

# Documents (artifacts/canvas)
from routes.document.document_routes import setup_document_routes
document_router = setup_document_routes(session_manager, upload_handler)
app.include_router(document_router)

# Signatures (reusable image stamps)
from routes.signature_routes import setup_signature_routes
app.include_router(setup_signature_routes())

# Gallery (image library)
from routes.gallery.gallery_routes import setup_gallery_routes
app.include_router(setup_gallery_routes())

# Persisted image-editor drafts (server-backed projects)
from routes.editor_draft_routes import setup_editor_draft_routes
app.include_router(setup_editor_draft_routes())

# Evidence inspector (BENCH-03): resolve an EvidenceRef back to its source
from routes.evidence_routes import setup_evidence_routes
app.include_router(setup_evidence_routes())

# Scheduled tasks + event bus
from src.task_scheduler import TaskScheduler
task_scheduler = TaskScheduler(session_manager)
from src.event_bus import set_task_scheduler
set_task_scheduler(task_scheduler)
from routes.task.task_routes import setup_task_routes
app.include_router(setup_task_routes(task_scheduler))

from routes.assistant_routes import setup_assistant_routes
app.include_router(setup_assistant_routes(task_scheduler))

# Calendar (CalDAV)
from routes.calendar_routes import setup_calendar_routes
calendar_router = setup_calendar_routes(upload_handler=upload_handler)
app.include_router(calendar_router)

# Google OAuth client setup (G3.1/G3.2): Settings › Integrations › Google —
# shared by the Calendar and Gmail OAuth flows above.
from routes.google_oauth_routes import setup_google_oauth_routes
app.include_router(setup_google_oauth_routes())

# Shell (user-facing command execution)
from routes.shell_routes import setup_shell_routes
app.include_router(setup_shell_routes())
from routes.shell_command_routes import setup_shell_command_routes
app.include_router(setup_shell_command_routes())

# Cookbook (model download/serve/cache, cookbook state sync)
from routes.cookbook_routes import setup_cookbook_routes
app.include_router(setup_cookbook_routes())

from routes.workspace_routes import setup_workspace_routes
app.include_router(setup_workspace_routes())

# Trust-on-first-use for a folder's own AGENTS.md / CLAUDE.md / .cursorrules
# (src/workspace_trust.py): those files reach the SYSTEM prompt of every turn, so
# a folder Faustus has never seen has to be approved once, sealed to the files'
# content digest.
from routes.workspace_trust_routes import setup_workspace_trust_routes
app.include_router(setup_workspace_trust_routes())

# What an OpenAI-compatible model endpoint declares vs what it was observed to do
# (src/openai_probes.py): supported / unsupported / unknown, filed per endpoint revision.
from routes.model_probe_routes import setup_model_probe_routes
app.include_router(setup_model_probe_routes())

# Projects (chat folder + workspace + standing instructions + file-backed memory)
from routes.project_routes import setup_project_routes
app.include_router(setup_project_routes())
from routes.project_workspace_routes import setup_project_workspace_routes
app.include_router(setup_project_workspace_routes())

from routes.coordination_routes import setup_coordination_routes
app.include_router(setup_coordination_routes())

# Version-control panel (OBJ-4): git repos under the owner's linked project
# folders -- status, log, branches, commit detail/diff, checkout/fetch/pull/
# push/sync/stage/unstage/discard/commit (src/git_panel.py).
from routes.git_routes import setup_git_routes
app.include_router(setup_git_routes())

# Project work board (Lote 92 / OBJ-6): per-project issues (FAU-12 style ids)
# -- list/ready/summary, create/update/claim/comment/link/ref, import from
# OBJETIVOS.md/PENDIENTES.md/backlog.json, markdown export (src/project_board.py).
from routes.board_routes import setup_board_routes
app.include_router(setup_board_routes())

# Model architecture from metadata, not from a model's name (INF-01 §A):
# GET /api/models/architecture -- dense/moe/unknown, MoE, MTP, source and
# provenance (src/model_architecture.py).
from routes.model_architecture_routes import setup_model_architecture_routes
app.include_router(setup_model_architecture_routes())

# Capability assessment and per-session launch receipts (INF-02 §06/§07):
# POST /api/model/serve/assess, GET/POST /api/model/serve/{id}/receipt|verify
# -- support/effective/benefit kept as three separate axes, never collapsed
# into a boolean (src/inference_capabilities.py, src/launch_receipts.py).
from routes.inference_routes import setup_inference_routes
app.include_router(setup_inference_routes())

# Copyable Cookbook job logs: command, exit code, stdout/stderr (src/cookbook_job_logs.py).
from routes.cookbook_logs_routes import setup_cookbook_logs_routes
app.include_router(setup_cookbook_logs_routes())

# "Optimize for my machine" benchmark (INF-04 §09/§10): plan/start/cancel a
# deterministic, budgeted benchmark run against installed models only (no
# downloads/installs/engine restarts), and compare two runs against the
# activation policy of §13 (src/bench/{suites,runner,profiles}.py).
from routes.benchmark_routes import setup_benchmark_routes
app.include_router(setup_benchmark_routes())

# Physical GPU topology, per-GPU memory budgets, manual transport
# annotations and the three separately-tracked context limits (INF-05
# §11/§14 Lote A): GET /api/hardware/topology|budget|context-limits,
# POST /api/hardware/topology/annotate (src/gpu_topology.py,
# src/memory_budget.py).
from routes.hardware_routes import setup_hardware_routes
app.include_router(setup_hardware_routes())

# Excursos (side threads, CONTRATO_EXCURSOS Lote A + CONTRATO_CABLES2 F1/F2
# Lote A): side-thread creation, wiring panel data, thought-map, context
# preview, reference cables, wired document/note materials, and per-turn
# stale-wire flags (src/side_threads.py).
from routes.side_thread_routes import setup_side_thread_routes
app.include_router(setup_side_thread_routes(session_manager))

# Behaviour modes (CONTRATO_MODOS Lote A): the conversational-stance catalog
# (built-in + user-created), per-session override, global default setting,
# and the check-a-sample-reply preview endpoint (src/behavior_modes.py).
from routes.behavior_mode_routes import setup_behavior_mode_routes
app.include_router(setup_behavior_mode_routes(session_manager))

# Manual condense of a turn range (CONTRATO_CABLES2 F3 Lote A): preview,
# condense, expand — a user-requested one-time collapse of settled history,
# distinct from the automatic context-window compaction in
# src/context_compactor.py (src/condense.py).
from routes.condense_routes import setup_condense_routes
app.include_router(setup_condense_routes(session_manager))

# Fold a long answer or tool output into five levels of detail (src/text_fold.py).
from routes.text_fold_routes import setup_text_fold_routes
app.include_router(setup_text_fold_routes())

# Observable strategy + recipes (CMP-09/CMP-12): GET/PUT /api/strategy/profile,
# POST /api/strategy/preview, GET /api/recipes, POST /api/recipes/from-run/{run_id}
# (src/strategy_policy.py, src/recipes.py).
from routes.strategy_routes import setup_strategy_routes
app.include_router(setup_strategy_routes())
# Learned recipes, derived results with selective rebuild, decision map (src/derivation_ops.py).
from routes.derivation_routes import setup_derivation_routes
app.include_router(setup_derivation_routes())
# Reproducible delivery packages (Hangar E33, src/delivery_package.py).
from routes.delivery_routes import setup_delivery_routes
app.include_router(setup_delivery_routes())
# App Dock (src/app_dock.py): a Hoard open beside the chat, the agent acting in it.
from routes.app_dock_routes import setup_app_dock_routes
app.include_router(setup_app_dock_routes())
# The one connection of events of a browser, for every chat its windows show (src/live_events.py).
from routes.live_events_routes import setup_live_events_routes
app.include_router(setup_live_events_routes())
# Modern web guidance (src/web_guidance.py): the vendored guides, searched and read.
from routes.web_guidance_routes import setup_web_guidance_routes
app.include_router(setup_web_guidance_routes())
# Pizarra (src/pizarra.py) and Hoja (src/hoja.py): work surfaces the person and the agent edit together.
from routes.pizarra_routes import setup_pizarra_routes
app.include_router(setup_pizarra_routes())
from routes.sheet_routes import setup_sheet_routes
app.include_router(setup_sheet_routes())
# Annotations and guided review (src/annotations.py): notes on plans, files, local pages and diffs, back to the agent.
from routes.annotation_routes import setup_annotation_routes
app.include_router(setup_annotation_routes())
# User panels (src/panels.py) and Loop Cards (src/loop_card.py).
from routes.panel_routes import setup_panel_routes
app.include_router(setup_panel_routes())
# Mini apps (src/miniapps): made from a sentence, used in the conversation, in their own window and on the phone.
from routes.miniapp_routes import setup_miniapp_routes
app.include_router(setup_miniapp_routes())
# ...and the kept ones answer as the things of any app of the family: the Desk of the Hub shows them.
from src.miniapps.things import install as _install_miniapp_things
_install_miniapp_things(app)
from routes.loop_card_routes import setup_loop_card_routes
app.include_router(setup_loop_card_routes())
# Draft with an elephant, review with goldfish (src/goldfish.py).
from routes.goldfish_routes import setup_goldfish_routes
app.include_router(setup_goldfish_routes())

# Isolated, comparable alternatives (W2-G / CMP-13): worktree/snapshot_dir/
# doc_version experiments, three-way apply/combine against the main copy
# (src/alternatives.py).
from routes.alternatives_routes import setup_alternatives_routes
app.include_router(setup_alternatives_routes())

# Same-origin favicon proxy for Studio's activity-rail source chips
# (GET /api/favicon?domain=<host>) -- SSRF-guarded fetch, disk cache.
from routes.favicon_routes import setup_favicon_routes
app.include_router(setup_favicon_routes())

# Versioned requirements (ADP-18/19/20): REQ-N ids with immutable revisions,
# implements/tests/evidences/issue links, a linked/implemented/tested/
# verified/stale coverage matrix, and a budgeted per-task projection
# (src/requirements/).
from routes.requirements_routes import setup_requirements_routes
app.include_router(setup_requirements_routes())

# Knowledge neighborhood (W2-D / CMP-04): typed requirement -> decision ->
# symbol -> test -> run neighbors for one file or requirement, reading
# requirements/evidence, project_board and the code index without a second
# store of record (src/knowledge_neighborhood.py).
from routes.knowledge_routes import setup_knowledge_routes
app.include_router(setup_knowledge_routes())

# External runtimes (W2-H / CMP-06): READ-ONLY adapter config/status for an
# externally configured Herdr runtime -- GET/PUT herdr/config, GET
# herdr/version, GET herdr/sessions (src/external_runtimes/herdr.py). Never
# sends anything TO Herdr; wire contract pending validation against a real
# instance (see docs/api/external_runtimes.md).
from routes.external_runtimes_routes import setup_external_runtimes_routes
app.include_router(setup_external_runtimes_routes())

# Attention priority in Activity (W1-A / ADP-11): approval/question/queue/
# disconnect/finished-unreviewed ranking + per-user read marks (src/attention.py).
from routes.attention_routes import setup_attention_routes
app.include_router(setup_attention_routes())

# What is running right now, in one document (src/farm_state.py): chat turns, the
# sub-agents under them, dispatch jobs, workflows and the period budget. Read-only.
from routes.farm_routes import setup_farm_routes
app.include_router(setup_farm_routes())

# Wiki-links/backlinks between Documents (W1-E / ADP-06): [[Title]] /
# [[doc:<id>]] parsing, reconstructible index (src/document_links.py).
from routes.document_links_routes import setup_document_links_routes
app.include_router(setup_document_links_routes())

# Comments anchored to a quote+context inside a Document (W1-E / ADP-05):
# relocate-on-save, accept-at-anchor only (src/document_comments.py).
from routes.document_comments_routes import setup_document_comments_routes
app.include_router(setup_document_comments_routes())

# Per-endpoint OpenRouter options (OBJ-8 Lote A2): provider preferences,
# opt-in web search, native model fallback (src/openrouter_options.py).
from routes.openrouter_routes import setup_openrouter_routes
app.include_router(setup_openrouter_routes())

# MOD-05: measured router for local models -- config/preview/log/stats
# (src/model_router.py). Off by default (RouterConfig.enabled=False); see
# that module's docstring for the "no silent paid escalation" contract.
from routes.model_router_routes import setup_model_router_routes
app.include_router(setup_model_router_routes())

# Model scorecard: per-model reliability metrics of agent turns (src/scorecard.py).
from routes.scorecard_routes import setup_scorecard_routes
app.include_router(setup_scorecard_routes())

# Learned memory: the store that scores, decays and inverts what it learned
# from turn outcomes (src/memory_engine.py + src/memory_curator.py).
from routes.memory_engine_routes import setup_memory_engine_routes
app.include_router(setup_memory_engine_routes())

# Journal of memory changes with undo (src/memory_journal.py, #242).
from routes.memory_journal_routes import setup_memory_journal_routes
app.include_router(setup_memory_journal_routes(memory_vector=memory_vector))
try:
    from src import memory_journal as _memory_journal
    _memory_journal.prune()  # retention pass (at most one a day afterwards)
except Exception:  # noqa: BLE001 - housekeeping never blocks startup
    pass

# Grounding lint: compiled memory checked against the evidence it cites
# (src/memory_grounding.py).
from routes.memory_grounding_routes import setup_memory_grounding_routes
app.include_router(setup_memory_grounding_routes())

# Specialist experts: a local agent with its own corpus — profile + rubric,
# the user's own PDFs on disk, and citations that resolve back to the page
# (services/experts.py).
from routes.expert_routes import setup_expert_routes
app.include_router(setup_expert_routes())

# Agent runners: the CLI agents `ollama launch` knows, merged with Faustus's
# own table of how to run ONE task with each of them, so a dispatched task can
# name a `runner` and an agent Faustus did not write does the work inside the
# same harness (src/agent_runners.py, src/external_worker.py). The catalogue
# reads; POST /{key}/launch installs, is admin-only and is blocked from app_api.
from routes.agent_runner_routes import setup_agent_runner_routes
app.include_router(setup_agent_runner_routes())
from routes.thread_agent_routes import setup_thread_agent_routes
app.include_router(setup_thread_agent_routes())
# Delivery walkthrough (WALKTHROUGH.md): the turn summary's «Vídeo-recorrido» and the
# task_walkthrough MCP server record a journey through a finished app with Prospero.
from routes.task_walkthrough_routes import setup_task_walkthrough_routes
app.include_router(setup_task_walkthrough_routes())

# Agent definitions: an agent as a FILE (src/agent_defs.py) — what it may use,
# what it may touch, where it runs — so a dispatched task can name one and the
# worker starts under it. Reads only; the page shows resolved rules and the
# files that would not load, each with its reason.
from routes.agent_def_routes import setup_agent_def_routes
app.include_router(setup_agent_def_routes())
from routes.coworker_routes import setup_coworker_routes
app.include_router(setup_coworker_routes())

# Agent profiles: the orthogonal half of a definition (src/agent_profiles/) —
# how far a mission pushes, which versioned policies it references, and what
# the EFFECTIVE configuration of a run would be before anything runs. Reads
# only, and `POST /resolve` is a preview: it takes the owner from the session
# and the project from that session's binding, never from the body.
from routes.agent_profiles_routes import setup_agent_profiles_routes
app.include_router(setup_agent_profiles_routes())

# Model tournament: the same prompt to N models blind and in parallel, then
# rounds of explicit fusion over the anonymised answers, then a judged ranking
# (src/tournament.py). Extends the A/B comparator below, it does not replace it.
from routes.tournament_routes import setup_tournament_routes
app.include_router(setup_tournament_routes())

# Council: a durable room where several models think and exactly one of them
# acts (src/council/). Admin, like Tournament — a room spends every GPU on the
# box — and owner-scoped inside that: another owner's room answers 404, never
# 403. The `agent_council` flag gates EXECUTION only (POST /messages and
# /commands); every read keeps answering, because turning the feature off is a
# decision about what may run, not an instruction to hide what already happened.
from routes.council_routes import setup_council_routes
app.include_router(setup_council_routes())

# State Mirror: the read model of what is true right now, when we last looked
# and how we know it (src/state_mirror/). Admin, like Council, and owner-scoped
# inside that: another owner's entity answers 404, never 403. The
# `agent_state_mirror` flag gates only the two endpoints that COST the machine
# (POST /refresh and /reconcile); every read keeps answering, because turning
# the mirror off is a decision about what may probe this box, not an
# instruction to hide what was already observed.
from routes.state_mirror_routes import setup_state_mirror_routes
app.include_router(setup_state_mirror_routes())

# Universal Delta Engine: what changed between two immutable revisions, which
# of it was asked for, which of it was collateral, and what could not be
# compared at all (src/delta_engine/). Admin, and owner-scoped inside that:
# another owner's delta answers 404, never 403. The `agent_delta_engine` flag
# gates only the three endpoints that COST this machine a re-read and a
# re-parse of both sides (POST /, /{id}/run, /intent/compile); every read keeps
# answering, because a delta already stored was a conclusion recorded honestly.
# Reclassifying is additionally require_human: it is how a regression becomes a
# required change, and a model that could call it could reinterpret its way out
# of every finding against it.
from routes.delta_engine_routes import setup_delta_engine_routes
app.include_router(setup_delta_engine_routes())

# Greedy Completion Engine: what a turn considered doing beyond the literal
# ask, what it funded, what it refused, and whether it stopped because the work
# was done or because it ran out (src/completion_engine/). Admin, and
# owner-scoped inside that: another owner's decision answers 404, never 403.
#
# There is deliberately NO endpoint that runs the engine. It decides inside a
# turn, at the moment the model stops calling tools, with that turn's ledger,
# proof and budget behind it; a POST /run would be a second door to the same
# answer with none of those behind it, and what came out would be
# indistinguishable from the real thing. So every route here is a read of a
# decision already taken, plus the two switches -- which is why the
# `agent_completion_engine` flag gates nothing at this layer: it decides
# whether the loop consults the engine at all, not whether we may say what it
# concluded last time. Rejecting an improvement is the single write and is
# require_human: §12 gives a person the right to say no to an extra, and a
# model able to reject its own improvements could quietly erase the record of
# having been asked to make them.
from routes.completion_engine_routes import setup_completion_engine_routes
app.include_router(setup_completion_engine_routes())

# Modo Enséñame turns semantic tool observations into a procedure that must be
# simulated, proven and explicitly approved before installation.
from routes.teach_mode_routes import setup_teach_mode_routes
app.include_router(setup_teach_mode_routes())

# Immune System owns operational health, incident dedupe, quarantine and the
# evidence-gated repair/canary/promotion lifecycle.
from routes.immune_system_routes import setup_immune_system_routes
app.include_router(setup_immune_system_routes())

# Branching Futures compares isolated outcomes from one frozen base and writes
# a commit receipt only after real-state revalidation and explicit approval.
from routes.branching_futures_routes import setup_branching_futures_routes
app.include_router(setup_branching_futures_routes())

# Provenance graph: the 2D audit view over the memory and the workspace, built
# from declared edges only — never one a model asserted (src/provenance_graph.py).
from routes.provenance_routes import setup_provenance_routes
app.include_router(setup_provenance_routes())

# Imported history: a ChatGPT / Claude / LM Studio / Faustus export normalised
# into DATA_DIR/history.db and searched in two tiers, so an archive is
# searchable on a machine that has downloaded no model at all
# (src/history_import.py + src/two_tier_search.py). Named *_import_routes
# because routes/history_routes.py is the CHAT history's compatibility shim.
from routes.history_import_routes import setup_history_import_routes
app.include_router(setup_history_import_routes())

# Disk headroom: preallocated ballast that can be released instantly, a scored
# list of Faustus's own re-derivable artifacts, and quarantine-with-undo instead
# of deletion (src/disk_ballast.py). Ships in `observe` mode, so registering it
# measures and reports and touches nothing until the operator opts in.
from routes.storage_routes import setup_storage_routes
app.include_router(setup_storage_routes())

# Live system usage (ollama ps + nvidia-smi + RAM/CPU) for the chat usage widget.
from routes.system_usage_routes import setup_system_usage_routes
app.include_router(setup_system_usage_routes())
# Local model manager for Ollama endpoints (Settings → Local models):
# installed / loaded models, pulls, per-model load defaults, curated Discover.
from routes.local_models_routes import setup_local_models_routes
app.include_router(setup_local_models_routes())
from routes.agent_progress_routes import setup_agent_progress_routes
app.include_router(setup_agent_progress_routes())
from routes.llm_trace_routes import setup_llm_trace_routes
app.include_router(setup_llm_trace_routes())
# Read-only transcript of one delegate_agents worker (Agents panel).
from routes.subagent_transcript_routes import setup_subagent_transcript_routes
app.include_router(setup_subagent_transcript_routes())
# Per-model estimate_tokens() calibration state (admin) — src/token_calibration.py.
from routes.token_calibration_routes import setup_token_calibration_routes
app.include_router(setup_token_calibration_routes())
# Who holds which resource lease right now, and any refused/conflicting
# claims — "who edits what" for the Agents screen (PLAN-03).
from routes.agent_leases_routes import setup_agent_leases_routes
app.include_router(setup_agent_leases_routes())
# Each isolated worker's own package caches, listed and cleared (Darwin #999).
from routes.worker_caches_routes import setup_worker_caches_routes
app.include_router(setup_worker_caches_routes())
# Design canvas versions, semantic diff and decision log (Darwin #989).
from routes.design_canvas_routes import setup_design_canvas_routes
app.include_router(setup_design_canvas_routes())
# Agent & automation settings schema (Settings → Agent Tools form).
from routes.agent_settings_routes import setup_agent_settings_routes
app.include_router(setup_agent_settings_routes())
from routes.dispatch_routes import setup_dispatch_routes
app.include_router(setup_dispatch_routes())

# Hardware model fitting (cookbook "What Fits?" tab)
from routes.hwfit_routes import setup_hwfit_routes
app.include_router(setup_hwfit_routes())

# Model A/B Comparison
from routes.compare.compare_routes import setup_compare_routes
app.include_router(setup_compare_routes(session_manager))

# User Preferences
from routes.prefs_routes import setup_prefs_routes
app.include_router(setup_prefs_routes())

# Backup (export/import user data)
from routes.backup_routes import setup_backup_routes
app.include_router(setup_backup_routes(memory_manager, preset_manager, skills_manager))

from routes.font_routes import setup_font_routes
app.include_router(setup_font_routes())


# MCP (Model Context Protocol)
from src.mcp_manager import McpManager
from src.agent_tools import set_mcp_manager
from routes.mcp.mcp_routes import setup_mcp_routes

mcp_manager = McpManager()
set_mcp_manager(mcp_manager)
app.include_router(setup_mcp_routes(mcp_manager))
logger.info("MCP routes initialized")

# Connectors (Faustus connector plan, Phases C+D): catalogue, per-app health,
# and user-defined launch profiles — built on top of the McpManager/McpServer
# above, never a second aggregator (see routes/connector_routes.py docstring).
from routes.connector_routes import setup_connector_routes
app.include_router(setup_connector_routes(mcp_manager))
from routes.plugin_marketplace_routes import setup_plugin_marketplace_routes
app.include_router(setup_plugin_marketplace_routes())

# Spheres (personal / work) of the family hub, proxied for the Studio header chip.
from routes.assignments_routes import setup_assignments_routes
app.include_router(setup_assignments_routes())
from routes.procedures_routes import setup_procedures_routes
app.include_router(setup_procedures_routes())
# Tasks shown once to Baird on their way to a procedure (src/teach_mode/lessons.py).
from routes.teach_lessons_routes import setup_teach_lessons_routes
app.include_router(setup_teach_lessons_routes())
from routes.hoard_hub_routes import setup_hoard_hub_routes
app.include_router(setup_hoard_hub_routes())
# Hold and talk in Studio: the family's shared page modules and the Hub's routes they ask.
from routes.family_page_routes import setup_family_page_routes
app.include_router(setup_family_page_routes())
# The Agora as servers and channels: the hub's spaces proxied for Studio, written as the person signed in.
from routes.agora_routes import is_production_choice, setup_agora_routes
app.include_router(setup_agora_routes())
from routes.sparks_routes import setup_sparks_routes
app.include_router(setup_sparks_routes())

# Control center (17-09): what runs because of Faustus — ports, bg jobs,
# launched profiles, MCP children, watched apps — and a human-only Stop.
from routes.process_center_routes import setup_process_center_routes
app.include_router(setup_process_center_routes())
from routes.execution_routes import setup_execution_routes
app.include_router(setup_execution_routes())

# Local inference engines (llama.cpp's llama-server) managed from the UI —
# built on the launch-profile machinery above, never a second process
# manager. See routes/engine_routes.py and src/engines.py.
from routes.engine_routes import setup_engine_routes
app.include_router(setup_engine_routes())

# Home cards (17-09): automations pinned to Home with their latest result.
from routes.home_cards_routes import setup_home_cards_routes
app.include_router(setup_home_cards_routes())

# WhatsApp (17-09): personal account through the loopback bridge (bridges/whatsapp).
from routes.whatsapp_routes import setup_whatsapp_routes
app.include_router(setup_whatsapp_routes())
logger.info("Connector routes initialized")

# Mobile (lot M-A, 17-09): the native Android app's server surface —
# /api/mobile/* (bootstrap, notifications, compact sessions/messages, the
# chat_stream send shim) and its WebSocket push. See docs/api/mobile.md.
from routes.mobile_routes import setup_mobile_routes
app.include_router(setup_mobile_routes())
# Web Push (src/push.py) and the PWA files (manifest, service worker) that
# turn Studio into an installable phone app — routes/push_routes.py, routes/pwa_routes.py.
from routes.push_routes import setup_push_routes
app.include_router(setup_push_routes())
from routes.pwa_routes import setup_pwa_routes
app.include_router(setup_pwa_routes())

# AI Interaction tools (debates, pipelines, self-managing AI, UI control)
from src.ai_interaction import set_session_manager as set_ai_session_manager, set_memory_manager as set_ai_memory_manager, set_rag_manager as set_ai_rag_manager
set_ai_session_manager(session_manager)
set_ai_memory_manager(memory_manager, memory_vector)
set_ai_rag_manager(rag_manager, personal_docs_mgr)
logger.info("AI interaction tools initialized (session, memory, RAG, UI control)")

# Webhooks
from routes.webhook.webhook_routes import setup_webhook_routes
app.include_router(setup_webhook_routes(webhook_manager, auth_manager, session_manager, api_key_manager))

# API Tokens
from routes.api_token_routes import setup_api_token_routes
app.include_router(setup_api_token_routes())

logger.info("Webhook & API token routes initialized")

# Notes (Google Keep-style notes/todos)
from routes.note.note_routes import setup_note_routes
app.include_router(setup_note_routes(task_scheduler, upload_handler=upload_handler))

# Assign a todo to an agent (background run linked to the note)
from routes.todo_agent_routes import setup_todo_agent_routes
app.include_router(setup_todo_agent_routes())

# Email
from routes.email_routes import setup_email_routes
email_router = setup_email_routes()
app.include_router(email_router)

# Codex integration — HTTP surface for the Codex plugin/MCP bridge. Reuses
# api_token scopes (todos:read|write, email:read|draft|send) so external
# Codex sessions can only touch the data the user explicitly allowed. Mounted
# AFTER email so the codex_routes can borrow the email router for shared
# search/threading helpers.
from routes.codex_routes import setup_codex_routes, setup_claude_routes
app.include_router(setup_codex_routes(
    email_router=email_router,
    memory_router=memory_router,
    calendar_router=calendar_router,
    document_router=document_router,
))
app.include_router(setup_claude_routes())

from routes.vault.vault_routes import setup_vault_routes
app.include_router(setup_vault_routes())

# Contacts (CardDAV)
from routes.contacts.contacts_routes import setup_contacts_routes
from routes.code_graph_routes import setup_code_graph_routes
from routes.doc_claims_routes import setup_doc_claims_routes
from routes.doc_lint_routes import setup_doc_lint_routes
from routes.project_concepts_routes import setup_project_concepts_routes
from routes.typed_choice_routes import setup_typed_choice_routes
from routes.typed_decision_routes import setup_typed_decision_routes
from routes.agent_loop_stats_routes import setup_agent_loop_stats_routes
from routes.run_report_routes import setup_run_report_routes
from routes.agent_mailbox_routes import setup_agent_mailbox_routes
from routes.prior_art_routes import setup_prior_art_routes
from routes.blender_scene_routes import setup_blender_scene_routes
from routes.unity_routes import setup_unity_routes
from routes.godot_routes import setup_godot_routes
from routes.extraction_routes import setup_extraction_routes
from routes.visual_index_routes import setup_visual_index_routes
from routes.chat_bridge_routes import setup_chat_bridge_routes
app.include_router(setup_contacts_routes())
app.include_router(setup_code_graph_routes())
app.include_router(setup_doc_claims_routes())
app.include_router(setup_doc_lint_routes())
app.include_router(setup_project_concepts_routes())
app.include_router(setup_typed_choice_routes())
app.include_router(setup_typed_decision_routes())
app.include_router(setup_agent_loop_stats_routes())
app.include_router(setup_run_report_routes())
# Mailbox between agents: send, inbox, outbox, mark read (src/agent_mailbox.py, #235).
app.include_router(setup_agent_mailbox_routes())
app.include_router(setup_prior_art_routes())
app.include_router(setup_blender_scene_routes())
app.include_router(setup_unity_routes())
app.include_router(setup_godot_routes())
# Structured extraction into the user's JSON Schema (src/schema_extraction.py).
app.include_router(setup_extraction_routes())
app.include_router(setup_visual_index_routes())
app.include_router(setup_chat_bridge_routes())

# Autonomous engineering wave: bug hunter, CI failure analyzer, fix memory,
# handoff lanes, night shift and git history per file/symbol.
from routes.bug_hunt_routes import setup_bug_hunt_routes
from routes.ci_failures_routes import setup_ci_failures_routes
from routes.fix_memory_routes import setup_fix_memory_routes
from routes.handoff_lanes_routes import setup_handoff_lanes_routes
from routes.night_shift_routes import setup_night_shift_routes
from routes.test_users_routes import setup_test_users_routes
from routes.code_history_routes import setup_code_history_routes
app.include_router(setup_bug_hunt_routes())
app.include_router(setup_ci_failures_routes())
app.include_router(setup_fix_memory_routes())
app.include_router(setup_handoff_lanes_routes())
app.include_router(setup_night_shift_routes())
app.include_router(setup_test_users_routes())
app.include_router(setup_code_history_routes())

from companion import setup_companion_routes
app.include_router(setup_companion_routes())

# Reach (R1) — eyes-on-the-internet channels.
from routes.reach_routes import setup_reach_routes
app.include_router(setup_reach_routes())

# R3 (Reach wave): one prompt, N candidate models, each racing in its own
# isolated alternative -- see src/fanout/ and docs/spec/fanout.md.
from routes.fanout_routes import setup_fanout_routes
app.include_router(setup_fanout_routes())

# Agent personas (R4, Reach wave) -- src/personas/, routes/persona_routes.py.
from routes.persona_routes import setup_persona_routes
app.include_router(setup_persona_routes())

# Swarm map: one instruction over N items in parallel -- src/swarm/,
# routes/swarm_routes.py (runs are started by the swarm_map tool).
from routes.swarm_routes import setup_swarm_routes
app.include_router(setup_swarm_routes())

# ========= ROUTES (kept in app.py) =========

@app.get("/")
async def serve_index(request: Request):
    static_path = abs_join(BASE_DIR, "static/index.html")
    if os.path.exists(static_path):
        return serve_html_with_nonce(request, static_path)
    # No static bundle — fall back to a root-level index.html if one is shipped.
    # If neither exists, serve_html_with_nonce logs it and returns a generic 500:
    # a missing index.html is a broken deployment (server fault), not a client
    # "not found". This keeps the app-shell route consistent with the other
    # bundled-template routes instead of mislabelling the fault as a 404.
    return serve_html_with_nonce(request, abs_join(BASE_DIR, "index.html"))

@app.get("/notes")
async def serve_notes(request: Request):
    return await serve_index(request)

@app.get("/calendar")
async def serve_calendar(request: Request):
    return await serve_index(request)

# Per-tool deep-link routes — all serve the same shell; its client-side
# router reads window.location.pathname and renders the matching screen.
@app.get("/cookbook")
async def serve_cookbook(request: Request):
    return await serve_index(request)

@app.get("/email")
async def serve_email(request: Request):
    return await serve_index(request)

@app.get("/memory")
async def serve_memory(request: Request):
    return await serve_index(request)

# `/gallery` and `/tasks` are paths the interface this one replaced used to
# own. They stay served — they are in bookmarks — and the shell's router
# sends each to the screen that took the job over.
@app.get("/gallery")
async def serve_gallery(request: Request):
    return await serve_index(request)

@app.get("/tasks")
async def serve_tasks(request: Request):
    return await serve_index(request)

# `/brain` is the deep link to the Brain screen (the markdown vault, its
# entities and its graph, `src/brain/`) — a client-side route, so a reload or
# a pasted link here has to come back with the shell rather than a 404.
@app.get("/brain")
async def serve_brain(request: Request):
    return await serve_index(request)

@app.get("/library")
async def serve_library(request: Request):
    return await serve_index(request)

# ── Deep links ───────────────────────────────────────────────────────────────
# The shell is a client-side router, so a reload or a pasted link on one of its
# routes has to come back with the shell instead of a 404.
#
# These are declared ONE BY ONE on purpose. A catch-all — @app.get("/{path:path}")
# — would also swallow every unmatched /api/... request and answer it with HTML,
# turning a real 404 into a parse error at the caller and breaking the tests that
# assert JSON error bodies. The whitelist costs six lines and cannot do that.
# `/library` above is already one of the seven; `/` is the root route.
@app.get("/studio")
@app.get("/approvals")
@app.get("/dojo")
@app.get("/test-users")
async def serve_studio(request: Request):
    return await serve_index(request)

@app.get("/projects")
async def serve_projects(request: Request):
    return await serve_index(request)

@app.get("/projects/{project_id}")
async def serve_project(project_id: str, request: Request):
    # project_id is not read here: the shell resolves it client-side against
    # /api/projects/{id}, which is the endpoint that already owns permissions.
    return await serve_index(request)

@app.get("/automations")
async def serve_automations(request: Request):
    return await serve_index(request)

@app.get("/activity")
async def serve_activity(request: Request):
    return await serve_index(request)

@app.get("/settings")
async def serve_settings(request: Request):
    return await serve_index(request)

@app.get("/agents")
async def serve_agents(request: Request):
    """Workers, runners, definitions and experts."""
    return await serve_index(request)

@app.get("/skills")
async def serve_skills(request: Request):
    return await serve_index(request)


@app.get("/source-control")
async def serve_source_control(request: Request):
    """Studio Source control panel (OBJ-4)."""
    return await serve_index(request)

@app.get("/whatsapp")
async def serve_whatsapp(request: Request):
    """Studio WhatsApp screen: pairing, chats, sending (§100)."""
    return await serve_index(request)

@app.get("/processes")
async def serve_processes(request: Request):
    """Studio control center: running processes/ports with Stop (§97)."""
    return await serve_index(request)

@app.get("/connectors")
async def serve_connectors(request: Request):
    """Studio Connectors (CONTRATO_CONECTORES Lote F3): the Hoard presets
    and every other MCP server, unified over /api/connectors (Lote F1)."""
    return await serve_index(request)

@app.get("/library/edit")
async def serve_library_editor(request: Request):
    """Studio image editor (lot Z2): `?img=<id>`, `?draft=<id>` or `?new=WxH`."""
    return await serve_index(request)

@app.get("/documents/{doc_id}")
async def serve_document_editor(doc_id: str, request: Request):
    """Studio document editor (lot AA)."""
    return await serve_index(request)

@app.get("/research")
async def serve_research(request: Request):
    """Studio Deep Research (lot AC)."""
    return await serve_index(request)

@app.get("/extraction")
async def serve_extraction(request: Request):
    """Studio Extraction: fill a user JSON Schema from a document (OBJ-24)."""
    return await serve_index(request)

@app.get("/visual-index")
async def serve_visual_index(request: Request):
    """Studio Visual index: search PDFs, pictures and pages by what they look like."""
    return await serve_index(request)

@app.get("/compare")
async def serve_compare(request: Request):
    """Studio Compare (lot AD)."""
    return await serve_index(request)

@app.get("/group")
async def serve_group(request: Request):
    """Studio group chat (lot AE)."""
    return await serve_index(request)

@app.get("/council")
async def serve_council(request: Request):
    """Studio Council: several models think about one matter, and exactly one
    of them may act on each resource. The room, its ledger and its close."""
    return await serve_index(request)

@app.get('/agora')
async def serve_agora(request: Request):
    """The common coordination spaces and native room modes."""
    return await serve_index(request)

@app.get("/state")
async def serve_state_mirror(request: Request):
    """Studio State Mirror: what is true right now, when we last looked and how
    we know. Every value on it carries its age, and a stale one is never drawn
    as the current state."""
    return await serve_index(request)

@app.get("/deltas")
async def serve_deltas(request: Request):
    """Studio Deltas: what changed between two revisions, whether it is what
    was asked for, and how well we know. What nobody checked is never drawn as
    what held, and coverage and confidence stay two separate columns."""
    return await serve_index(request)

@app.get("/completion")
async def serve_completion(request: Request):
    """Studio Completion: what a turn did beyond the literal ask, what it
    refused and why, and how it ended. Converged, out of budget and left
    unfinished are three different endings and are never drawn alike, and a
    shadow decision is never mixed in with what actually ran."""
    return await serve_index(request)

@app.get("/context")
async def serve_context(request: Request):
    """Studio Context Engine panel: the ledger, its manifests, blocks,
    experiences, the blackboard and the code index."""
    return await serve_index(request)

@app.get("/workflows")
async def serve_workflows(request: Request):
    """Studio Workflows (W2-E / CMP-07): design a plan, walk it structurally
    with `POST /api/workflows/simulate` (nothing executed), then authorize a
    real run over the same definition."""
    return await serve_index(request)

@app.get("/procedures")
async def serve_procedures(request: Request):
    """Studio Procedures: what was solved three times the same way and now runs without a model."""
    return await serve_index(request)

@app.get("/setup")
async def serve_setup(request: Request):
    """Studio Setup: the first steps, reachable again from its own address."""
    return await serve_index(request)

@app.get("/teach")
async def serve_teach(request: Request):
    """Studio Teach: a task shown once to Baird, what the person did beside what the procedure would do."""
    return await serve_index(request)

@app.get("/recipes")
async def serve_recipes(request: Request):
    """Studio Recipes: learned procedures, a structural dry run (never a
    verification) and the real execution with its per-step and criteria results."""
    return await serve_index(request)

@app.get("/panels")
@app.get("/panels/{panel_id}")
async def serve_panels(request: Request, panel_id: str = ""):
    """Studio Panels: the user's own pages in the sidebar, and their management screen."""
    return await serve_index(request)

@app.get("/loops")
async def serve_loops(request: Request):
    """Studio Loop Cards: metric, noise and improvement threshold per goal."""
    return await serve_index(request)

@app.get("/goldfish")
async def serve_goldfish(request: Request):
    """Studio goldfish reviews: staged review, loop, draft, brainstorm, panel and drift runs."""
    return await serve_index(request)

@app.get("/delivery")
async def serve_delivery(request: Request):
    """Studio Delivery (Hangar E33): packages whose editables and exports were
    reopened from the sources and again from the finished zip."""
    return await serve_index(request)

@app.get("/alternatives")
async def serve_alternatives(request: Request):
    """Studio Alternatives (W2-G / CMP-13): isolated experiments comparing
    several approaches to the same task before one is applied."""
    return await serve_index(request)

@app.get("/creator")
async def serve_creator(request: Request):
    """Studio Creator shell (WP05): the deep-link SPA entry for
    `studio/src/screens/creator/CreatorScreen.tsx`, over the Creator API
    that already exists (`routes/creator_*.py`, WP02/03/07/09/30). This
    route only serves the SPA shell -- whether the screen itself shows the
    workspace or "Creator is disabled" is decided client-side from
    `GET /api/creator/capabilities` (`creator_enabled` setting)."""
    return await serve_index(request)

@app.get("/login")
async def serve_login(request: Request):
    if not AUTH_ENABLED:
        return RedirectResponse(url="/", status_code=302)
    return serve_html_with_nonce(request, abs_join(BASE_DIR, "static/login.html"))

def _git_dirs(repo_root: str) -> "tuple[str, str]":
    """``(git_dir, common_dir)`` of a checkout. In a linked worktree ``.git`` is
    a file (``gitdir: <path>``): HEAD and its reflog live in that per-worktree
    directory, while branch refs and ``packed-refs`` live in the main
    repository's directory, named by its ``commondir`` file."""
    git_dir = os.path.join(repo_root, ".git")
    if os.path.isfile(git_dir):
        try:
            with open(git_dir, "r", encoding="utf-8", errors="replace") as fh:
                first = fh.readline().strip()
        except OSError:
            return git_dir, git_dir
        if first.startswith("gitdir:"):
            target = first.split(":", 1)[1].strip()
            git_dir = os.path.normpath(target if os.path.isabs(target) else os.path.join(repo_root, target))
    common_dir = git_dir
    common_file = os.path.join(git_dir, "commondir")
    if os.path.isfile(common_file):
        try:
            with open(common_file, "r", encoding="utf-8", errors="replace") as fh:
                target = fh.read().strip()
            if target:
                common_dir = os.path.normpath(target if os.path.isabs(target) else os.path.join(git_dir, target))
        except OSError:
            pass
    return git_dir, common_dir


def _git_build_info(repo_root: str) -> Dict[str, Optional[str]]:
    """Short commit sha + its date for the running checkout (BASE-01),
    read straight out of `.git` — no `git` subprocess (COMUN.md's hard rule
    against calling git applies to us just as much as to a lote script, and
    a version endpoint has no real need for one anyway).

    `.git/logs/HEAD`'s last line is whatever most recently moved HEAD
    (commit, checkout, pull, reset) and already carries a real unix
    timestamp trailer, so reading it avoids decompressing a loose git
    object or parsing a packfile for the common case. Falls back to
    resolving `.git/HEAD` -> the ref file (loose, or `packed-refs`) for the
    sha alone when there is no reflog (`core.logAllRefUpdates=false`, or a
    fresh clone) — best-effort throughout: a checkout with no `.git` at all
    (a zipped release, a container without history) answers
    {"sha": None, "date": None} rather than raising, since /api/version
    must answer regardless of how this copy of the app got here.
    """
    import re
    info: Dict[str, Optional[str]] = {"sha": None, "date": None}
    git_dir, common_dir = _git_dirs(repo_root)
    try:
        log_path = os.path.join(git_dir, "logs", "HEAD")
        if os.path.isfile(log_path):
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                lines = [ln for ln in fh.read().splitlines() if ln.strip()]
            if lines:
                fields = lines[-1].split("\t", 1)[0].split(" ")
                # <old-sha> <new-sha> <name...> <email> <unix-ts> <tz>
                if len(fields) >= 5:
                    new_sha = fields[1]
                    if len(new_sha) >= 7 and re.fullmatch(r"[0-9a-f]{7,40}", new_sha):
                        info["sha"] = new_sha[:7]
                    try:
                        stamp = datetime.fromtimestamp(int(fields[-2]), tz=timezone.utc)
                        info["date"] = stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    except (ValueError, OverflowError, OSError):
                        pass
        if not info["sha"]:
            head_path = os.path.join(git_dir, "HEAD")
            if os.path.isfile(head_path):
                with open(head_path, "r", encoding="utf-8", errors="replace") as fh:
                    head = fh.read().strip()
                sha = None
                if head.startswith("ref:"):
                    ref = head.split(":", 1)[1].strip()
                    ref_path = os.path.join(git_dir, *ref.split("/"))
                    if not os.path.isfile(ref_path):
                        ref_path = os.path.join(common_dir, *ref.split("/"))
                    if os.path.isfile(ref_path):
                        with open(ref_path, "r", encoding="utf-8", errors="replace") as fh:
                            sha = fh.read().strip()
                    else:
                        packed_path = os.path.join(common_dir, "packed-refs")
                        if os.path.isfile(packed_path):
                            with open(packed_path, "r", encoding="utf-8", errors="replace") as fh:
                                for line in fh:
                                    if line.strip().endswith(" " + ref):
                                        sha = line.split()[0]
                                        break
                elif re.fullmatch(r"[0-9a-f]{7,40}", head):
                    sha = head
                if sha and re.fullmatch(r"[0-9a-f]{7,40}", sha):
                    info["sha"] = sha[:7]
    except OSError:
        pass
    return info


def _served_studio_info() -> Dict[str, Optional[str]]:
    """mtime + content hash of the HTML actually sent for `/studio` (BASE-01).

    Deliberately NOT static/studio/index.html — vite writes that file next
    to the bundle, but nothing serves it: `/studio`, like every shell route,
    answers through `serve_index()`, which reads static/index.html and
    templates `{{ASSET_V:...}}` into it (src/app_helpers.py). Diagnostics
    needs to say what a browser actually gets for that route, not what the
    build tool happened to emit next to studio.js — reuses
    `asset_version()` (the same content-hash cache the template
    substitution itself uses) rather than hashing the file a second way.
    """
    from src.app_helpers import asset_version

    def _stamp(rel: str) -> Dict[str, Optional[str]]:
        path = abs_join(BASE_DIR, rel)
        info: Dict[str, Optional[str]] = {"path": rel, "mtime": None, "sha": None}
        try:
            stat = os.stat(path)
            stamp = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            info["mtime"] = stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            info["sha"] = asset_version(path)
        except OSError:
            pass
        return info

    info = _stamp("static/index.html")
    # The shell is stable across builds; what changes when Studio is rebuilt
    # is the bundle the shell loads, `/static/studio/studio.js?v=<sha>`, and
    # that `v=` is exactly asset_version() of this file. Seen live on the
    # 7001 (10-09-2026): the shell said 05-09 after a fresh build, the
    # bundle said the build. So the bundle is the line that answers "which
    # Studio am I actually running".
    info["bundle"] = _stamp("static/studio/studio.js")  # type: ignore[assignment]
    return info


@app.get("/api/version")
async def get_version(request: Request, response: Response):
    from core.constants import APP_VERSION
    from src import api_version
    # ARCH-01: stamp the negotiated wire version here too, not just on the
    # chat SSE responses — a client can probe this cheap, non-streaming
    # endpoint to learn what the server speaks before ever opening a stream.
    # Additive header only; the JSON body is unchanged for old clients.
    # (core/middleware.py's SecurityHeadersMiddleware now stamps this same
    # header on every /api/* response too; setting it again here is
    # idempotent and keeps this route correct standalone, e.g. in a test
    # that calls it directly without the middleware stack.)
    response.headers[api_version.API_VERSION_HEADER] = api_version.API_VERSION
    # OPS-06: a client that identifies itself (X-Faustus-Client-Version) as
    # supported but older than the server's current API_VERSION gets a soft,
    # actionable notice here — "adaptación, no un fallo ambiguo" — instead of
    # silence until some later request breaks on a shape it doesn't expect.
    # None for a client with no declared version, on the current version, or
    # already below the floor (that case gets 426, not a notice pretending
    # it will just work).
    notice = api_version.client_adaptation_notice(
        request.headers.get(api_version.CLIENT_VERSION_HEADER)
    )
    return {
        "version": APP_VERSION,
        "build": _git_build_info(BASE_DIR),
        "served_studio": _served_studio_info(),
        "client_adaptation_notice": notice,
    }

@app.get("/api/health")
async def health_check() -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "status": "healthy",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service": "faustus",
    }
    # Which instance answered (src/model_lease.py): several instances can
    # share one PC and one local model server, so a caller on any port can
    # tell them apart and ask this one what it holds.
    try:
        from src import model_lease
        rec = model_lease.self_record()
        payload["instance_id"] = rec.get("instance_id")
        payload["port"] = rec.get("port")
        payload["leases"] = bool(rec)
    except Exception:  # noqa: BLE001
        payload["leases"] = False
    return payload

@app.post("/api/client-perf")
async def client_perf(request: Request):
    """Low-volume frontend timing reports for stalls that happen before SSE logs."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        kind = str(data.get("type") or "client").replace("\n", " ")[:80]
        total_ms = float(data.get("total_ms") or 0)
        stages = data.get("stages") if isinstance(data.get("stages"), list) else []
        stage_txt = " ".join(
            f"{str(s.get('name') or '')[:40]}={float(s.get('delta_ms') or 0):.0f}ms"
            for s in stages[:20]
            if isinstance(s, dict)
        )
        extra = str(data.get("extra") or "").replace("\n", " ")[:200]
        logging.getLogger("app.client_perf").warning(
            "client_perf type=%s total=%.0fms %s%s",
            kind,
            total_ms,
            stage_txt,
            f" extra={extra}" if extra else "",
        )
    except Exception:
        logging.getLogger("app.client_perf").debug("client_perf log failed", exc_info=True)
    return {"ok": True}

@app.get("/api/ready")
async def readiness_check() -> JSONResponse:
    """Readiness / integrity self-check — DB, data dir, local-first storage.

    Unlike /api/health (liveness), this returns 503 unless every critical
    subsystem is whole, so an orchestrator can gate traffic on real readiness.
    """
    from src.readiness import check_readiness
    result = check_readiness()
    return JSONResponse(status_code=200 if result.get("ready") else 503, content=result)

@app.get("/api/runtime")
async def runtime_info() -> Dict[str, object]:
    in_docker = os.path.exists("/.dockerenv")
    if not in_docker:
        try:
            with open("/proc/1/cgroup", "r", encoding="utf-8", errors="ignore") as fh:
                cg = fh.read()
            in_docker = any(marker in cg for marker in ("docker", "containerd", "kubepods"))
        except Exception:
            in_docker = False
    ollama_url = (
        os.getenv("OLLAMA_BASE_URL")
        or os.getenv("OLLAMA_URL")
        or ("http://host.docker.internal:11434/v1" if in_docker else "http://127.0.0.1:11434/v1")
    )
    return {
        "in_docker": in_docker,
        "ollama_base_url": ollama_url,
    }

# ========= LIFECYCLE =========

@asynccontextmanager
async def _lifespan(app):
    """Modern lifespan context manager replacing deprecated @app.on_event."""
    # ── STARTUP ──
    from src.shared_coordination import configure as _configure_coordination
    await asyncio.to_thread(_configure_coordination, group_coordinator)
    await _startup_event()
    await group_coordinator.recover()
    from src.dojo import runner as dojo_runner, store as dojo_store
    await asyncio.to_thread(dojo_store.reconcile)
    yield
    await dojo_runner.shutdown()
    # ── SHUTDOWN ──
    await group_coordinator.shutdown()
    await _shutdown_event()

app.router.lifespan_context = _lifespan


async def _startup_event():
    global upload_cleanup_task
    logger.info("Application starting up...")
    if "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            # Published history that sessions fetched and nobody removed, once it
            # has not been used for a day (src/origin_session.py).
            from src import origin_session as _origin_session
            _stale = _origin_session.forget_stale()
            if _stale:
                logger.info("Removed %d unused store(s) of fetched published history", _stale)
        except Exception:  # noqa: BLE001 - never blocks a start
            logger.debug("Published history cleanup skipped at start-up", exc_info=True)
    # A death with no trace (killed from outside, native crash) is reported
    # on the next start, and native faults leave their stacks in crash.log.
    if "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            from core import run_marker as _run_marker
            _crash_log = _run_marker.enable_fault_log(os.path.join(DATA_DIR, "logs"))
            _marker = os.path.join(DATA_DIR, "logs", "running.json")
            _prev = _run_marker.previous_run_report(_marker)
            if _prev:
                logger.warning(f"[lifecycle] {_prev}")
            _run_marker.mark_running(_marker)
            logger.info(f"[lifecycle] pid {os.getpid()}; native fault log: {_crash_log}")
            _run_marker.watch_slow_startup(90.0)
        except Exception as e:  # noqa: BLE001 - diagnostics never block startup
            logger.debug(f"run marker skipped: {e}")
        # A blocked event loop (tens of seconds in long turns) leaves the stack of the blocking call in
        # data/logs/loop_stalls.jsonl and in GET /api/diag/loop.
        try:
            from src import loop_watchdog as _loop_watchdog
            _loop_watchdog.install(DATA_DIR)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"loop watchdog skipped: {e}")
        try:
            from src import httpx_ssl_cache as _httpx_ssl_cache
            _httpx_ssl_cache.install()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"httpx TLS context cache skipped: {e}")
        # The scan of the machine's processes behind the desktop-tool check is slow on Windows; do the first
        # one now, in a thread, instead of inside the first turn's tool list.
        try:
            from src import host_tools as _host_tools
            _host_tools.warm_app_probe()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"host tools warm-up skipped: {e}")
    # OPS-05: mark this boot attempt before anything risky below runs. Most
    # real launch paths (Docker, the Windows/macOS scripts, `uvicorn app:app`
    # directly) invoke this lifespan without going through launcher.py's own
    # mark_boot_started/mark_boot_completed pair around the module import —
    # so for them this is the ONLY boot-failure signal that ever gets
    # recorded. `mark_boot_completed()` runs at the very end of this
    # function; a crash anywhere between here and there leaves the boot
    # "in progress", and two such unfinished boots in a row put the next
    # launch into safe mode on its own (src/safe_mode.py). Best-effort: a
    # settings-write hiccup here must never block starting the app itself.
    try:
        from src import safe_mode
        safe_mode.mark_boot_started()
    except Exception as e:
        logger.debug(f"safe_mode boot marker skipped: {e}")
    # uvicorn installs its handlers after this module is imported, so the
    # redaction has to be re-applied to reach `uvicorn.access` and friends.
    install_secret_redaction()
    if "pytest" not in sys.modules:
        from core import background_logging
        background_logging.install()
    # SEC-1: files written before this release still carry the umask/inherited
    # ACL they were created with. Fix the permissions, not the contents.
    from src.secret_files import harden_secret_files
    harden_secret_files()
    # Pending approval cards survive a restart inside their TTL (a restart
    # used to turn every paused turn's card into a 409). Not under pytest:
    # tests share one process-wide store and the real data dir.
    if "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            from src.settings import get_setting as _gs
            if _gs("tool_approvals_survive_restart", True):
                from src.constants import DATA_DIR as _data_dir
                from src.tool_approvals import tool_approval_store as _approvals
                _approvals.enable_persistence(os.path.join(_data_dir, "tool_approvals_pending.json"))
        except Exception as e:  # noqa: BLE001 - never block startup on this
            logger.warning(f"approval persistence not enabled: {e}")
    webhook_manager.set_loop(asyncio.get_running_loop())
    # Re-open the gate a previous shutdown closed: the manager is a module-level
    # singleton, so without this a second lifespan would drop every webhook.
    webhook_manager.start()
    # Wipe any leftover incognito sessions from previous process — they're
    # ephemeral by design and must not survive a restart.
    try:
        from core.database import SessionLocal as _SL, Session as _DbSess, ChatMessage as _DbMsg
        _db = _SL()
        try:
            _ghosts = _db.query(_DbSess).filter(_DbSess.name.in_(("Nobody", "Incognito"))).all()
            for _g in _ghosts:
                _db.query(_DbMsg).filter(_DbMsg.session_id == _g.id).delete()
                _db.delete(_g)
            if _ghosts:
                _db.commit()
                logger.info(f"Purged {len(_ghosts)} leftover incognito session(s)")
        finally:
            _db.close()
    except Exception as e:
        logger.debug(f"Incognito purge skipped: {e}")
    # Detached agent runs the previous process took down with it: keep what
    # they produced as a marked partial message and flag them in the sidebar
    # (src/agent_runs.py). Also prunes old replay logs.
    try:
        from src import agent_runs as _agent_runs
        _interrupted = await asyncio.to_thread(_agent_runs.recover_interrupted_runs, session_manager)
        if _interrupted:
            logger.warning("Recovered %d interrupted agent run(s) from the previous process", len(_interrupted))
    except Exception as e:
        logger.warning(f"Interrupted-run recovery skipped: {e}")
    # What the previous process left open in the effect outbox, the execution
    # ledger and the steering journal is closed explicitly, never guessed:
    # an effect that was dispatching is outcome_unknown, a run that was running
    # is interrupted, a steering message that was never read is dropped with a
    # reason (its text is carried into the next turn).
    try:
        from src import effect_outbox as _eo, exec_ledger as _xl, steering_journal as _sj
        _r_eo = await asyncio.to_thread(_eo.recover_orphans)
        _r_xl = await asyncio.to_thread(_xl.recover_after_restart)
        _r_sj = await asyncio.to_thread(_sj.recover_after_restart)
        logger.info("Restart recovery: effects=%s ledger_runs=%d steering_dropped=%d",
                    _r_eo if not isinstance(_r_eo, dict) else {k: len(v) if hasattr(v, "__len__") else v for k, v in _r_eo.items()},
                    len(_r_xl.get("runs", [])), len(_r_sj.get("dropped", [])))
    except Exception as e:
        logger.warning(f"Effect/ledger/steering recovery skipped: {e}")
    # A recording that was live when the process stopped cannot still be
    # recording after boot.  Recover it eagerly (when the feature is enabled),
    # rather than waiting for the first Teach API call to make persisted state
    # truthful.  The service scan is idempotent and never resumes actions.
    try:
        from src.settings import get_setting as _feature_setting
        if _feature_setting("agent_teach_mode", False):
            from src.teach_mode.service import service as _teach_service
            await asyncio.to_thread(_teach_service)
    except Exception as e:
        logger.warning(f"Teach recording recovery skipped: {e}")
    # A power cut, not a restart: records that all stopped being written at the
    # same instant around the last boot (src/crash_recovery.py). It marks those
    # dispatched jobs `interrupted` with the reason and leaves a resume PLAN —
    # it never resumes anything, and without a boot time it does nothing. Off
    # the critical path in a thread, and never a reason for startup to fail.
    # First, the dispatched jobs whose external agents outlived the restart
    # (OBJ-53, #232): re-attached and followed, so the scan below does not
    # write off work that is still running.
    try:
        from src import dispatch as _dispatch_adopt
        _adopted = _dispatch_adopt.adopt_live_jobs()
        if _adopted:
            logger.info("Dispatch: adopted %d job(s) whose external agents are still running", len(_adopted))
    except Exception as e:
        logger.warning(f"Dispatch adoption skipped: {e}")
    # 10-10-2026: the scan was awaited here, and on a slow disk it held the
    # whole startup past the launcher's timeout (the faulthandler dump showed
    # boot_scan reading run logs at 90 s), so the server was killed before it
    # ever answered. It reports and marks; nothing below depends on it.
    async def _crash_scan_in_background() -> None:
        try:
            from src import crash_recovery as _crash_recovery
            _crash = await asyncio.to_thread(_crash_recovery.boot_scan)
            app.state.crash_recovery = _crash
            if _crash.get("plan"):
                logger.warning("Crash recovery: %s", _crash.get("reason"))
        except Exception as e:
            logger.warning(f"Crash-recovery scan skipped: {e}")

    app.state.crash_recovery_task = asyncio.create_task(_crash_scan_in_background())
    # INF-04 T12: a benchmark run still `running`/`preparing`/`evaluating`/
    # `waiting_resources` on disk can only mean the previous process died
    # mid-run -- its cases execute inside this process, so there is no
    # detached job to reconcile against (unlike agent_runs/media_runs above).
    # Unconditionally moved to `interrupted`; never resumed automatically.
    try:
        from src.bench import runner as _bench_runner
        _bench_reconciled = await asyncio.to_thread(_bench_runner.reconcile_on_start)
        if _bench_reconciled.get("interrupted"):
            logger.warning(
                "Marked %d benchmark run(s) interrupted from the previous process",
                len(_bench_reconciled["interrupted"]),
            )
    except Exception as e:
        logger.warning(f"Benchmark run reconciliation skipped: {e}")
    # INF-05 A3b: a launch receipt for a locally-tracked process (tmux/
    # detached, `TMUX_LOG_DIR/<sid>.pid`) whose pid did not survive the
    # restart is marked `stale` here, once, at boot — never resumed, never
    # a reason to touch the process. Mirrors the benchmark-run reconciler
    # immediately above it.
    try:
        from src import launch_receipts as _launch_receipts
        _receipts_reconciled = await asyncio.to_thread(_launch_receipts.reconcile_on_start)
        if _receipts_reconciled.get("error"):
            logger.warning("Launch receipt reconciliation skipped: %s", _receipts_reconciled["error"])
    except Exception as e:
        logger.warning(f"Launch receipt reconciliation skipped: {e}")
    # INF-05 B1/T12: reservations are in-memory only — a restart already
    # loses them, so this is bookkeeping/logging, not recovery: it says so,
    # and nothing here re-reserves anything. The real budget is re-read
    # fresh from nvidia-smi on the next `assess()`/`admit_bytes()` call —
    # any process that survived the restart already shows up there as
    # `used`, so no ghost capacity is handed out either way.
    try:
        from src import vram_admission as _vram_admission
        _vram_reconciled = await asyncio.to_thread(_vram_admission.reconcile_on_start)
        if _vram_reconciled.get("cleared"):
            logger.info("VRAM admission: cleared %d in-memory reservation(s) from the previous process",
                       _vram_reconciled["cleared"])
    except Exception as e:
        logger.warning(f"VRAM admission reconciliation skipped: {e}")
    # Every long-lived task started below belongs to the supervisor: it holds
    # the strong reference asyncio does not (a create_task'd loop can otherwise
    # be collected mid-flight) AND it is what shutdown consults to cancel them.
    # start() re-opens it, because a second lifespan in this process (tests,
    # `uvicorn --reload`) inherits the closed supervisor the last one left.
    _supervisor = background_supervisor.start()
    if upload_cleanup_func:
        upload_cleanup_task = _supervisor.spawn(upload_cleanup_func(), name="upload-cleanup")
    # Always-on monitor that auto-continues the agent when a background bash
    # job (#!bg) finishes — re-invokes the turn with the job output.
    try:
        from src.bg_monitor import start_bg_monitor
        _supervisor.adopt(start_bg_monitor(), name="bg-monitor")
    except Exception as _e:
        logger.warning("Failed to start background-job monitor: %s", _e)
    # Verified snapshots of data/ on a schedule (FAUSTUS). The machine that
    # never gets backed up is always the one with everything on it.
    try:
        from src.backup_service import run_auto_backups
        _supervisor.spawn(run_auto_backups(), name="auto-backups")
    except Exception as _e:
        logger.warning("Failed to start automatic backups: %s", _e)
    # Workspace checkpoints are shadow git repos under data/checkpoints; without a
    # retention pass they only ever grow (src/workspace_checkpoints.py prune()).
    if "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            from src.workspace_checkpoints import run_retention_loop
            _supervisor.spawn(run_retention_loop(), name="checkpoint-retention")
        except Exception as _e:
            logger.warning("Failed to start checkpoint retention: %s", _e)
    # What waits for the person in the Agora (a mention, a question), told to
    # the devices that asked for notifications (src/agora_watch.py).
    if "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            from src.agora_watch import run_watch as _run_agora_watch
            _supervisor.spawn(_run_agora_watch(), name="agora-watch")
        except Exception as _e:
            logger.warning("Failed to start the Agora watch: %s", _e)
    # Studio image jobs the previous process submitted and never collected:
    # poll each owned receipt once more and publish what finished. Nothing is
    # resubmitted (src/prospero_images.py).
    if "PYTEST_CURRENT_TEST" not in os.environ:
        async def _reconcile_studio_images():
            try:
                from src.prospero_images import reconcile_pending_images
                _summary = await reconcile_pending_images()
                if _summary.get("checked"):
                    logger.info("[image] reconciled studio image receipts: %s", _summary)
            except Exception as e:  # noqa: BLE001 - never a startup failure
                logger.warning(f"Studio image reconciliation skipped: {e}")
        _supervisor.spawn(_reconcile_studio_images(), name="image-reconcile")
    # MCP servers can be slow or blocked by local tooling. Connect them after
    # the web server is accepting traffic instead of delaying the whole UI.
    async def _startup_mcp_connections():
        try:
            from src.builtin_mcp import register_builtin_servers
            await register_builtin_servers(mcp_manager)
        except BaseException as e:
            logger.warning(f"Built-in MCP registration failed (non-critical): {type(e).__name__}: {e}")
        try:
            # Connectors made from a preset follow it before they connect: a
            # manifest that changed since they were created must not leave the
            # old bridge starting (src/connector_migration.py).
            from src import connector_migration
            # Quick pass first (no search of the machine): a row on an older
            # bridge is fixed before it connects. The pass that has to look
            # for apps runs after the servers are connecting.
            _moved = await asyncio.wait_for(
                connector_migration.migrate_connectors(mcp_manager, quick=True), timeout=25)
            if _moved:
                logger.info("[connectors] startup migration: %s",
                            ", ".join(f"{m['preset_id']}:{m['status']}" for m in _moved))
        except Exception as e:  # noqa: BLE001 - a failed migration never blocks the connections
            logger.warning(f"Connector migration skipped: {type(e).__name__}: {e}")
        try:
            await mcp_manager.connect_all_enabled()
        except asyncio.TimeoutError:
            logger.warning("User MCP startup timed out (non-critical)")
        except BaseException as e:
            logger.warning(f"MCP startup failed (non-critical): {type(e).__name__}: {e}")
        try:
            # An installed family app without a connector gets one from its own
            # manifest; a connector whose tools another app offers gives its
            # bridge back (src/family_connectors.py, src/mcp_family.py).
            from src import family_connectors
            await asyncio.wait_for(family_connectors.adopt(mcp_manager), timeout=180)
            await mcp_manager.settle_folded_connectors()
        except Exception as e:  # noqa: BLE001 - the catalogue works without them
            logger.warning(f"Family connectors not completed: {type(e).__name__}: {e}")
        try:
            # Connectors that need their app found on the machine (the slow
            # part) are migrated now, in the background, and reconnected.
            from src import connector_migration
            connector_migration.schedule_migration(mcp_manager, retry_blocked=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Connector migration not scheduled: {type(e).__name__}: {e}")

    _supervisor.spawn(_startup_mcp_connections(), name="mcp-connect")

    # Load the default chat model into Ollama now and keep it there
    # (src/model_warmup.py, setting `warm_default_model`): the first answer
    # must not wait a minute for the weights.
    try:
        from src import model_warmup
        model_warmup.start()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Model warmup not started (non-critical): {e}")

    # Telegram chat bridge (src/chat_bridges/): opt-in, only started when
    # `telegram_bridge_enabled` is on and a bot token is saved. It polls the
    # bot API outwards, so no public address is needed.
    try:
        from src.chat_bridges import start_telegram_bridge
        start_telegram_bridge(_supervisor)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Telegram bridge not started (non-critical): {e}")
    # X self-chat bridge (src/chat_bridges/xchat_bridge.py): only when enabled,
    # configured and the Chat XDK is installed.
    try:
        from src.chat_bridges.xchat_bridge import start_xchat_bridge
        start_xchat_bridge(_supervisor)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"X chat bridge not started (non-critical): {e}")

    # Shared model lease (src/model_lease.py): register this instance so
    # sibling instances sharing the same local model server can see it
    # (residency leadership, VRAM reservation visibility, adoption).
    try:
        from src import model_lease
        model_lease.start()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Model lease not started (non-critical): {e}")

    # Engine swap (src/engine_swap.py): idle reaper for managed llama.cpp
    # engines — unloads them once idle past `engine_idle_ttl_minutes`
    # (default 0 = disabled) so the GPU is not held by an idle llama-server.
    try:
        from src import engine_swap
        engine_swap.start()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Engine swap reaper not started (non-critical): {e}")

    try:
        from src import model_server_heal
        model_server_heal.start()
    except Exception as e:
        logger.warning(f"Model generation monitor not started (non-critical): {e}")

    # Tool index warmup is ON by default: without it the first agent turn pays
    # the index build (and, with the per-request selection timeout, usually
    # lands on keyword-only tool selection). The build runs in a worker thread
    # and, with the on-disk embedding cache, costs one fastembed model load.
    # ODYSSEUS_TOOL_INDEX_WARMUP=0 (or the all-warmups opt-out
    # ODYSSEUS_STARTUP_WARMUPS=0) turns it off.
    async def _warmup_tool_index():
        try:
            from src.tool_index import get_tool_index
            idx = await asyncio.to_thread(get_tool_index)
            if idx:
                await asyncio.to_thread(idx.get_tools_for_query, "warmup", 8)
                logger.info("[startup] Tool index pre-warmed (backend=%s)", getattr(idx, "backend", "?"))
                # MCP tools too, once the servers have connected, so the first
                # agent turn does not pay for indexing them.
                from src.tool_utils import get_mcp_manager
                from src.agent_loop import _load_mcp_disabled_map
                mgr = get_mcp_manager()
                if mgr is not None:
                    last, stable = -1, 0
                    for _ in range(60):
                        await asyncio.sleep(2)
                        try:
                            count = len(mgr.get_all_tools({}))
                        except Exception:  # noqa: BLE001
                            count = -1
                        stable = stable + 1 if count == last and count > 0 else 0
                        last = count
                        if stable >= 3:
                            break
                    await asyncio.to_thread(idx.index_mcp_tools, mgr, _load_mcp_disabled_map())
                    logger.info("[startup] MCP tools indexed (%d tools)", max(last, 0))
        except Exception as e:
            logger.warning(f"Tool index warmup failed (non-critical): {type(e).__name__}: {e}")

    from src.tool_index import tool_index_warmup_enabled as _tool_index_warmup_enabled
    if _tool_index_warmup_enabled():
        _supervisor.spawn(_warmup_tool_index(), name="tool-index-warmup")
    else:
        logger.info("Tool index warmup disabled (ODYSSEUS_TOOL_INDEX_WARMUP=0)")

    # Endpoint warmups stay opt-in. They ping every discovered model endpoint,
    # which competes with the first seconds of real UI use on slow or busy
    # machines and adds LAN traffic when stale endpoints are configured.
    async def _warmup_endpoints():
        try:
            import httpx
            urls = (
                await asyncio.to_thread(model_discovery.warmup_ping_urls)
                if model_discovery else []
            )
            for url in urls:
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.get(url)
                    logger.info(f"Warmup ping OK: {url}")
                except Exception as e:
                    logger.debug(f"Warmup ping failed for endpoint: {e}")
        except Exception as e:
            logger.debug(f"Warmup ping skipped: {e}")

    _startup_warmups_enabled = str(os.getenv("ODYSSEUS_STARTUP_WARMUPS", "")).lower() in {"1", "true", "yes", "on"}
    if _startup_warmups_enabled:
        _supervisor.spawn(_warmup_endpoints(), name="endpoint-warmup")
    else:
        logger.info("Endpoint warmup pings disabled (set ODYSSEUS_STARTUP_WARMUPS=1 to enable)")

    # Keep-alive is opt-in. The ping path performs model discovery, and when
    # stale LAN endpoints are configured it can add periodic backend pressure
    # that delays unrelated UI requests such as Notes/Documents.
    _keepalive_enabled = str(os.getenv("ODYSSEUS_MODEL_KEEPALIVE", "")).lower() in {"1", "true", "yes", "on"}
    if _keepalive_enabled:
        async def _keepalive_loop():
            while True:
                try:
                    await asyncio.sleep(60)
                    await _warmup_endpoints()
                except Exception as e:
                    logger.warning(f"Keepalive loop error: {e}")
                    await asyncio.sleep(300)  # Back off on error

        _supervisor.spawn(_keepalive_loop(), name="model-keepalive")

    async def _ensure_default_tasks():
        # Create/reconcile default automation tasks + personal assistant for every user.
        owners = set()
        try:
            import json as _json
            auth_path = AUTH_FILE
            with open(auth_path, encoding="utf-8") as f:
                users = _json.load(f).get("users", {})
            owners.update(users.keys())
        except Exception as e:
            logger.debug(f"Default task auth-owner scan: {e}")

        # Also reconcile owners already present in scheduled_tasks. This cleans
        # up stale/demo/deleted-user built-ins that are no longer in auth.json;
        # otherwise their old scheduled rows can keep firing forever.
        try:
            from core.database import SessionLocal, ScheduledTask
            from src.task_scheduler import HOUSEKEEPING_DEFAULTS
            builtin_names = []
            for defs in HOUSEKEEPING_DEFAULTS.values():
                builtin_names.append(defs["name"])
                builtin_names.extend(defs.get("legacy_names") or [])
            db_seed = SessionLocal()
            try:
                rows = db_seed.query(ScheduledTask.owner).filter(
                    (ScheduledTask.action.in_(list(HOUSEKEEPING_DEFAULTS.keys())))
                    | (ScheduledTask.name.in_(builtin_names))
                ).distinct().all()
                owners.update(row[0] for row in rows if row[0])
            finally:
                db_seed.close()
        except Exception as e:
            logger.debug(f"Default task existing-owner scan: {e}")

        try:
            for uname in sorted(owners):
                try:
                    await task_scheduler.ensure_defaults(uname)
                except Exception as e:
                    logger.debug(f"ensure_defaults({uname}): {e}")
        except Exception as e:
            logger.debug(f"Default tasks: {e}")

    # Reconcile built-in tasks before the runner starts. Otherwise legacy
    # scheduled built-ins can fire once before being converted to event tasks.
    await _ensure_default_tasks()

    # Disk-backed skills are not covered by the DB legacy-owner sweep. Repair
    # ownerless or deleted/test-owner SKILL.md files so strict owner filtering
    # does not make an existing library look empty after auth/account changes.
    try:
        import json as _json
        auth_path = AUTH_FILE
        with open(auth_path, encoding="utf-8") as f:
            users = _json.load(f).get("users", {})
        primary_owner = None
        for uname, udata in users.items():
            if udata.get("is_admin") is True:
                primary_owner = uname
                break
        if not primary_owner and users:
            primary_owner = next(iter(users))
        if primary_owner:
            changed = skills_manager.backfill_owner(primary_owner, set(users.keys()))
            if changed:
                logger.info("Assigned %s legacy skill file(s) to %s", changed, primary_owner)
    except Exception as e:
        logger.debug(f"Skill owner backfill skipped: {e}")

    # Start scheduled task runner — skip when running under a cron-driven
    # deployment where an external worker drives task firing. Mirrors
    # `ODYSSEUS_INPROCESS_POLLERS` from the email pollers.
    _tasks_inprocess = os.environ.get("ODYSSEUS_INPROCESS_TASKS", "1").strip().lower()
    if _tasks_inprocess not in ("0", "false", "no", "off", ""):
        await task_scheduler.start()
    else:
        logger.info(
            "In-process task scheduler disabled (ODYSSEUS_INPROCESS_TASKS=0); "
            "drive task firing externally (e.g. cron)."
        )
    # Periodic null-owner sweep — re-runs the legacy-owner assignment hourly
    # so any data created while auth was disabled / localhost-bypassed gets
    # claimed by the admin instead of staying world-visible (M19).
    async def _null_owner_sweep_loop():
        while True:
            try:
                await asyncio.sleep(3600)
                from core.database import _migrate_assign_legacy_owner
                await asyncio.to_thread(_migrate_assign_legacy_owner)
            except Exception as e:
                logger.debug(f"Null-owner sweep skipped: {e}")
                await asyncio.sleep(3600)

    _supervisor.spawn(_null_owner_sweep_loop(), name="null-owner-sweep")

    # Durable workflows continue while their chat is closed. Draft runs and
    # unanswered human approvals are never started by this worker.
    from src.workflows.scheduler import scheduler_loop as _workflow_loop
    _supervisor.spawn(_workflow_loop(), name="workflow-continuation")

    from src.artifact_migration import startup_copy as _artifact_copy
    _supervisor.spawn(_artifact_copy(), name="artifact-identity-copy")

    # Lot 36 / item 6: `src.artifact_migration.migrate_manifests` (idempotent —
    # an occurrence that already has a manifest is skipped, see its own
    # docstring) already existed but nothing ever called it with dry_run=False
    # at boot, so occurrences created before manifests existed (including ones
    # `_artifact_copy` above just backfilled) stayed without one forever.
    # Defined here rather than in src/artifact_migration.py because this lot's
    # file scope does not include that module — same bounded/restartable
    # cursor shape as `startup_copy` just above it.
    async def _artifact_manifest_backfill():
        from src.artifact_migration import migrate_manifests
        cursor = ""
        total_created = 0
        while True:
            report = await asyncio.to_thread(migrate_manifests, dry_run=False, after_id=cursor)
            total_created += report["created"]
            if not report["next_cursor"]:
                if total_created:
                    logger.info("Backfilled %d artifact manifest(s) at boot", total_created)
                return
            cursor = report["next_cursor"]
            await asyncio.sleep(0)

    _supervisor.spawn(_artifact_manifest_backfill(), name="artifact-manifest-backfill")
    from src.media_scheduler import scheduler_loop as _media_loop
    _supervisor.spawn(_media_loop(), name="media-continuation")
    # Mini apps: the notices they leave for later, and the weekly round that keeps the saved ones opening.
    from src.miniapps.health import watch as _miniapp_round
    from src.miniapps.reminders import watch as _miniapp_reminders
    _supervisor.spawn(_miniapp_round(), name="miniapp-round")
    _supervisor.spawn(_miniapp_reminders(), name="miniapp-reminders")

    if _tasks_inprocess not in ("0", "false", "no", "off", ""):
        from src.night.shift import loop as _night_loop
        _supervisor.spawn(_night_loop(), name="night-turn")

    # Keep Context Engine indexes and degradable memories healthy without
    # making the first user turn pay the maintenance cost.
    try:
        from src.context_engine.maintenance import scheduler_loop as _context_maintenance_loop
        _supervisor.spawn(_context_maintenance_loop(), name="context-maintenance")
    except Exception as _e:
        logger.warning("Failed to start context maintenance: %s", _e)

    # Persisted, owner-checked session history for compiles that carry no
    # live transcript (/api/context/compile, shadow compiles). A live turn's
    # `history_scope` still wins over it — see
    # src/context_engine/adapters/sessions.py::history_provider.
    try:
        from src.context_engine.adapters.session_store import install_default_history_provider
        install_default_history_provider()
    except Exception as _e:
        logger.warning("Failed to install the context history provider: %s", _e)

    # Turn Project Context Links' queued/stale states into a real searchable
    # index. Legacy ownerless projects are scoped to the primary admin here;
    # the worker itself deliberately refuses to guess an owner.
    try:
        from src.project_context.indexer import scheduler_loop as _project_index_loop

        def _project_index_projects():
            users = list(auth_manager.list_users() or ())
            names = [str(row.get("username") or "").strip() for row in users
                     if isinstance(row, dict) and str(row.get("username") or "").strip()]
            primary = next((str(row.get("username") or "").strip() for row in users
                            if isinstance(row, dict) and row.get("is_admin")), "")
            primary = primary or (names[0] if names else "")
            from services.projects import get_store as _project_store
            projects = []
            for raw in _project_store().list(None) or ():
                if not isinstance(raw, dict):
                    continue
                project = dict(raw)
                project["owner"] = str(project.get("owner") or primary or "").strip()
                if project["owner"]:
                    projects.append(project)
            return projects

        _supervisor.spawn(
            _project_index_loop(projects_provider=_project_index_projects),
            name="project-context-index",
        )
    except Exception as _e:
        logger.warning("Failed to start project context indexer: %s", _e)

    # Refresh the owner-scoped State Mirror in the background.  The provider
    # is app-owned because only the app has both the authenticated user list
    # and the legacy-project ownership rule in hand.
    try:
        from src.state_mirror.service import scheduler_loop as _state_mirror_loop

        def _state_mirror_scopes():
            users = list(auth_manager.list_users() or ())
            names = [str(row.get("username") or "").strip() for row in users
                     if isinstance(row, dict) and str(row.get("username") or "").strip()]
            primary = next((str(row.get("username") or "").strip() for row in users
                            if isinstance(row, dict) and row.get("is_admin")), "")
            primary = primary or (names[0] if names else "")
            from services.projects import get_store as _project_store
            projects = list(_project_store().list(None) or ())
            scopes = []
            owners_with_scope = set()
            for project in projects:
                if not isinstance(project, dict):
                    continue
                owner = str(project.get("owner") or primary or "").strip()
                if not owner:
                    continue
                owners_with_scope.add(owner)
                scopes.append({
                    "owner": owner,
                    "project_id": str(project.get("id") or ""),
                    "workspace": str(project.get("workspace") or ""),
                })
            for owner in names:
                if owner not in owners_with_scope:
                    scopes.append({"owner": owner})
            return scopes

        _supervisor.spawn(
            _state_mirror_loop(scopes_provider=_state_mirror_scopes),
            name="state-mirror-sweep",
        )
    except Exception as _e:
        logger.warning("Failed to start State Mirror maintenance: %s", _e)

    # Nightly skill audit — at ~02:00 local, test + judge a batch of the
    # least-recently-checked skills, auto-fixing/escalating weak ones (never
    # deletes). Rotates through the library so each night covers different
    # skills. Gated by the `skill_audit_nightly` setting (default on); hour via
    # `skill_audit_hour` (default 2), batch size via `skill_audit_batch` (8).
    async def _skill_audit_nightly_loop():
        from datetime import timedelta
        while True:
            try:
                from src.settings import get_setting
                hour = int(get_setting("skill_audit_hour", 2) or 2)
            except Exception:
                hour = 2
            now = datetime.now()
            nxt = now.replace(hour=hour % 24, minute=0, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            await asyncio.sleep(max(60, (nxt - now).total_seconds()))
            try:
                from src.settings import get_setting
                if not get_setting("skill_audit_nightly", True):
                    continue
                batch = int(get_setting("skill_audit_batch", 8) or 8)
                from routes.skills_routes import run_scheduled_skill_audit
                await run_scheduled_skill_audit(skills_manager, owner=None, max_skills=batch)
            except Exception as e:
                logger.warning(f"Nightly skill audit failed: {e}")

    _supervisor.spawn(_skill_audit_nightly_loop(), name="skill-audit-nightly")

    # Skill sleep pass on a schedule - same family as the nightly audit above:
    # a system loop, not a user task. Off unless `skills_sleep_pass_enabled`;
    # runs once per local day from `skills_sleep_pass_hour` (3 h catch-up),
    # waits while the machine is busy and only PROPOSES. See
    # src/skills_runtime/sleep_schedule.py.
    try:
        from src.skills_runtime.sleep_schedule import scheduler_loop as _sleep_pass_loop
        _supervisor.spawn(_sleep_pass_loop(skills_manager), name="skills-sleep-pass")
    except Exception as _e:
        logger.warning("Failed to start the skills sleep pass schedule: %s", _e)

    # Cookbook serve lifecycle — kills scheduler-launched serves whose
    # window-end has passed. Paired with the cookbook_serve builtin
    # action; both are no-ops unless a scheduled task actually launches
    # something with end_after_min set. Removing this line + the
    # cookbook_serve entry in BUILTIN_ACTIONS + src/cookbook_serve_lifecycle.py
    # removes the feature.
    from src.cookbook_serve_lifecycle import cookbook_serve_lifecycle_loop
    _supervisor.spawn(cookbook_serve_lifecycle_loop(), name="cookbook-serve-lifecycle")

    # DGX Spark cluster: keep one endpoint per Prometheus recipe and, when
    # sparks_default_backend is on, the chat default on the Sparks while a
    # recipe serves (src/sparks.py). Best-effort; idle when Prometheus is closed.
    from src.sparks import sync_loop as _sparks_sync_loop
    _supervisor.spawn(_sparks_sync_loop(), name="sparks-sync")

    # WhatsApp bridge kept alive where this Faustus runs (src/whatsapp_keeper.py).
    from src.whatsapp_keeper import keep_loop as _whatsapp_keep_loop
    from src.approval_channels import keep_loop as _approval_channel_loop
    _supervisor.spawn(_approval_channel_loop(), name="approval-inbox")
    _supervisor.spawn(_whatsapp_keep_loop(), name="whatsapp-keeper")

    # A snapshot for diagnostics only. The supervisor owns these; nothing may
    # rely on this list to keep a task alive or to find it at shutdown.
    app.state._startup_tasks = _supervisor.live()
    # OPS-05: startup actually finished — clear the boot marker set above so
    # the next launch does not count this one as unfinished.
    try:
        from src import safe_mode
        safe_mode.mark_boot_completed()
    except Exception as e:
        logger.debug(f"safe_mode boot marker skipped: {e}")
    try:
        from core import run_marker as _run_marker_done
        _run_marker_done.startup_finished()
    except Exception:  # noqa: BLE001 - diagnostics never block startup
        pass
    logger.info("Application startup complete")

async def _shutdown_event():
    """Tear down in the only order that is safe (B-013).

    Stop admitting work, stop the schedulers that admit more of it, drain what
    is already in flight, cancel the rest — and only then close the clients and
    the persistence those tasks were using. The last clause is the one the old
    sequence got wrong: it disconnected MCP while `_startup_mcp_connections`
    was still running, so a slow `connect_all_enabled()` reconnected every
    server moments after `disconnect_all()` had closed them, and the process
    exited holding sockets it believed it had released.
    """
    logger.info("Application shutting down...")
    if "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            from core import run_marker as _run_marker
            _run_marker.clear(os.path.join(DATA_DIR, "logs", "running.json"))
        except Exception:  # noqa: BLE001
            pass
    try:
        from src import bg_monitor as _bg_monitor
    except Exception as e:  # pragma: no cover - the monitor is optional
        logger.debug(f"Background-job monitor unavailable at shutdown: {e}")
        _bg_monitor = None
    # 1. Admit no new work. Ordering matters more than the individual calls:
    #    everything below can await, and each await is a chance for a task that
    #    is still accepting to start something new behind us.
    background_supervisor.stop_accepting()
    if _bg_monitor is not None:
        _bg_monitor.stop_accepting()
    try:
        webhook_manager.stop_accepting()
    except Exception as e:
        logger.debug(f"Webhook manager stop_accepting skipped: {e}")

    # 2. Stop the schedulers, which are the things that would otherwise keep
    #    handing out new work while we drain.
    try:
        await task_scheduler.stop()
        try:
            from src import model_warmup
            await model_warmup.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            from src import model_lease
            await model_lease.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            from src import engine_swap
            await engine_swap.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            from src import model_server_heal
            await model_server_heal.stop()
        except Exception:
            pass
        try:
            from src.chat_bridges import stop_telegram_bridge
            await stop_telegram_bridge()
            from src.chat_bridges.xchat_bridge import stop_xchat_bridge
            await stop_xchat_bridge()
        except Exception:  # noqa: BLE001
            pass
    except Exception:
        pass

    # 3. Drain bounded effects, then cancel whatever outlives the deadline.
    deadline = time.monotonic() + SHUTDOWN_DRAIN_TIMEOUT_S
    if _bg_monitor is not None:
        try:
            await _bg_monitor.drain(deadline)
        except Exception as e:
            logger.warning(f"Background-job monitor drain error: {e}")
    interrupted = []
    try:
        interrupted = await background_supervisor.close(
            drain_timeout=max(0.0, deadline - time.monotonic())
        )
    except Exception as e:
        logger.warning(f"Background task shutdown error: {e}")
    if interrupted:
        # Named, not counted: the next boot's recovery paths reason about which
        # work was cut off (src/agent_runs.py, src/crash_recovery.py), and a
        # bare count cannot tell a cancelled backup from a cancelled warmup.
        logger.warning("Interrupted %d background task(s) at shutdown: %s",
                       len(interrupted), ", ".join(interrupted))
    if _bg_monitor is not None:
        try:
            await _bg_monitor.close()
        except Exception as e:
            logger.warning(f"Background-job monitor close error: {e}")

    # 4. Close clients and persistence — safe only now that nothing owned by
    #    this process is still running to reopen them.
    try:
        await webhook_manager.close(drain_timeout=1.0)
    except Exception as e:
        logger.warning(f"Webhook manager shutdown error: {e}")
    try:
        await mcp_manager.disconnect_all()
    except Exception as e:
        logger.warning(f"MCP shutdown error: {e}")
    try:
        from src.llm_core import close_owned_http_clients
        await close_owned_http_clients()
    except Exception as e:
        logger.warning(f"LLM HTTP pool shutdown error: {e}")
    app.state._startup_tasks = []
    logger.info("Application shutdown complete")


def _insecure_bind_warning(bind_host: str, ssl_certfile: Optional[str],
                            ssl_keyfile: Optional[str]) -> Optional[str]:
    """Lote 50 wiring: nothing in the `__main__` runner ever refused a
    non-loopback bind — the deployment docs assume a reverse proxy terminates
    TLS in front of this process — but a plain HTTP admin/API surface
    reachable off-box with no TLS anywhere in the picture is exactly the
    misconfiguration an operator is most likely to hit by accident
    (APP_BIND=0.0.0.0 to reach it from another machine, forgetting the
    proxy). Returns the warning text, or None when the bind is loopback or
    both SSL files are configured — a pure function so it is testable without
    actually starting uvicorn.
    """
    if bind_host in ("127.0.0.1", "::1", "localhost"):
        return None
    if ssl_certfile and ssl_keyfile:
        return None
    return (
        f"Binding to {bind_host} without TLS (APP_SSL_CERTFILE/APP_SSL_KEYFILE not set) — "
        "this process will serve plain HTTP off loopback. Put it behind a TLS-"
        "terminating reverse proxy, or set APP_SSL_CERTFILE/APP_SSL_KEYFILE."
    )


gc.freeze()
gc.enable()

if __name__ == "__main__":
    import uvicorn

    bind_host = os.getenv("APP_BIND", "127.0.0.1")
    bind_port = int(os.getenv("APP_PORT", "7000"))
    ssl_certfile = os.getenv("APP_SSL_CERTFILE") or None
    ssl_keyfile = os.getenv("APP_SSL_KEYFILE") or None

    _warning = _insecure_bind_warning(bind_host, ssl_certfile, ssl_keyfile)
    if _warning:
        logger.warning(_warning)

    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info",
                ssl_certfile=ssl_certfile, ssl_keyfile=ssl_keyfile)
