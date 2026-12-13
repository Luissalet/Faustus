"""Authentication routes — login, logout, signup, status, user management."""

from fastapi import APIRouter, Request, Response, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from typing import Optional
import asyncio
import logging
import os

import json
import re
from pathlib import Path

from core.atomic_io import atomic_write_json, atomic_write_text
from core.auth import AuthManager, RESERVED_USERNAMES, SetAdminResult, TOKEN_TTL
from core.middleware import with_asgi_root_path
from core import oidc as oidc_mod
from src.constants import DEEP_RESEARCH_DIR, MEMORY_FILE, PASSWORD_MIN_LENGTH, SKILLS_DIR
from src.rate_limiter import RateLimiter
from src.settings_scrub import mask_secrets, restore_masked, scrub_settings
from src.owner_identity import auth_disabled as _auth_disabled
from src.agent_settings_schema import coerce_setting_value
from src.settings import (
    load_settings as _load_settings,
    save_settings as _save_settings,
    load_features as _load_features,
    save_features as _save_features,
    DEFAULT_SETTINGS,
    TTS_API_FORMATS,
    RETIRED_SETTING_KEYS,
    without_retired_settings,
)
from src.integrations import (
    load_integrations,
    add_integration,
    update_integration,
    delete_integration,
    get_integration,
    mask_integration_secret,
    execute_api_call,
    INTEGRATION_PRESETS,
    migrate_from_settings,
)

logger = logging.getLogger(__name__)

#: Credentials stored `enc:`-encrypted (src/secret_storage.py) instead of as typed.
#: The reader decrypts them; a plaintext value from an older file still works.
_ENCRYPTED_SETTINGS = frozenset({"telegram_bot_token", "xchat_access_token", "xchat_refresh_token",
                                  "xchat_private_keys"})


def _encrypt_setting(value: str) -> str:
    from src.secret_storage import encrypt
    return encrypt(value)


class LoginRequest(BaseModel):
    username: str
    password: str
    remember: bool = True
    totp_code: Optional[str] = None


class SetupRequest(BaseModel):
    username: str
    password: str


class SignupRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class CreateUserRequest(BaseModel):
    username: str
    password: str
    is_admin: bool = False


class DeleteUserRequest(BaseModel):
    username: str


class RenameUserRequest(BaseModel):
    username: str


class SetAdminRequest(BaseModel):
    is_admin: bool


class SetOpenRegistrationRequest(BaseModel):
    enabled: bool

SESSION_COOKIE = "odysseus_session"


def _secure_cookie(request: Request) -> bool:
    """Decide the ``Secure`` attribute of the session cookie.

    ``SECURE_COOKIES`` stays authoritative when it holds an explicit value:
    ``true`` always marks the cookie Secure (the documented knob for a TLS
    proxy), ``false`` never does, which is the escape hatch for an install
    that still answers on plain HTTP alongside HTTPS. Anything else —
    unset, or the present-but-empty value docker-compose injects for a
    variable the host has not defined — derives it from the request, so an
    HTTPS login gets a Secure cookie without any configuration.

    Either the connection scheme or ``X-Forwarded-Proto`` saying https is
    enough, which is the same test ``core/middleware.py`` applies before it
    sends HSTS. Uvicorn's proxy-headers middleware already folds that header
    into the scheme for the proxies it trusts, so reading it here only adds
    the case of a terminator that is not on a trusted address; the cost is
    that a client talking to the app directly can set the header and lock
    its own session out over plain HTTP.
    """
    configured = os.getenv("SECURE_COOKIES", "").strip().lower()
    if configured in ("true", "false"):
        return configured == "true"
    # A chained proxy sends a list — the client-facing hop comes first.
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0]
    return request.url.scheme == "https" or forwarded_proto.strip().lower() == "https"


def _spawn_devtools_mcp_restart() -> None:
    """Fire-and-forget: apply the just-saved `browser_devtools_mcp` setting.

    Deferred imports avoid a circular import (app.py builds the MCP manager
    after importing this module) and let this stay a no-op in contexts where
    MCP was never wired up (isolated route tests).
    """
    try:
        from src.agent_tools import get_mcp_manager
        from src.builtin_mcp import _spawn_bg, restart_builtin_devtools
    except Exception:  # pragma: no cover - isolated loads
        return
    manager = get_mcp_manager()
    if manager is None:
        return
    _spawn_bg(restart_builtin_devtools(manager))


