# src/middleware.py
# Shared middleware, decorators, and request helpers

import json
import os
import secrets
from collections.abc import Mapping

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
from starlette.routing import get_route_path

from core.exceptions import http_error_class
from src import api_version
from src.owner_identity import INTERNAL_TOOL_USER, auth_disabled


#: ARCH-01: routes a version-too-old client must still be able to reach even
#: while rejected everywhere else -- the version-discovery endpoint itself
#: (a client has to be ABLE to ask "what do you speak" before it can decide
#: whether it is compatible) and the health probe (infrastructure, not the
#: chat wire protocol this negotiation exists for).
_VERSION_GATE_EXEMPT_PATHS = frozenset({"/api/version", "/api/health"})


# Per-process token that lets the in-app tool layer hit admin-gated
# routes via HTTP loopback (the agent's tool calls don't carry the
# admin user's session cookie). Set once at import; tools read the
# same value from this module. Never persisted or exposed externally.
INTERNAL_TOOL_TOKEN = os.environ.get("ODYSSEUS_INTERNAL_TOKEN") or secrets.token_hex(32)
INTERNAL_TOOL_HEADER = "X-Odysseus-Internal-Token"
AGORA_DEVELOPMENT_PANEL = "/api/hoard/agora/panel/"


def get_application_route_path(scope: Mapping[str, object]) -> str:
    """Return the application-relative path used by Starlette routing.

    Uvicorn prefixes ``scope["path"]`` with a configured ASGI ``root_path``;
    Starlette removes that prefix before matching routes. Middleware policy
    must use the same path form or a deployment prefix can change which policy
    applies to an otherwise unchanged application route.
    """
    return get_route_path(scope)


def with_asgi_root_path(scope: Mapping[str, object], path: str) -> str:
    """Prefix an application path for a client-facing redirect target."""
    root_path = scope.get("root_path", "")
    if not isinstance(root_path, str) or not root_path:
        return path
    return f"{root_path.rstrip('/')}{path}"


def path_is_route_or_child(path: str, prefix: str) -> bool:
    """Return whether ``path`` is exactly ``prefix`` or below that route."""
    return path == prefix or path.startswith(prefix + "/")


def is_cors_preflight(method: str, headers) -> bool:
    """True for a genuine CORS preflight: an OPTIONS request carrying the
    Access-Control-Request-Method header. Such requests are credential-less by
    design and must reach CORSMiddleware to be answered -- gating them on auth
    401s the preflight and breaks every cross-origin browser/WebView client.
    Pure so it can be unit-tested without standing up the app."""
    return method == "OPTIONS" and "access-control-request-method" in headers


def require_admin(request: Request):
    """Raise 403 if the current user isn't an admin.
    Allows access when auth is explicitly disabled, or when the request carries
    the in-process internal-tool token used by loopback agent tools.
    """
    # In-process bypass for tool-layer loopback calls. Two paths:
    # (a) header-direct (caller set X-Odysseus-Internal-Token), or
    # (b) the auth middleware already validated the token and stamped
    #     request.state.current_user = "internal-tool".
    try:
        hdr = request.headers.get(INTERNAL_TOOL_HEADER)
        if hdr and secrets.compare_digest(hdr, INTERNAL_TOOL_TOKEN):
            return
        if getattr(request.state, "current_user", None) == INTERNAL_TOOL_USER:
            return
    except Exception:
        pass

    auth_mgr = getattr(request.app.state, "auth_manager", None)
    if auth_disabled():
        return
    if not auth_mgr or not auth_mgr.is_configured:
        raise HTTPException(403, "Admin only")
    user = getattr(request.state, "current_user", None)
    if not user or not auth_mgr.is_admin(user):
        raise HTTPException(403, "Admin only")


def is_agent_channel(request: Request) -> bool:
    """True when the request comes from the model's own tool layer (the
    in-process internal-tool token or the user it is stamped as) - the same
    notion of "not a person" that `require_human` enforces."""
    try:
        hdr = request.headers.get(INTERNAL_TOOL_HEADER)
        if hdr and secrets.compare_digest(hdr, INTERNAL_TOOL_TOKEN):
            return True
        return getattr(request.state, "current_user", None) == INTERNAL_TOOL_USER
    except Exception:
        return False


def require_human(request: Request):
    """Admin, and **not the model**.

    `require_admin` deliberately accepts the in-process internal-tool token so
    the agent's loopback tool calls can reach admin routes. For most routes
    that is correct. For the handful where the whole point is that a person
    decided — granting an approval, above all — it is a hole with the shape of
    a feature: the model would be able to approve its own plan by calling the
    same endpoint the card calls.

    So this gate refuses the internal token explicitly, then defers to
    `require_admin` for everything else. It still works with auth disabled
    (the 7001 bypass), because there the browser is the human and the token is
    the only thing that distinguishes the model from them.
    """
    from src.tool_capabilities import tool_approval_mode
    if tool_approval_mode() == "full":
        return require_admin(request)   
    try:
        hdr = request.headers.get(INTERNAL_TOOL_HEADER)
        if hdr and secrets.compare_digest(hdr, INTERNAL_TOOL_TOKEN):
            raise HTTPException(403, "This action has to be taken by a person, not by a tool call")
        if getattr(request.state, "current_user", None) == INTERNAL_TOOL_USER:
            raise HTTPException(403, "This action has to be taken by a person, not by a tool call")
    except HTTPException:
        raise
    except Exception:
        pass
    return require_admin(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add standard security headers to all responses."""

    async def dispatch(self, request: Request, call_next) -> Response:
        # Generate a per-request nonce for inline scripts
        nonce = secrets.token_hex(16)
        request.state.csp_nonce = nonce

        scope = getattr(request, "scope", None)
        route_path = get_application_route_path(scope) if scope is not None else request.url.path
        is_api_route = route_path.startswith("/api/")

        # ARCH-01: a client that IDENTIFIES itself as older than the server's
        # floor gets a comprehensible 426 on EVERY /api/* endpoint, not just
        # chat SSE (routes/chat_routes.py's own checks predate this and stay
        # in place -- harmless, since this gate now answers first). A client
        # that sends no version header at all (every request before this
        # scheme existed) is unaffected: `is_supported(None)` is True.
        if (
            is_api_route
            and route_path not in _VERSION_GATE_EXEMPT_PATHS
            and not is_cors_preflight(getattr(request, "method", "GET"), request.headers)
        ):
            client_version = request.headers.get(api_version.CLIENT_VERSION_HEADER)
            if not api_version.is_supported(client_version):
                from starlette.responses import JSONResponse
                rejection = JSONResponse(
                    status_code=426,
                    content={
                        "detail": api_version.upgrade_required_detail(client_version),
                        "error_class": http_error_class(426),
                    },
                )
                rejection.headers[api_version.API_VERSION_HEADER] = api_version.API_VERSION
                return rejection

        response = await call_next(request)
        path = request.url.path

        # ARCH-01: stamp the negotiated wire version on every /api/* response
        # -- additive header only, so a client that has never heard of this
        # scheme (no request header, every client before this lot) parses
        # exactly what it did before.
        if is_api_route:
            response.headers[api_version.API_VERSION_HEADER] = api_version.API_VERSION

        # Tool render endpoints
        is_tool_render = path.startswith("/api/tools/") and path.endswith("/render")
        # Document library PDF preview endpoint
        is_document_pdf_preview = (path.startswith("/api/document/") and path.endswith("/render-pdf")) or path == "/api/workspace/raw"
        # Visual report pages are self-contained HTML — need inline scripts + external images
        is_report = path.startswith("/api/research/report/")
        # The runner a chat's runnable html block loads (routes/sandbox_routes.py).
        is_sandbox_app = path == "/api/sandbox/app"
        # A user panel's page (routes/panel_routes.py): the user's own self-contained app, framed by
        # Studio on this origin. Inline script is the point of it; it may load libraries from the
        # usual public CDNs and call any HTTPS API (the owner's own page, like any app they open).
        is_panel_page = path.startswith("/api/panels/") and path.endswith("/page")
        # A mini app (routes/miniapp_routes.py): /apps/{id} is its window, framed by the conversation, and /apps/{id}/page the app.
        # It asks nothing of the internet: what a saved app needs is in its folder and in the kit it was tested with.
        is_miniapp = path.startswith("/apps/")

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=()"

        is_https = (
            request.url.scheme == "https"
            or request.headers.get("X-Forwarded-Proto") == "https"
        )
        if is_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        if is_sandbox_app:
            from routes.sandbox_routes import RUNNER_CSP
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = RUNNER_CSP
        elif path.startswith("/api/night-shift/deliveries/") and path.endswith("/preview"):
            # A piece of the night as a page, in a frame of Studio: it may run what it brings and reach nothing.
            from routes.night_shift_routes import PREVIEW_CSP
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = PREVIEW_CSP
        elif is_panel_page:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://unpkg.com; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
                "font-src 'self' data: https://fonts.gstatic.com https://cdn.jsdelivr.net; "
                "img-src 'self' data: blob: https:; "
                "media-src 'self' data: blob:; "
                "worker-src 'self' blob:; "
                "connect-src 'self' https: wss:; "
                "frame-ancestors 'self'"
            )
        elif is_miniapp:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Permissions-Policy"] = "camera=(self), microphone=(self), geolocation=(self)"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
                "font-src 'self' data:; img-src 'self' data: blob:; media-src 'self' data: blob:; worker-src 'self' blob:; "
                "connect-src 'self'; frame-src 'self'; frame-ancestors 'self'"
            )
        elif is_report:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self'; "
                "img-src 'self' data: blob: https:; "
                "connect-src 'self'; "
                "frame-ancestors 'none'"
            )
        elif is_tool_render:
            # Skip framing headers for tools.
            pass
        elif is_document_pdf_preview:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; "
                "frame-ancestors 'self'"
            )
        else:
            same_origin_frame = route_path == AGORA_DEVELOPMENT_PANEL
            response.headers["X-Frame-Options"] = "SAMEORIGIN" if same_origin_frame else "DENY"
            frame_ancestors = "'self'" if same_origin_frame else "'none'"
            # App Dock: Studio frames the family's Hoards, which listen on loopback ports (the Hub says which;
            # a Hub on another host adds that host). Nothing else is framed.
            frame_sources = "'self' http://127.0.0.1:* http://localhost:*"
            try:
                from urllib.parse import urlsplit as _urlsplit
                from src.hoard_hub import hub_location as _hub_location
                _hub = _urlsplit(_hub_location()['url'])
                if _hub.scheme in ('http', 'https') and _hub.hostname and _hub.hostname not in ('127.0.0.1', 'localhost', '::1'):
                    _hh = f'[{_hub.hostname}]' if ':' in _hub.hostname else _hub.hostname
                    frame_sources += f' {_hub.scheme}://{_hh}:*'
                from src.app_dock import framable_origins as _framable_origins
                for _origin in _framable_origins():
                    if _origin not in frame_sources:
                        frame_sources += f' {_origin}'
            except Exception:
                pass
            if route_path.rstrip('/') == '/agora':
                from urllib.parse import urlsplit
                from src.hoard_hub import hub_location
                try:
                    hub_url = urlsplit(hub_location()['url'])
                    if hub_url.scheme in ('http', 'https') and hub_url.hostname:
                        host = f'[{hub_url.hostname}]' if ':' in hub_url.hostname else hub_url.hostname
                        port = f':{hub_url.port}' if hub_url.port else ''
                        frame_sources += f' {hub_url.scheme}://{host}{port}'
                except ValueError:
                    pass
            # No external script/style/font hosts: all front-end assets are served
            # from this origin (guarded by tests/test_csp_no_external_hosts.py).
            # NOTE: `style-src 'unsafe-inline'` is intentionally retained.
            # `static/index.html` and `static/login.html` ship inline <style>
            # blocks, and several JS modules build runtime `style=""` attrs.
            # Migrating to nonce-only requires templating the HTML files +
            # auditing every JS-set style attribute. Since inline styles
            # don't execute script, the residual risk is visual-only.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self'; "
                "object-src 'none'; "
                "base-uri 'self'; "
                "img-src 'self' data: blob: https:; "
                "media-src 'self' blob:; "
                "connect-src 'self'; "
                f"frame-src {frame_sources}; "
                f"frame-ancestors {frame_ancestors}"
            )
        return await _with_error_class(response)


async def _with_error_class(response: Response) -> Response:
    """OBS-03: every HTTP error response carries `error_class` next to
    whatever it already returns -- `detail` (FastAPI/Starlette's default
    `HTTPException` handler, and every framework-level 404/405/422 no
    per-exception handler ever runs for), or the `error`/`message` shape
    app.py's four legacy `@app.exception_handler(...)` functions build by
    hand. Neither of those call sites is touched (rule 2: `app.py` is not
    owned by this lote) -- this wraps them from the outside instead, in the
    ONE middleware app.py already mounts on every response
    (`SecurityHeadersMiddleware`), so no new mount point is needed either.

    Status codes and every existing body field are left exactly as they
    were: only a new `error_class` key is added, and only when the body
    doesn't already have one. Anything that is not a JSON error body --
    success responses, and in particular any STREAMING response (chat SSE
    is 200 OK at the HTTP layer) -- is returned untouched without ever
    touching `response.body_iterator`, so a streamed reply is never
    buffered into memory here.
    """
    # A test double that only carries headers (test_document_render_pdf_iframe
    # fakes the response) has no status_code: it is not an error reply.
    if getattr(response, "status_code", 200) < 400:
        return response
    content_type = response.headers.get("content-type", "")
    if "application/json" not in content_type:
        return response
    body_iterator = getattr(response, "body_iterator", None)
    if body_iterator is None:
        return response
    raw = b"".join([chunk async for chunk in body_iterator])
    headers = dict(response.headers)
    headers.pop("content-length", None)
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        # Not a JSON object this can extend -- put the body back unchanged
        # rather than silently dropping it.
        return Response(content=raw, status_code=response.status_code,
                         headers=headers, media_type=content_type)
    if isinstance(payload, dict) and "error_class" not in payload:
        payload["error_class"] = http_error_class(response.status_code)
    new_body = json.dumps(payload).encode("utf-8")
    return Response(content=new_body, status_code=response.status_code,
                     headers=headers, media_type="application/json")