def setup_auth_routes(auth_manager: AuthManager) -> APIRouter:
    from fastapi import Depends
    def account_mode(request: Request):
        if not getattr(auth_manager, 'local_only', False):
            return
        from core.middleware import get_application_route_path
        path = get_application_route_path(request.scope).removeprefix('/api/auth')
        if path in ('/setup', '/signup', '/login', '/logout', '/change-password', '/signup-toggle', '/open-signup') or path.startswith(('/users', '/2fa', '/oidc')):
            raise HTTPException(404, 'This installation uses a local workspace.')
    router = APIRouter(prefix="/api/auth", tags=["auth"], dependencies=[Depends(account_mode)])

    _login_limiter = RateLimiter(max_requests=15, window_seconds=60)
    _signup_limiter = RateLimiter(max_requests=3, window_seconds=300)
    _setup_limiter = RateLimiter(max_requests=3, window_seconds=300)

    def _get_current_user(request: Request) -> Optional[str]:
        if getattr(auth_manager, 'local_only', False):
            from src.owner_identity import DEFAULT_LOCAL_OWNER
            return DEFAULT_LOCAL_OWNER
        token = request.cookies.get(SESSION_COOKIE)
        return auth_manager.get_username_for_token(token)

    @router.post("/setup")
    async def first_run_setup(body: SetupRequest, request: Request):
        """Create initial admin account. Only works if no accounts exist."""
        if not _setup_limiter.check(request.client.host):
            raise HTTPException(429, "Too many requests — try again later")
        if auth_manager.is_configured:
            raise HTTPException(400, "Already configured")
        if len(body.password) < PASSWORD_MIN_LENGTH:
            raise HTTPException(400, f"Password must be at least {PASSWORD_MIN_LENGTH} characters")
        if len(body.username.strip()) < 1:
            raise HTTPException(400, "Username is required")
        if body.username.lower() in RESERVED_USERNAMES:
            raise HTTPException(403, "Username is reserved")
        ok = await asyncio.to_thread(auth_manager.setup, body.username, body.password)
        if not ok:
            raise HTTPException(500, "Setup failed")
        return {"ok": True, "message": "Admin account created"}

    @router.post("/signup")
    async def signup(body: SignupRequest, request: Request):
        """Create a new user account. Only works if signup is enabled by admin."""
        if not _signup_limiter.check(request.client.host):
            raise HTTPException(429, "Too many requests — try again later")
        if not auth_manager.is_configured:
            raise HTTPException(400, "Run setup first")
        if not auth_manager.signup_enabled:
            raise HTTPException(403, "Registration is disabled. Ask an admin for an account.")
        if len(body.password) < PASSWORD_MIN_LENGTH:
            raise HTTPException(400, f"Password must be at least {PASSWORD_MIN_LENGTH} characters")
        if len(body.username.strip()) < 1:
            raise HTTPException(400, "Username is required")
        if body.username.lower() in RESERVED_USERNAMES:
            raise HTTPException(403, "Username is reserved")
        ok = await asyncio.to_thread(auth_manager.create_user, body.username, body.password, is_admin=False)
        if not ok:
            raise HTTPException(409, "Username already taken")
        return {"ok": True, "message": "Account created"}

    @router.post("/login")
    async def login(body: LoginRequest, request: Request, response: Response):
        if not _login_limiter.check(request.client.host):
            raise HTTPException(429, "Too many requests — try again later")
        # Verify password first
        username = body.username.strip().lower()
        if not await asyncio.to_thread(auth_manager.verify_password, username, body.password):
            raise HTTPException(401, "Invalid credentials")
        # Check 2FA if enabled
        if auth_manager.totp_enabled(username):
            if not body.totp_code:
                # Password OK but need TOTP — tell client to show code input
                return {"ok": False, "requires_totp": True, "username": username}
            if not auth_manager.totp_verify(username, body.totp_code):
                raise HTTPException(401, "Invalid 2FA code")
        # All checks passed — create session (password already verified above)
        token = await asyncio.to_thread(auth_manager.create_session_trusted, username)
        if not token:
            raise HTTPException(401, "Invalid credentials")
        cookie_kwargs = dict(
            key=SESSION_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            secure=_secure_cookie(request),
            path="/",
        )
        if body.remember:
            cookie_kwargs["max_age"] = TOKEN_TTL
        response.set_cookie(**cookie_kwargs)
        return {"ok": True, "username": username}

    # ------------------------------------------------------------------
    # Corporate OIDC login (A22) — Authorization Code + PKCE. A separate
    # mechanism from /login above, but it finishes the exact same way: a
    # `create_session_trusted` call sets the same `odysseus_session` cookie.
    # ------------------------------------------------------------------

    def _default_oidc_redirect_uri(request: Request) -> str:
        scheme = "https" if _secure_cookie(request) else request.url.scheme
        host = request.url.netloc
        return with_asgi_root_path(request.scope, f"{scheme}://{host}/api/auth/oidc/callback")

    @router.get("/oidc/login")
    async def oidc_login(request: Request):
        issuer = str(_load_settings().get("oidc_issuer") or "").strip()
        client_id = str(_load_settings().get("oidc_client_id") or "").strip()
        if not issuer or not client_id:
            raise HTTPException(400, "OIDC is not configured")
        redirect_uri = str(_load_settings().get("oidc_redirect_uri") or "").strip() or _default_oidc_redirect_uri(request)
        scope = str(_load_settings().get("oidc_scopes") or "openid email profile")
        discovery_ttl = int(_load_settings().get("oidc_discovery_cache_seconds", 3600) or 3600)
        try:
            discovery = await oidc_mod.fetch_discovery(issuer, ttl_seconds=discovery_ttl)
        except Exception as e:
            logger.warning("OIDC discovery failed: %s", e)
            raise HTTPException(502, "Could not reach the identity provider") from e
        authorization_endpoint = discovery.get("authorization_endpoint")
        if not authorization_endpoint:
            raise HTTPException(502, "Identity provider discovery document has no authorization_endpoint")
        pending = oidc_mod.register_pending(redirect_uri=redirect_uri)
        auth_url = oidc_mod.build_authorization_url(
            authorization_endpoint=authorization_endpoint, client_id=client_id,
            redirect_uri=redirect_uri, scope=scope, state=pending["state"],
            nonce=pending["nonce"], code_challenge=pending["code_challenge"],
        )
        return RedirectResponse(url=auth_url, status_code=302)

    @router.get("/oidc/callback")
    async def oidc_callback(request: Request, code: Optional[str] = None,
                             state: Optional[str] = None, error: Optional[str] = None):
        if error:
            raise HTTPException(400, f"Identity provider returned an error: {error}")
        if not code or not state:
            raise HTTPException(400, "Missing code or state")

        # One-shot: a replayed callback (same state used twice) finds
        # nothing the second time and never creates a session.
        pending = oidc_mod.pop_pending_state(state)
        if pending is None:
            raise HTTPException(400, "Invalid, expired, or already-used login attempt")

        settings = _load_settings()
        issuer = str(settings.get("oidc_issuer") or "").strip()
        client_id = str(settings.get("oidc_client_id") or "").strip()
        raw_secret = str(settings.get("oidc_client_secret") or "")
        if raw_secret:
            from src.secret_storage import decrypt as _dec_secret
            client_secret = _dec_secret(raw_secret)
        else:
            client_secret = ""
        if not issuer or not client_id:
            raise HTTPException(400, "OIDC is not configured")
        discovery_ttl = int(settings.get("oidc_discovery_cache_seconds", 3600) or 3600)
        jwks_ttl = int(settings.get("oidc_jwks_cache_seconds", 3600) or 3600)

        discovery = await oidc_mod.fetch_discovery(issuer, ttl_seconds=discovery_ttl)
        token_endpoint = discovery.get("token_endpoint")
        jwks_uri = discovery.get("jwks_uri")
        if not token_endpoint or not jwks_uri:
            raise HTTPException(502, "Identity provider discovery document is incomplete")

        token_data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending["redirect_uri"],
            "client_id": client_id,
            "code_verifier": pending["verifier"],
        }
        if client_secret:
            token_data["client_secret"] = client_secret
        try:
            status_code, token_body = await oidc_mod.exchange_code_for_token(token_endpoint, token_data)
        except Exception as e:
            logger.warning("OIDC token exchange failed: %s", e)
            raise HTTPException(502, "Could not reach the identity provider token endpoint") from e
        if status_code != 200:
            raise HTTPException(401, "Token exchange rejected by identity provider")
        id_token = token_body.get("id_token")
        if not id_token:
            raise HTTPException(401, "Identity provider response had no id_token")

        jwks = await oidc_mod.fetch_jwks(jwks_uri, ttl_seconds=jwks_ttl)
        try:
            claims = oidc_mod.verify_id_token(
                id_token, jwks=jwks, issuer=issuer, audience=client_id, nonce=pending["nonce"],
            )
        except oidc_mod.OidcError as e:
            raise HTTPException(e.status, str(e)) from e

        if not claims.get("email_verified"):
            raise HTTPException(403, "Identity provider email is not verified")
        email = str(claims.get("email") or "").strip().lower()
        allowed_emails = settings.get("oidc_allowed_emails") or []
        allowed_domains = settings.get("oidc_allowed_domains") or []
        if not oidc_mod.is_email_allowed(email, allowed_emails=allowed_emails, allowed_domains=allowed_domains):
            raise HTTPException(403, "This email is not permitted to sign in")

        sub = str(claims.get("sub") or "")
        if not sub:
            raise HTTPException(401, "id_token has no subject claim")

        admin_emails = settings.get("oidc_admin_emails") or []
        admin_group = str(settings.get("oidc_admin_group") or "")
        wants_admin = oidc_mod.is_admin_identity(claims, admin_emails=admin_emails, admin_group=admin_group)

        username = await asyncio.to_thread(
            auth_manager.resolve_or_create_oidc_user, sub, email, wants_admin,
        )
        if not username:
            raise HTTPException(500, "Could not provision a local account for this identity")

        token = await asyncio.to_thread(auth_manager.create_session_trusted, username)
        if not token:
            raise HTTPException(500, "Could not start a session")

        redirect = RedirectResponse(url=with_asgi_root_path(request.scope, "/"), status_code=302)
        redirect.set_cookie(
            key=SESSION_COOKIE, value=token, httponly=True, samesite="lax",
            secure=_secure_cookie(request), path="/", max_age=TOKEN_TTL,
        )
        return redirect

    @router.post("/logout")
    async def logout(request: Request, response: Response):
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            auth_manager.revoke_token(token)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @router.get("/status")
    async def auth_status(request: Request):
        token = request.cookies.get(SESSION_COOKIE)
        result = auth_manager.status(token)
        result["signup_enabled"] = auth_manager.signup_enabled
        result["auth_enabled"] = not _auth_disabled()
        result["auth_disabled"] = _auth_disabled()
        if _auth_disabled():
            # AUTH_ENABLED=false: the server already lets every request act as
            # the operator (require_user/require_admin pass), so the UI must
            # not hide admin controls behind a login that does not exist.
            result["authenticated"] = True
            result["is_admin"] = True
            result["auth_disabled"] = True
            try:
                from core.auth import ADMIN_PRIVILEGES
                result["privileges"] = dict(ADMIN_PRIVILEGES)
            except Exception:
                pass
            return result
        # Include the caller's effective privileges so the frontend can
        # hide / dim UI controls the user isn't allowed to use. Admins get
        # ADMIN_PRIVILEGES (everything on), regular users get their stored
        # set merged with DEFAULT_PRIVILEGES.
        try:
            u = result.get("username")
            if u:
                result["privileges"] = auth_manager.get_privileges(u)
        except Exception:
            pass
        return result

    @router.get("/policy")
    async def auth_policy():
        """Return public auth policy constants for the frontend."""
        return auth_manager.policy()

    @router.post("/change-password")
    async def change_password(body: ChangePasswordRequest, request: Request):
        user = _get_current_user(request)
        if not user:
            raise HTTPException(401, "Not authenticated")
        if len(body.new_password) < PASSWORD_MIN_LENGTH:
            raise HTTPException(400, f"Password must be at least {PASSWORD_MIN_LENGTH} characters")
        current_token = request.cookies.get(SESSION_COOKIE)
        ok = await asyncio.to_thread(auth_manager.change_password, user, body.current_password, body.new_password)
        if not ok:
            raise HTTPException(400, "Current password is incorrect")
        await asyncio.to_thread(auth_manager.revoke_user_sessions, user, current_token)
        return {"ok": True}

    # ------------------------------------------------------------------
    # Two-factor authentication
    # ------------------------------------------------------------------

    @router.post("/2fa/setup")
    async def totp_setup(request: Request):
        """Generate a TOTP secret and return the QR code URI."""
        user = _get_current_user(request)
        if not user:
            raise HTTPException(401, "Not authenticated")
        if auth_manager.totp_enabled(user):
            raise HTTPException(400, "2FA is already enabled")
        secret = auth_manager.totp_generate_secret(user)
        if not secret:
            raise HTTPException(500, "Failed to generate secret")
        uri = auth_manager.totp_get_provisioning_uri(user, secret)
        # Generate QR code as base64 PNG
        import qrcode, io, base64
        qr = qrcode.make(uri, box_size=6, border=2)
        buf = io.BytesIO()
        qr.save(buf, format="PNG")
        qr_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {"secret": secret, "uri": uri, "qr_code": f"data:image/png;base64,{qr_b64}"}

    class TotpVerifyRequest(BaseModel):
        code: str

    @router.post("/2fa/confirm")
    async def totp_confirm(body: TotpVerifyRequest, request: Request):
        """Verify a TOTP code to confirm 2FA setup. Returns backup codes."""
        user = _get_current_user(request)
        if not user:
            raise HTTPException(401, "Not authenticated")
        backup = auth_manager.totp_confirm_enable(user, body.code)
        if backup is None:
            raise HTTPException(400, "Invalid code — try again")
        # SEC-1 (B-020): only the hashes are stored, so this response is the
        # one and only time the codes exist in readable form.
        return {"ok": True, "backup_codes": backup}

    class TotpDisableRequest(BaseModel):
        password: str

    @router.post("/2fa/disable")
    async def totp_disable(body: TotpDisableRequest, request: Request):
        """Disable 2FA. Requires password confirmation."""
        user = _get_current_user(request)
        if not user:
            raise HTTPException(401, "Not authenticated")
        if not auth_manager.totp_disable(user, body.password):
            raise HTTPException(400, "Invalid password")
        return {"ok": True}

    @router.get("/2fa/status")
    async def totp_status(request: Request):
        """Check if 2FA is enabled for the current user."""
        user = _get_current_user(request)
        if not user:
            raise HTTPException(401, "Not authenticated")
        return {"enabled": auth_manager.totp_enabled(user)}

    # Admin-only routes
    @router.get("/users")
    async def list_users(request: Request):
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        return {"users": auth_manager.list_users()}

    @router.post("/users")
    async def admin_create_user(body: CreateUserRequest, request: Request):
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        if len(body.password) < PASSWORD_MIN_LENGTH:
            raise HTTPException(400, f"Password must be at least {PASSWORD_MIN_LENGTH} characters")
        if len(body.username.strip()) < 1:
            raise HTTPException(400, "Username is required")
        if body.username.lower() in RESERVED_USERNAMES:
            raise HTTPException(403, "Username is reserved")
        ok = auth_manager.create_user(body.username, body.password, body.is_admin)
        if not ok:
            raise HTTPException(409, "Username already taken")
        return {"ok": True}

    @router.put("/users/{username}/privileges")
    async def update_user_privileges(username: str, request: Request):
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        body = await request.json()
        ok = auth_manager.set_privileges(username, body)
        if not ok:
            raise HTTPException(404, "User not found or is admin")
        return {"ok": True, "privileges": auth_manager.get_privileges(username)}

    @router.put("/users/{username}/rename")
    async def rename_user(username: str, body: RenameUserRequest, request: Request):
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        old_username = (username or "").strip().lower()
        new_username = (body.username or "").strip().lower()
        if not new_username:
            raise HTTPException(400, "Username required")
        if old_username == new_username:
            return {"ok": True, "username": new_username, "renamed_self": old_username == user}
        if old_username not in auth_manager.users:
            raise HTTPException(404, "User not found")
        if new_username in auth_manager.users:
            raise HTTPException(409, "Username already taken")

        # Gate on auth first. Every mutation below is contingent on this
        # succeeding — doing it last meant a rejected rename (e.g. reserved
        # username) left file-backed owner fields already rewritten with no
        # way to roll them back.
        ok = auth_manager.rename_user(old_username, new_username, user)
        if not ok:
            raise HTTPException(400, "Cannot rename user")

        def _rollback_auth_rename() -> bool:
            # On self-rename the admin session has already moved to the new
            # username, so the rollback must authenticate as the new user.
            rollback_user = new_username if user == old_username else user
            try:
                return bool(auth_manager.rename_user(new_username, old_username, rollback_user))
            except Exception as rollback_err:
                logger.error(
                    "Failed to roll back auth rename %s -> %s after owner migration failure: %s",
                    new_username, old_username, rollback_err,
                )
                return False

        # Usernames are ownership keys for user data. Rename the common
        # owner-scoped DB rows so the account keeps access to its sessions,
        # docs, email accounts, tasks, etc.
        try:
            from sqlalchemy import func
            from core.database import (
                Base,
                EmailAccount,
                SessionLocal,
                lock_email_account_owner_mutations,
            )
            db = SessionLocal()
            try:
                # Email-account defaults are protected by per-owner mutex rows.
                # A rename crosses two owner partitions, so lock both in the
                # shared helper's canonical order before inspecting either.
                lock_email_account_owner_mutations(
                    db, old_username, new_username
                )

                source_default_ids = [
                    row[0]
                    for row in (
                        db.query(EmailAccount.id)
                        .filter(
                            func.lower(EmailAccount.owner) == old_username,
                            EmailAccount.is_default == True,  # noqa: E712
                        )
                        .order_by(EmailAccount.created_at.asc(), EmailAccount.id.asc())
                        .all()
                    )
                ]
                destination_default_ids = [
                    row[0]
                    for row in (
                        db.query(EmailAccount.id)
                        .filter(
                            func.lower(EmailAccount.owner) == new_username,
                            EmailAccount.is_default == True,  # noqa: E712
                        )
                        .order_by(EmailAccount.created_at.asc(), EmailAccount.id.asc())
                        .all()
                    )
                ]
                if destination_default_ids:
                    clear_default_ids = (
                        destination_default_ids[1:] + source_default_ids
                    )
                else:
                    clear_default_ids = source_default_ids[1:]
                if clear_default_ids:
                    (
                        db.query(EmailAccount)
                        .filter(EmailAccount.id.in_(clear_default_ids))
                        .update(
                            {EmailAccount.is_default: False},
                            synchronize_session=False,
                        )
                    )

                for mapper in Base.registry.mappers:
                    model = mapper.class_
                    if not hasattr(model, "owner"):
                        continue
                    (
                        db.query(model)
                        .filter(func.lower(model.owner) == old_username)
                        .update({"owner": new_username}, synchronize_session=False)
                    )
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
        except Exception as e:
            logger.error("Failed to rename owner references %s -> %s: %s", old_username, new_username, e)
            if not _rollback_auth_rename():
                logger.error(
                    "Auth rename %s -> %s could not be rolled back after owner migration failure",
                    old_username, new_username,
                )
            raise HTTPException(500, "Failed to rename user data")

        # Per-user prefs are JSON-backed, not SQL-backed.
        try:
            from routes.prefs_routes import _load as _load_prefs, _save as _save_prefs
            prefs = _load_prefs()
            users = prefs.get("_users") if isinstance(prefs, dict) else None
            if isinstance(users, dict):
                prefs_key = next(
                    (k for k in users if str(k).strip().lower() == old_username),
                    None,
                )
                new_taken = any(str(k).strip().lower() == new_username for k in users)
                if prefs_key is not None and not new_taken:
                    users[new_username] = users.pop(prefs_key)
                    _save_prefs(prefs)
        except Exception as e:
            logger.warning("Failed to rename user prefs %s -> %s: %s", old_username, new_username, e)

        # In-flight deep-research tasks live in the process-local
        # ResearchHandler registry. They are not covered by the persisted JSON
        # migration above, but the research routes filter and cancel by this
        # owner field while the job is running. Do this before sweeping
        # completed JSON files so a job that finishes during the rename saves
        # with the new owner or is caught by the disk sweep below.
        try:
            rh = getattr(request.app.state, "research_handler", None)
            rename_owner = getattr(rh, "rename_owner", None)
            if callable(rename_owner):
                rename_owner(old_username, new_username)
        except Exception as e:
            logger.warning("Failed to rename active research tasks %s -> %s: %s", old_username, new_username, e)

        # deep_research: each completed report is a standalone JSON file with
        # an `owner` field. research_routes filters by d.get("owner") == user,
        # so a stale owner makes every report invisible to the renamed user.
        try:
            dr_dir = Path(DEEP_RESEARCH_DIR)
            if dr_dir.is_dir():
                for p in dr_dir.glob("*.json"):
                    try:
                        d = json.loads(p.read_text(encoding="utf-8"))
                        if str(d.get("owner", "")).strip().lower() == old_username:
                            d["owner"] = new_username
                            atomic_write_json(str(p), d)
                    except Exception as err:
                        logger.warning("Failed to update research owner in %s: %s", p.name, err)
        except Exception as e:
            logger.warning("Failed to rename research owner references %s -> %s: %s", old_username, new_username, e)

        # memory.json: a flat JSON array where each entry carries an `owner`
        # field. memory_manager.load(owner=user) filters on it, so stale
        # entries disappear from the memory panel.
        try:
            if os.path.isfile(MEMORY_FILE):
                with open(MEMORY_FILE, encoding="utf-8") as fh:
                    entries = json.loads(fh.read())
                if isinstance(entries, list):
                    changed = False
                    for entry in entries:
                        if isinstance(entry, dict) and str(entry.get("owner", "")).strip().lower() == old_username:
                            entry["owner"] = new_username
                            changed = True
                    if changed:
                        atomic_write_json(MEMORY_FILE, entries)
        except Exception as e:
            logger.warning("Failed to rename memory.json owner references %s -> %s: %s", old_username, new_username, e)

        # uploads.json: upload rows use owner metadata for access checks and
        # owner-prefixed index keys for dedupe. Rename both so attachments keep
        # resolving after the account username changes.
        try:
            upload_handler = getattr(request.app.state, "upload_handler", None)
            rename_owner = getattr(upload_handler, "rename_owner", None)
            if callable(rename_owner):
                rename_owner(old_username, new_username)
        except Exception as e:
            logger.warning("Failed to rename upload owner references %s -> %s: %s", old_username, new_username, e)

        # direct personal RAG uploads live in per-owner directories and the
        # vector metadata also carries the username used for owner-filtered
        # search. Keep both in sync with the auth rename.
        try:
            from routes.personal_routes import rename_personal_upload_owner
            personal_docs_manager = getattr(request.app.state, "personal_docs_manager", None)
            if personal_docs_manager is not None:
                rag_manager = getattr(personal_docs_manager, "rag_manager", None)
                rename_personal_upload_owner(
                    old_username,
                    new_username,
                    personal_docs_manager=personal_docs_manager,
                    rag_manager=rag_manager,
                )
        except Exception as e:
            logger.warning("Failed to rename personal RAG upload owner references %s -> %s: %s", old_username, new_username, e)

        # skills: SKILL.md frontmatter carries owner: <username>; the usage
        # sidecar (_usage.json) keys entries as owner::skill-name. Both must
        # be updated or the renamed user's Skills panel goes empty.
        try:
            skills_root = Path(SKILLS_DIR)
            if skills_root.is_dir():
                _owner_re = re.compile(
                    r'(?m)^(owner:\s*)' + re.escape(old_username) + r'\s*$',
                    re.IGNORECASE,
                )
                for p in skills_root.rglob("SKILL.md"):
                    try:
                        text = p.read_text(encoding="utf-8")
                        new_text = _owner_re.sub(r'\g<1>' + new_username, text)
                        if new_text != text:
                            atomic_write_text(str(p), new_text)
                    except Exception as err:
                        logger.warning("Failed to update skill owner in %s: %s", p, err)
                usage_path = skills_root / "_usage.json"
                if usage_path.is_file():
                    try:
                        usage = json.loads(usage_path.read_text(encoding="utf-8"))
                        if isinstance(usage, dict):
                            new_usage = {}
                            changed = False
                            for k, v in usage.items():
                                owner_part, sep, skill_part = k.partition("::")
                                if sep and owner_part.lower() == old_username:
                                    new_usage[new_username + "::" + skill_part] = v
                                    changed = True
                                else:
                                    new_usage[k] = v
                            if changed:
                                atomic_write_json(str(usage_path), new_usage)
                    except Exception as err:
                        logger.warning("Failed to update skills usage keys %s -> %s: %s", old_username, new_username, err)
        except Exception as e:
            logger.warning("Failed to rename skills owner references %s -> %s: %s", old_username, new_username, e)

        # The in-memory session cache (session_manager.sessions) stores each
        # session's owner at load time. Without this patch the renamed user's
        # sessions are invisible on the next /api/sessions call because
        # get_sessions_for_user does an exact `s.owner == username` comparison
        # against stale in-memory values.
        sm = getattr(request.app.state, "session_manager", None)
        if sm is not None:
            for sess in list(getattr(sm, "sessions", {}).values()):
                if str(getattr(sess, "owner", None) or "").strip().lower() == old_username:
                    sess.owner = new_username

        # The owner-rename loop above updated ApiToken.owner in the DB, but the
        # bearer-token cache still maps each token to the OLD owner. Without
        # refreshing it, the renamed user's API tokens resolve to the old (now
        # non-existent) owner and stop reaching their data until the cache next
        # goes dirty. Invalidate it now, like the token CRUD routes do.
        invalidator = getattr(request.app.state, "invalidate_token_cache", None)
        if callable(invalidator):
            invalidator()
        return {"ok": True, "username": new_username, "renamed_self": old_username == user}

    @router.put("/users/{username}/admin")
    async def set_user_admin(username: str, body: SetAdminRequest, request: Request):
        """Promote/demote a user to/from admin. Admin only.

        The last remaining admin can't be demoted (no lockout). Self-demotion
        is allowed while another admin exists; the `self` flag tells the UI to
        reload the acting user into the normal-user view.
        """
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        result = auth_manager.set_admin(username, body.is_admin, user)
        if result is SetAdminResult.USER_NOT_FOUND:
            raise HTTPException(404, "User not found")
        if result is SetAdminResult.NOT_AUTHORIZED:
            raise HTTPException(403, "Admin only")
        if result is SetAdminResult.LAST_ADMIN:
            raise HTTPException(400, "Cannot demote the last admin")
        target = (username or "").strip().lower()
        return {
            "ok": True,
            "is_admin": body.is_admin,
            "self": target == (user or "").strip().lower(),
        }

    @router.post("/signup-toggle", deprecated=True)
    async def toggle_signup(request: Request):
        """
        Toggle open registration on/off. Admin only.

        DEPRECATED: This endpoint uses toggle semantics which can lead to unsafe state changes.
        Use PUT /open-signup instead.

        This endpoint is kept for backward compatibility and may be removed in future versions.
        """
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        auth_manager.signup_enabled = not auth_manager.signup_enabled
        return {"ok": True, "signup_enabled": auth_manager.signup_enabled}

    @router.put("/open-signup")
    async def set_signup_enabled(body: SetOpenRegistrationRequest, request: Request):
        """Set open signup enabled state. Admin only."""
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        auth_manager.signup_enabled = body.enabled
        return {"ok": True,"signup_enabled": auth_manager.signup_enabled}

    @router.delete("/users")
    async def admin_delete_user(body: DeleteUserRequest, request: Request):
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")

        def _invalidate_api_token_cache():
            try:
                invalidator = getattr(request.app.state, "invalidate_token_cache", None)
                if invalidator:
                    invalidator()
            except Exception:
                pass

        try:
            ok = auth_manager.delete_user(body.username, user)
        except Exception:
            # delete_user can touch ApiToken rows before a later auth-store write
            # fails. Dirty the bearer cache anyway so a partial token purge does
            # not leave already-cached tokens authenticating until restart.
            _invalidate_api_token_cache()
            raise
        if not ok:
            raise HTTPException(400, "Cannot delete user")
        # delete_user removes the user's ApiToken rows, but the bearer-auth
        # middleware serves from an in-memory prefix->token cache that only
        # rebuilds when flagged dirty. Without this, a deleted user's already
        # cached token keeps authenticating until some other token op or a
        # restart clears the cache. Mirror what the token routes do.
        _invalidate_api_token_cache()
        return {"ok": True}

    # ---- Feature visibility (admin-managed) ----

    @router.get("/features")
    async def get_features():
        """Public: returns which UI features are enabled."""
        return _load_features()

    @router.post("/features")
    async def set_features(request: Request):
        """Admin only: update feature toggles."""
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        body = await request.json()
        current = _load_features()
        for key in current:
            if key in body and isinstance(body[key], bool):
                current[key] = body[key]
        _save_features(current)
        return current

    # ---- App settings (admin-managed) ----

    @router.get("/settings")
    async def get_settings(request: Request):
        """Returns app settings. Admins get the full set; non-admins get
        a scrubbed copy with secret keys blanked. The frontend uses this
        for keybinds + TTS prefs, so it stays callable without admin."""
        user = _get_current_user(request)
        settings = without_retired_settings(_load_settings())
        # AUTH_ENABLED=false is the documented single-user mode: there is no
        # admin to be, so the one user gets the full set (same rule as
        # core.middleware.require_admin and the memory-engine routes).
        # Credentials are write-only even for admins: the server is the only
        # consumer of a stored key, so the form gets a mask with the last four
        # characters and POST swaps a mask sent back for the stored value.
        if (user and auth_manager.is_admin(user)) or _auth_disabled():
            return mask_secrets(settings)
        if not user:
            settings.pop("quick_question_request", None)
        return scrub_settings(settings)

    @router.post("/settings")
    async def set_settings(request: Request):
        """Update app settings as admin, or the quick question keys via the local MCP."""
        user = _get_current_user(request)
        from core.middleware import is_agent_channel
        from src.settings import SettingsError, update_settings

        agent_channel = is_agent_channel(request)
        admin = _auth_disabled() or (user and auth_manager.is_admin(user))
        local_agent = agent_channel and request.client and request.client.host in {"127.0.0.1", "::1"}
        if not admin and not local_agent:
            raise HTTPException(403, "Admin only")
        body = await request.json()
        quick_keys = {"quick_question_enabled", "quick_question_hotkey", "quick_question_request"}
        if isinstance(body, dict) and body and body.keys() <= quick_keys:
            try:
                settings = update_settings(body)["settings"]
            except SettingsError as exc:
                raise HTTPException(400, str(exc)) from exc
            if not admin:
                return {key: settings[key] for key in quick_keys}
            return mask_secrets(without_retired_settings(settings))
        if not admin:
            raise HTTPException(403, "Admin only")
        current = _load_settings()
        # The daily paid spend cap is a person's decision: the model's own
        # tool layer (internal token) may neither raise nor switch it off.
        if agent_channel:
            from src.spend_cap import PROTECTED_SETTINGS as _cap_keys
            for _cap_key in _cap_keys:
                if _cap_key in body and body[_cap_key] != current.get(_cap_key, DEFAULT_SETTINGS.get(_cap_key)):
                    raise HTTPException(403, "The daily paid spend cap can only be changed by a person, not by a tool call")
            from src.settings import HUMAN_ONLY_SETTINGS as _human_only
            for _human_key in _human_only:
                if _human_key in body and body[_human_key] != current.get(_human_key, DEFAULT_SETTINGS.get(_human_key)):
                    raise HTTPException(403, "Settings that send private data to another app can only be changed by a person, not by a tool call")
        if "tool_approval_mode" in body and body["tool_approval_mode"] not in ("ask", "auto", "full"):
            raise HTTPException(400, "tool_approval_mode must be ask, auto or full")
        if "tts_api_format" in body and body["tts_api_format"] not in TTS_API_FORMATS:
            raise HTTPException(400, "tts_api_format must be mp3 or wav")
        # Per-key validation for numeric settings: coerce to int and clamp to a
        # sane range so a bad value can't disable the agent or let it run away.
        _INT_RANGES = {
            "agent_max_rounds": (1, 200),
            "agent_max_tool_calls": (0, 1000),  # 0 = unlimited
            # 0 = do not send (see src/llm_core._apply_local_generation_stability
            # and _model_load_defaults, which treat 0/empty as "no floor").
            "local_top_k_default": (0, 200),
            # Job D: token budgets for the skill index (level 0) and the
            # procedure body (level 1) — src/skills_runtime/disclosure.py.
            "skill_list_budget_tokens": (50, 4000),
            "skill_body_budget_tokens": (100, 16000),
            "memory_block_max_chars": (200, 50000),
        }
        # Sampler floors for local endpoints (src/settings.py): 0 means "do not
        # send" for each, so the lower bound stays 0 rather than the field's
        # usual minimum.
        _FLOAT_RANGES = {
            "local_temperature_default": (0.0, 2.0),
            "local_top_p_default": (0.0, 1.0),
            "local_repeat_penalty_default": (0.5, 2.0),
            "local_min_p_default": (0.0, 1.0),
        }
        for key in DEFAULT_SETTINGS:
            if key in RETIRED_SETTING_KEYS:
                continue
            if key not in body:
                continue
            val = body[key]
            if key in _INT_RANGES:
                lo, hi = _INT_RANGES[key]
                try:
                    val = int(val)
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{key} must be an integer")
                val = max(lo, min(val, hi))
            elif key in _FLOAT_RANGES:
                lo, hi = _FLOAT_RANGES[key]
                try:
                    val = float(val)
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{key} must be a number")
                val = max(lo, min(val, hi))
            else:
                # Agent / browser / desktop keys carry a declared type and
                # bounds (src/agent_settings_schema.py): a "true" string lands
                # as a bool, "12" as an int, out-of-range numbers are clamped
                # and an unknown select value is refused. Other keys pass through.
                try:
                    val = coerce_setting_value(key, val)
                except ValueError as exc:
                    raise HTTPException(400, f"{key} {exc}")
            current[key] = restore_masked(key, val, current.get(key))
            if key in _ENCRYPTED_SETTINGS and isinstance(current[key], str) and current[key]:
                current[key] = _encrypt_setting(current[key])
        _save_settings(current)
        if any(str(k).startswith("telegram_") for k in body):
            # The chat bridge follows its settings without a restart.
            try:
                from src.chat_bridges import apply_settings as _apply_chat_bridge
                await _apply_chat_bridge()
            except Exception as exc:  # noqa: BLE001 - saving the settings must not fail on this
                logger.warning("chat bridge settings not applied: %s", exc)
        if any(str(k).startswith("xchat_") for k in body):
            try:
                from src.chat_bridges.xchat_bridge import apply_settings as _apply_xchat
                await _apply_xchat()
            except Exception as exc:  # noqa: BLE001
                logger.warning("X chat bridge settings not applied: %s", exc)
        if "browser_devtools_mcp" in body:
            # Starts/stops the optional DevTools MCP server the same way a
            # browser_* change reaches the always-on builtin_browser (lazily,
            # on its next tool call) reaches it — except this server does not
            # exist at all while off, so a toggle needs an explicit kick
            # rather than waiting for a tool call that can never happen.
            _spawn_devtools_mcp_restart()
        return mask_secrets(without_retired_settings(current))

    # ---- Integrations CRUD ----

    # Run migration on startup
    migrate_from_settings()

    @router.get("/integrations")
    async def list_integrations_route(request: Request):
        """List all integrations (admin only, keys masked)."""
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        items = load_integrations()
        # Mask API keys for frontend display
        safe = [mask_integration_secret(item) for item in items]
        return {"integrations": safe}

    @router.get("/integrations/presets")
    async def list_presets():
        """List available integration presets."""
        return {"presets": {k: {kk: vv for kk, vv in v.items() if kk != "api_key"} for k, v in INTEGRATION_PRESETS.items()}}

    @router.post("/integrations")
    async def create_integration(request: Request):
        """Create a new integration (admin only)."""
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        body = await request.json()
        item = add_integration(body)
        return {"ok": True, "integration": mask_integration_secret(item)}

    @router.put("/integrations/{integration_id}")
    async def update_integration_route(integration_id: str, request: Request):
        """Update an existing integration (admin only)."""
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        body = await request.json()
        item = update_integration(integration_id, body)
        if not item:
            raise HTTPException(404, "Integration not found")
        return {"ok": True, "integration": mask_integration_secret(item)}

    @router.delete("/integrations/{integration_id}")
    async def delete_integration_route(integration_id: str, request: Request):
        """Delete an integration (admin only)."""
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        ok = delete_integration(integration_id)
        if not ok:
            raise HTTPException(404, "Integration not found")
        return {"ok": True}

    @router.post("/integrations/{integration_id}/test")
    async def test_integration_route(integration_id: str, request: Request):
        """Test connectivity to an integration (admin only)."""
        user = _get_current_user(request)
        if not user or not auth_manager.is_admin(user):
            raise HTTPException(403, "Admin only")
        integ = get_integration(integration_id)
        if not integ:
            raise HTTPException(404, "Integration not found")
        preset = (integ.get("preset") or integ.get("name", "")).lower()

        # ntfy is special: a GET / proves the server is reachable but
        # publishes nothing, so the user has no way to know whether
        # subscribers will actually receive notifications. Instead, do
        # the real thing — POST a one-line "connectivity test" message
        # to the topic the Reminders panel is configured to use. If the
        # subscriber app is wired up correctly, this is what the green
        # checkmark + a phone ping confirms together.
        if preset == "ntfy":
            import httpx
            from urllib.parse import urlparse
            # Strip any path/query the user accidentally pasted in the
            # base URL (e.g. `http://host:8091/odysseus`) — otherwise
            # the topic gets appended after the path and we publish to
            # `/odysseus/odysseus` (which ntfy 404s on). ntfy itself
            # only ever serves from the root.
            raw_base = (integ.get("base_url") or "").strip()
            parsed = urlparse(raw_base)
            base = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else raw_base.rstrip("/")
            settings = _load_settings()
            topic = (settings.get("reminder_ntfy_topic") or "reminders").strip() or "reminders"
            full_url = f"{base}/{topic}"
            api_key = integ.get("api_key", "")
            auth_type = (integ.get("auth_type") or "none").lower()
            headers = {
                "Title": "Faustus connectivity test",
                "Tags": "white_check_mark",
                "Priority": "default",
            }
            if api_key:
                if auth_type == "bearer":
                    headers["Authorization"] = f"Bearer {api_key}"
                elif auth_type == "header":
                    headers[integ.get("auth_header") or "Authorization"] = api_key
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    r = await client.post(
                        full_url,
                        content="Connectivity test from Faustus. If you see this on your phone, ntfy is wired up correctly.",
                        headers=headers,
                    )
                if r.is_success:
                    # Tell the user EXACTLY where it went and what to
                    # subscribe to on their phone, so they can match
                    # without guesswork. The doubled-topic / wrong-host
                    # mistakes are easier to spot when the actual URL
                    # is right there in the success line.
                    return {
                        "ok": True,
                        "message": (
                            f"Sent to {full_url} — on your ntfy app, "
                            f"subscribe to topic \"{topic}\" with server "
                            f"\"{base}\" (or paste the full URL: {full_url})."
                        ),
                    }
                return {"ok": False, "message": f"ntfy returned HTTP {r.status_code} from {full_url}: {r.text[:200]}"}
            except Exception as e:
                hint = ""
                if parsed.hostname not in ("127.0.0.1", "localhost"):
                    hint = " If this is Docker Compose ntfy, set NTFY_BIND to that host/Tailscale IP and NTFY_BASE_URL to the same server URL in .env, then recreate ntfy."
                return {"ok": False, "message": f"ntfy publish to {full_url} failed: {e}.{hint}"[:500]}

        if preset == "discord_webhook":
            import httpx
            webhook_url = (integ.get("base_url") or "").strip()
            if not webhook_url:
                return {"ok": False, "message": "No webhook URL set — paste the full Discord webhook URL into the Base URL field."}
            payload = {
                "embeds": [{
                    "title": "Faustus connectivity test",
                    "description": "If you see this, your Discord Webhook integration is wired up correctly.",
                    "color": 5793266,
                }]
            }
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    r = await client.post(webhook_url, json=payload)
                if r.is_success:
                    return {"ok": True, "message": "Test embed sent — check your Discord channel to confirm it arrived."}
                return {"ok": False, "message": f"Discord returned HTTP {r.status_code}: {r.text[:200]}"}
            except Exception as e:
                return {"ok": False, "message": f"Request failed: {e}"[:400]}

        # All other presets: GET against a known health endpoint.
        # Fall back to detecting from name if preset is missing.
        health_paths = {
            "calcom": "/v2/me",
            "apollo": "/api/v1/users/api_profile",
            "cloudflare": "/client/v4/user/tokens/verify",
            "plausible": "/api/v1/sites",
            "miniflux": "/v1/me",
            "gitea": "/api/v1/version",
            "linkding": "/api/tags/",
            "homeassistant": "/api/",
            "home assistant": "/api/",
        }
        path = health_paths.get(preset, "/")
        result = await execute_api_call(integration_id, "GET", path)
        if result.get("exit_code", 1) == 0:
            return {"ok": True, "message": "Connection successful"}
        return {"ok": False, "message": (result.get("error") or "Connection failed")[:300]}

    return router
