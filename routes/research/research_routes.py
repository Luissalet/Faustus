"""Research background task routes — /api/research/*."""

from datetime import timezone as _utc_timezone
import asyncio
import os
import json
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from urllib.parse import quote as _urlquote

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from core.middleware import INTERNAL_TOOL_USER, require_admin
from src.endpoint_resolver import resolve_endpoint
from src.auth_helpers import _auth_disabled, get_current_user
from src.owner_identity import REQUEST_SENTINEL_OWNERS
from src.constants import DEEP_RESEARCH_DIR
from src.research_handler import _bounded_int

_SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9-]{1,128}$")


def _validate_session_id(session_id: str) -> str:
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(400, "Invalid session ID format")
    return session_id


def _content_disposition(name: str) -> str:
    """An ``attachment`` header both halves of the world can read (RFC 6266).

    A bare, unquoted ``filename=`` truncates at the first space in every
    browser, and a non-Latin-1 byte makes Starlette raise outright — a research
    question is routinely "¿Es eficaz…?". So: a quoted ASCII fallback plus the
    percent-encoded ``filename*``.
    """
    safe = re.sub(r"[\x00-\x1f\x7f]", "", str(name or ""))   # header injection
    safe = re.sub(r'[\\/"]', "_", safe).strip().lstrip(".")[:180] or "export"
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", safe)[:128] or "export"
    return ('attachment; filename="%s"; filename*=UTF-8\'\'%s'
            % (ascii_fallback, _urlquote(safe, safe="")))


def _research_storage_root() -> Path:
    return Path(DEEP_RESEARCH_DIR).resolve()


def _find_research_path(session_id: str) -> Path | None:
    """Find a persisted research file without deriving its path from input."""
    expected_name = f"{_validate_session_id(session_id)}.json"
    root = _research_storage_root()
    for stored_path in root.glob("*.json"):
        if stored_path.name != expected_name:
            continue
        resolved = stored_path.resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            return None
        if not resolved.is_file():
            return None
        return resolved
    return None


def _require_research_path(session_id: str) -> Path:
    path = _find_research_path(session_id)
    if path is None:
        raise HTTPException(404, "Research not found")
    return path


def _owner_ok(stored, user) -> bool:
    """Whether ``user`` may see a report stored for ``stored``. Plain identity with login on; on an install
    without login (single-user mode) every owner bucket is the same person, so reports saved earlier as
    another account (e.g. the first admin) still show in the one local Library."""
    if (stored or "") == (user or ""):
        return True
    from src.owner_identity import owners_match
    return owners_match(stored, user)


def _find_owned_research_path(session_id: str, user: str) -> Path | None:
    path = _find_research_path(session_id)
    if path is None:
        return None
    try:
        owner = json.loads(path.read_text(encoding="utf-8")).get("owner")
    except Exception:
        return None
    if not _owner_ok(owner, user):
        return None
    return path


logger = logging.getLogger(__name__)

# Model-name substrings that are NOT chat/generation models — research must
# never pick these as its model. An OpenAI-style endpoint often lists
# `text-embedding-ada-002` etc. first in its model list, which is why research
# was failing with "Cannot reach model 'text-embedding-ada-002'".
_NON_CHAT_MODEL = (
    "text-embedding", "embedding", "tts-", "whisper", "dall-e",
    "moderation", "rerank", "reranker", "clip", "stable-diffusion",
)

_RESEARCH_IMAGE_BLOCKLIST = {
    "cdn.shopify.com/s/files/1/0179/4388/7926/files/icon.png",
}


def _is_research_icon_or_logo_url(url: str) -> bool:
    path = url.lower().split("?")[0]
    return any(token in path for token in (
        "/logo", "logo_", "-logo", "favicon", "apple-touch-icon",
        "sprite", "icon-", "_icon", "/icons/", "badge",
    ))


def _research_thumbnail(data: dict) -> str:
    """Pick the same first visible image the visual report uses as hero."""
    hidden = set(data.get("hidden_images") or [])
    seen = set()

    def usable(image: str) -> bool:
        image = str(image or "").strip()
        if not image or image in seen or image in hidden:
            return False
        if not image.startswith("https://"):
            return False
        if image.endswith((".svg", ".ico", ".gif")):
            return False
        if any(blocked in image for blocked in _RESEARCH_IMAGE_BLOCKLIST):
            return False
        if _is_research_icon_or_logo_url(image):
            return False
        return True

    for source in data.get("sources") or []:
        if not isinstance(source, dict):
            continue
        image = str(source.get("image") or source.get("og_image") or "").strip()
        if usable(image):
            seen.add(image)
            return image
    for finding in data.get("raw_findings") or data.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        image = str(finding.get("image") or finding.get("og_image") or "").strip()
        if usable(image):
            seen.add(image)
            return image
    return ""


def _first_chat_model(models) -> str:
    """First model that isn't an embedding/tts/etc. — falls back to models[0]."""
    for m in (models or []):
        if not any(p in str(m).lower() for p in _NON_CHAT_MODEL):
            return m
    return (models[0] if models else "")


def _resolve_research_endpoint(sess, owner: Optional[str] = None) -> tuple:
    """Return (endpoint_url, model, headers) for Deep Research, checking admin overrides."""
    owner = owner or getattr(sess, "owner", None) or None
    url, model, headers = resolve_endpoint(
        "research",
        fallback_url=sess.endpoint_url,
        fallback_model=sess.model,
        fallback_headers=sess.headers,
        owner=owner,
    )
    return url, model, headers


def _owned_enabled_endpoint(db, owner, endpoint_id=None):
    """An enabled ModelEndpoint VISIBLE to `owner` (their own rows + legacy
    null-owner "shared" rows), optionally narrowed to a specific endpoint_id;
    None if nothing visible matches.

    Owner-scoped on purpose. ModelEndpoint is per-user (core/database.py: non-null
    owner = private, "the model picker only shows the endpoint to that user") and
    holds a decrypted `api_key`. /api/research/start feeds the resolved row's
    api_key + base_url into research_handler.start_research(llm_endpoint=,
    llm_headers=), so an UNSCOPED lookup — by the caller-supplied endpoint_id, or
    via the bare first-enabled fallback — would let a research-privileged user
    spend ANOTHER user's API key/quota and reach whatever internal base_url they
    configured. Mirrors webhook_routes._first_enabled_endpoint and
    session_routes._owned_endpoint. A null/empty owner is a no-op (single-user /
    legacy mode).
    """
    from src.database import ModelEndpoint
    from src.auth_helpers import owner_filter
    q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)  # noqa: E712
    if endpoint_id:
        q = q.filter(ModelEndpoint.id == endpoint_id)
    return owner_filter(q, ModelEndpoint, owner).first()


def _resolve_endpoint_runtime(ep, owner=None, model: Optional[str] = None):
    """Resolve a ModelEndpoint row into (chat_url, model, headers).

    Mirrors endpoint_resolver.resolve_endpoint's provider-auth handling for
    panel-selected research endpoints. ChatGPT Subscription endpoints keep
    OAuth tokens in ProviderAuthSession, so ep.api_key is intentionally empty.
    """
    from src.endpoint_resolver import (
        build_chat_url,
        build_headers,
        resolve_endpoint_runtime as resolve_model_endpoint_runtime,
    )

    try:
        base, api_key = resolve_model_endpoint_runtime(ep, owner=owner)
    except Exception as e:
        logger.warning("Could not resolve endpoint credentials for research: %s", e)
        return None

    ep_model = (model or "").strip()
    if not ep_model:
        try:
            models = json.loads(ep.cached_models) if ep.cached_models else []
            if models:
                ep_model = _first_chat_model(models)
        except Exception:
            pass
    if not ep_model:
        return None
    return build_chat_url(base), ep_model, build_headers(api_key, base)


def setup_research_routes(research_handler, session_manager=None) -> APIRouter:
    router = APIRouter(tags=["research"])

    def _require_user(request: Request) -> str:
        """All research endpoints require an authenticated user. Research
        data isn't owner-scoped in the on-disk JSON yet, so we at least
        block anonymous access. Multi-tenant deploys should additionally
        verify the session belongs to this user."""
        user = get_current_user(request)
        if user == INTERNAL_TOOL_USER:
            tool_owner = (request.headers.get("X-Odysseus-Owner") or "").strip()
            if tool_owner and tool_owner not in REQUEST_SENTINEL_OWNERS:
                return tool_owner
        if user:
            return user
        if _auth_disabled():
            return ""
        # No user and auth on: one legitimate case remains — LOCALHOST_BYPASS
        # =true with a loopback caller, the dev bypass the middleware honoured
        # a moment ago (mirrors src.auth_helpers.require_user). 401-ing it
        # here sent the SPA to /login from `/api/research/active` on every
        # page load, so the bypass did not work at all in the browser.
        client = getattr(request, "client", None)
        host = (getattr(client, "host", "") or "") if client else ""
        if host in ("127.0.0.1", "::1", "localhost") and os.getenv("LOCALHOST_BYPASS", "false").lower() == "true":
            return ""
        raise HTTPException(401, "Not authenticated")

    def _owns_in_memory(session_id: str, user: str) -> bool:
        """Ownership check for an in-flight (in-memory) research task.
        Falls back to the on-disk JSON if the task has already finished."""
        entry = research_handler._active_tasks.get(session_id)
        if entry is not None:
            return entry.get("owner", "") == user
        # Task no longer in memory — check the persisted JSON.
        try:
            return _find_owned_research_path(session_id, user) is not None
        except HTTPException:
            return False

    def _require_owned_or_active_research_path(session_id: str, user: str) -> Path | None:
        """Validate ownership once and return the completed on-disk path.

        Active running research has no completed disk path yet. Completed
        tasks can remain in _active_tasks after persistence, so prefer their
        owned disk path when available. Completed disk lookups still reuse the
        path after the ownership gate.
        """
        entry = research_handler._active_tasks.get(session_id)
        if entry is not None:
            if entry.get("owner", "") != user:
                raise HTTPException(404, "No research found for this session")
            if entry.get("status") != "running":
                path = _find_owned_research_path(session_id, user)
                if path is not None:
                    return path
            return None

        path = _find_owned_research_path(session_id, user)
        if path is None:
            raise HTTPException(404, "No research found for this session")
        return path

    @router.get("/api/research/active")
    async def research_active(request: Request):
        """List all currently active (running) research tasks."""
        user = _require_user(request)
        active = []
        for sid, entry in research_handler._active_tasks.items():
            # SECURITY: only show this user's running tasks.
            if entry.get("owner", "") != user:
                continue
            if entry.get("status") == "running":
                active.append({
                    "session_id": sid,
                    "query": entry.get("query", ""),
                    "status": "running",
                    "progress": entry.get("progress", {}),
                    "started_at": entry.get("started_at", 0),
                    "category": entry.get("category"),
                })
        # Runs a restart killed: the screen shows them as failed cards with
        # a Retry, then dismisses them (see research_handler.list_interrupted).
        try:
            active.extend(research_handler.list_interrupted(user))
        except Exception:
            logger.debug("list_interrupted failed", exc_info=True)
        return {"active": active}

    @router.post("/api/research/{session_id}/dismiss")
    async def research_dismiss(session_id: str, request: Request):
        """Forget an interrupted run (marker only; never a saved report)."""
        user = _require_user(request)
        _validate_session_id(session_id)
        return {"ok": bool(research_handler.dismiss_interrupted(session_id, user))}

    @router.get("/api/research/status/{session_id}")
    async def research_status(session_id: str, request: Request):
        user = _require_user(request)
        _validate_session_id(session_id)
        if not _owns_in_memory(session_id, user):
            raise HTTPException(404, "No research found for this session")
        status = research_handler.get_status(session_id)
        if status is None:
            raise HTTPException(404, "No research found for this session")
        return status

    @router.post("/api/research/cancel/{session_id}")
    async def research_cancel(session_id: str, request: Request):
        user = _require_user(request)
        _validate_session_id(session_id)
        if not _owns_in_memory(session_id, user):
            raise HTTPException(404, "No research found for this session")
        cancelled = research_handler.cancel_research(session_id)
        return {"cancelled": cancelled}

    @router.post("/api/research/result/{session_id}")
    async def research_result(session_id: str, request: Request):
        user = _require_user(request)
        _validate_session_id(session_id)
        if not _owns_in_memory(session_id, user):
            raise HTTPException(404, "No research result available")
        result = research_handler.get_result(session_id)
        if result is None:
            raise HTTPException(404, "No research result available")
        sources = research_handler.get_sources(session_id) or []
        raw_findings = research_handler.get_raw_findings(session_id) or []
        # Read before clear_result() drops the in-memory entry.
        entry = research_handler._active_tasks.get(session_id) or {}
        saved_path = _find_owned_research_path(session_id, user)
        saved = json.loads(saved_path.read_text(encoding="utf-8")) if saved_path else {}
        out = {"result": result, "sources": sources, "raw_findings": raw_findings,
               "connected_progress": entry.get("connected_progress") or saved.get("connected_progress")}
        if isinstance(entry.get("stats"), dict):
            out["stats"] = entry["stats"]
        _add_blind_review(out, research_handler.get_blind_review(session_id))
        if entry.get("resumed_from"):
            out["resumed_from"] = entry["resumed_from"]
            out["resumed_kept"] = entry.get("resumed_kept")
        research_handler.clear_result(session_id)
        return out

    def _add_blind_review(out: dict, review: object) -> None:
        """§144's blind review travels with the result it judged. Only when
        the run produced one (a dict, success or recorded failure): its
        absence means the review never ran, which the report view says as
        such, so nothing is invented here."""
        if isinstance(review, dict):
            out["blind_review"] = review

    def _assert_owns_research(session_id: str, user: str) -> None:
        """404-not-403 ownership gate for a research session's on-disk JSON.
        Use BEFORE returning any data or mutating the file."""
        path = _require_research_path(session_id)
        try:
            owner = json.loads(path.read_text(encoding="utf-8")).get("owner")
        except Exception:
            raise HTTPException(404, "Research not found")
        if not _owner_ok(owner, user):
            raise HTTPException(404, "Research not found")

    @router.get("/api/research/report/{session_id}")
    async def research_report(session_id: str, request: Request):
        """Serve the visual HTML report for a completed research session."""
        user = _require_user(request)
        _validate_session_id(session_id)
        _assert_owns_research(session_id, user)
        logger.info(f"Visual report requested for session {session_id}")
        try:
            html_content = research_handler.get_report_html(session_id)
        except Exception as e:
            logger.error(f"Visual report generation error: {e}", exc_info=True)
            raise HTTPException(500, f"Report generation failed: {e}")
        if html_content is None:
            logger.warning(f"No report data found for session {session_id}")
            raise HTTPException(404, "No visual report available for this session")
        return HTMLResponse(content=html_content)

    class HideImageRequest(BaseModel):
        url: str

    @router.post("/api/research/{session_id}/hide-image")
    async def research_hide_image(session_id: str, body: HideImageRequest, request: Request):
        """Mark an image URL as hidden for this research's visual report.
        Persisted to the research JSON so subsequent /report renders skip it."""
        user = _require_user(request)
        _validate_session_id(session_id)
        _assert_owns_research(session_id, user)
        ok = research_handler.hide_image(session_id, body.url)
        if not ok:
            raise HTTPException(404, "Research not found")
        return {"ok": True}

    @router.post("/api/research/{session_id}/unhide-images")
    async def research_unhide_images(session_id: str, request: Request):
        """Clear the hidden-images list for a research session."""
        user = _require_user(request)
        _validate_session_id(session_id)
        _assert_owns_research(session_id, user)
        ok = research_handler.unhide_all_images(session_id)
        if not ok:
            raise HTTPException(404, "Research not found")
        return {"ok": True}

    # ── Podcast (src/research_podcast.py) ──────────────────────────────────
    # A finished report as a two-voice podcast: POST starts the background
    # job (409 while one runs), GET reports progress / script / links, and
    # /audio streams the finished file — all behind the same owner gate.

    @router.post("/api/research/{session_id}/podcast")
    async def research_podcast_start(session_id: str, request: Request):
        from src import research_podcast
        user = _require_user(request)
        _validate_session_id(session_id)
        _assert_owns_research(session_id, user)
        path = _require_research_path(session_id)
        # Optional JSON body: this request's voices and length (the pickers
        # on the Research screen); an empty or missing body keeps the
        # settings / automatic pick.
        opts: dict = {}
        try:
            body_fn = getattr(request, "body", None)
            raw = await body_fn() if callable(body_fn) else b""
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    opts = parsed
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, "The podcast options must be a JSON object.")
        voice_a = str(opts.get("voice_a") or "").strip()[:120] or None
        voice_b = str(opts.get("voice_b") or "").strip()[:120] or None
        minutes = opts.get("minutes")
        try:
            return await research_podcast.start_podcast(session_id, path, user, voice_a=voice_a,
                                                        voice_b=voice_b, minutes=minutes)
        except research_podcast.PodcastBusy as e:
            raise HTTPException(409, str(e))
        except research_podcast.PodcastError as e:
            raise HTTPException(400, str(e))

    @router.get("/api/research/{session_id}/podcast")
    async def research_podcast_status(session_id: str, request: Request):
        from src import research_podcast
        user = _require_user(request)
        _validate_session_id(session_id)
        _assert_owns_research(session_id, user)
        path = _require_research_path(session_id)
        return await asyncio.to_thread(research_podcast.status_payload, session_id, path)

    @router.get("/api/research/{session_id}/podcast/audio")
    async def research_podcast_audio(session_id: str, request: Request, download: int = Query(0)):
        from fastapi.responses import FileResponse
        from src import research_podcast
        user = _require_user(request)
        _validate_session_id(session_id)
        _assert_owns_research(session_id, user)
        path = _require_research_path(session_id)
        block = research_podcast.read_research(path).get("podcast") or {}
        if not isinstance(block, dict) or block.get("status") != "done":
            raise HTTPException(404, "No podcast for this research")
        found = await asyncio.to_thread(research_podcast.audio_file, block)
        if found is None:
            raise HTTPException(404, "Podcast audio unavailable")
        filename, media_type, label = found
        return FileResponse(
            filename, media_type=media_type, filename=label,
            content_disposition_type="attachment" if download else "inline",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
        )

    @router.get("/api/research/library")
    async def research_library(
        request: Request,
        search: Optional[str] = Query(None),
        sort: str = Query("recent"),
        limit: int = Query(50),
        archived: bool = Query(False),
    ):
        user = _require_user(request)
        """List all completed research for the Library panel."""
        data_dir = Path(DEEP_RESEARCH_DIR)
        items = []
        for p in data_dir.glob("*.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                # SECURITY: only show research belonging to this user. Legacy
                # JSONs without an `owner` field are hidden — auth was the only
                # gate before, so every user saw every other user's reports.
                if not _owner_ok(d.get("owner"), user):
                    continue
                # Archived view shows ONLY archived reports; default hides them.
                if bool(d.get("archived")) != archived:
                    continue
                # A marker (a run that started, failed or was interrupted
                # without a report) is not a library entry.
                if d.get("marker") and not d.get("result"):
                    continue
                query = d.get("query", "")
                if search and search.lower() not in query.lower():
                    continue
                sources = d.get("sources", [])
                items.append({
                    "id": p.stem,
                    "query": query,
                    "category": d.get("category") or "",
                    "source_count": len(sources),
                    "status": d.get("status", "done"),
                    "duration": d.get("stats", {}).get("Duration", ""),
                    "rounds": d.get("stats", {}).get("Rounds", ""),
                    "started_at": d.get("started_at", 0),
                    "completed_at": d.get("completed_at", 0),
                    "archived": bool(d.get("archived")),
                    "thumbnail": _research_thumbnail(d),
                })
            except Exception:
                continue

        # Sort
        if sort == "recent":
            items.sort(key=lambda x: x["completed_at"] or 0, reverse=True)
        elif sort == "oldest":
            items.sort(key=lambda x: x["completed_at"] or 0)
        elif sort == "most-messages":
            items.sort(key=lambda x: x["source_count"], reverse=True)
        elif sort == "alpha":
            items.sort(key=lambda x: x["query"].lower())

        return {"research": items[:limit], "total": len(items)}

    @router.get("/api/research/detail/{session_id}")
    async def research_detail(session_id: str, request: Request):
        """Return the full JSON for a single research result — sources,
        summary, stats — used by the Library preview panel."""
        user = _require_user(request)
        _validate_session_id(session_id)
        path = _require_research_path(session_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise HTTPException(500, f"Failed to read research: {e}")
        # SECURITY: 404 (not 403) so we don't leak that the report exists.
        if not _owner_ok(data.get("owner"), user):
            raise HTTPException(404, "Research not found")
        # Reports saved before the source classification get their kind/official marks here, by host.
        from src.source_authority import stamp_missing
        stamp_missing(data.get("sources"))
        return data

    @router.get("/api/research/export-formats")
    async def research_export_formats(request: Request):
        """Which export formats this server can actually produce.

        The binary ones need optional packages. Asking first lets the panel
        grey out a format instead of offering a download that comes back 415.
        """
        _require_user(request)
        from src.report_export import available_formats
        return {"formats": available_formats()}

    @router.get("/api/research/export/{session_id}")
    async def research_export(session_id: str, request: Request,
                              format: str = Query("md")):
        """Download a finished report as a document (md / docx / pdf / …).

        Same ownership gate as `research_detail`: a report is private, and a
        403 would confirm that someone else's exists.
        """
        from src.chat_export_model import ExportUnavailable
        from src.report_export import REPORT_FORMATS, render_report

        user = _require_user(request)
        _validate_session_id(session_id)
        _assert_owns_research(session_id, user)
        path = _require_research_path(session_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise HTTPException(500, f"Failed to read research: {e}")

        try:
            result = render_report(data, format)
        except ValueError:
            raise HTTPException(
                400,
                "Unsupported export format '%s'. Valid formats: %s"
                % (format, ", ".join(REPORT_FORMATS)),
            )
        except ExportUnavailable as e:
            # A missing optional package is not a server fault, and the message
            # names the package to install — 415 with it verbatim, not a 500
            # the user can do nothing with.
            raise HTTPException(415, str(e))
        except HTTPException:
            raise
        except Exception as e:
            logger.exception("Export of research %s as %s failed", session_id, format)
            raise HTTPException(500, f"Could not export this report as {format}: {e}")

        return Response(
            content=result.content,
            media_type=result.media_type or "application/octet-stream",
            headers={"Content-Disposition": _content_disposition(result.filename)},
        )

    @router.post("/api/research/{session_id}/archive")
    async def research_archive(session_id: str, request: Request, archived: bool = Query(True)):
        """Soft-archive / restore a research report (sets `archived` in its JSON)."""
        user = _require_user(request)
        _validate_session_id(session_id)
        path = _require_research_path(session_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not _owner_ok(data.get("owner"), user):
                raise HTTPException(404, "Research not found")
            data["archived"] = bool(archived)
            path.write_text(json.dumps(data), encoding="utf-8")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(500, f"Failed to update research: {e}")
        return {"ok": True, "id": session_id, "archived": bool(archived)}

    @router.delete("/api/research/{session_id}")
    async def research_delete(session_id: str, request: Request):
        """Delete a research result from disk."""
        user = _require_user(request)
        _validate_session_id(session_id)
        json_path = _find_research_path(session_id)
        deleted = False
        if json_path is not None:
            # SECURITY: verify ownership before letting the caller delete it.
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
                if not _owner_ok(data.get("owner"), user):
                    raise HTTPException(404, "Research not found")
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(404, "Research not found")
            json_path.unlink()
            deleted = True
        return {"deleted": deleted}

    # ------------------------------------------------------------------
    # Panel endpoints — launch research without a chat session
    # ------------------------------------------------------------------

    class ResearchStartRequest(BaseModel):
        query: str
        # max_rounds=0 means "Auto" — let the AI decide when to stop, capped at 20.
        max_rounds: int = Field(default=0, ge=0, le=20)
        search_provider: Optional[str] = None
        endpoint_id: Optional[str] = None
        model: Optional[str] = None
        # Seconds the rounds may take before the report is written. None →
        # the handler sizes it for the endpoint: the old fixed 300 s gave a
        # local 27B one round (each takes 4-5 min) and a report from nothing.
        max_time: Optional[int] = Field(default=None, ge=60, le=7200)
        extraction_timeout: Optional[int] = Field(default=None, ge=15, le=3600)
        extraction_concurrency: Optional[int] = Field(default=None, ge=1, le=12)
        category: Optional[str] = None
        # How hard the model thinks: auto | off | low | medium | high | max
        # (src/mode_effort.py). auto = the owner's research level, "max" by
        # default: each provider's strongest setting.
        effort: Optional[str] = Field(default=None, max_length=12)
        data_scope: str = Field(default="web", pattern="^(web|connected)$")
        source_ids: List[str] = Field(default_factory=list)
        source_filters: dict = Field(default_factory=dict)
        clarification: str = ""

    @router.get("/api/research/connected-sources")
    async def connected_sources(request: Request):
        user = _require_user(request)
        from src.connected_research import source_catalog
        return {"sources": source_catalog(user)}

    @router.get("/api/research/project-source")
    async def project_source(request: Request, project_id: str, link_id: str, path: str = "", line: int = Query(1, ge=1), chunk: Optional[int] = Query(None, ge=0)):
        from src.connected_research import read_project_source
        user = _require_user(request)
        try:
            content = await asyncio.to_thread(read_project_source, user, project_id, link_id, path, line, chunk)
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "Project source not found")
        return Response(content, media_type="text/plain")

    @router.post("/api/research/connected-plan")
    async def connected_plan(body: ResearchStartRequest, request: Request):
        user = _require_user(request)
        from src.connected_research import prepare_brief
        if body.endpoint_id:
            from core.database import SessionLocal
            db = SessionLocal()
            try:
                ep = _owned_enabled_endpoint(db, user, body.endpoint_id)
                resolved = _resolve_endpoint_runtime(ep, owner=user, model=body.model) if ep else None
                if not resolved:
                    raise HTTPException(404, "Endpoint not found or disabled")
                endpoint, model, headers = resolved
            finally:
                db.close()
        else:
            endpoint, model, headers = _resolve_default_endpoint(user, body.model)
        return await prepare_brief(body.query, endpoint=endpoint, model=model, headers=headers,
                                   owner=user, source_ids=body.source_ids,
                                   source_filters=body.source_filters, clarification=body.clarification)

    @router.post("/api/research/start")
    async def research_start(body: ResearchStartRequest, request: Request):
        """Launch a research job from the dedicated panel."""
        from src.auth_helpers import require_privilege
        user = require_privilege(request, "can_use_research")
        if user == INTERNAL_TOOL_USER:
            tool_owner = (request.headers.get("X-Odysseus-Owner") or "").strip()
            if tool_owner and tool_owner not in REQUEST_SENTINEL_OWNERS:
                auth_mgr = getattr(request.app.state, "auth_manager", None)
                if auth_mgr is not None and getattr(auth_mgr, "is_configured", False):
                    try:
                        privs = auth_mgr.get_privileges(tool_owner) or {}
                        if not privs.get("can_use_research", True):
                            raise HTTPException(403, f"Your account is not allowed to can use research.")
                    except HTTPException:
                        raise
                    except Exception:
                        pass
                user = tool_owner
        session_id = f"rp-{uuid.uuid4().hex[:12]}"

        if body.endpoint_id:
            from src.database import SessionLocal
            db = SessionLocal()
            try:
                # Owner-scoped: never resolve another user's private endpoint
                # (and its decrypted api_key / internal base_url). A scoped miss
                # reads as 404 so the endpoint's existence isn't revealed.
                ep = _owned_enabled_endpoint(db, user, body.endpoint_id)
                if not ep:
                    raise HTTPException(404, "Endpoint not found or disabled")
                resolved = _resolve_endpoint_runtime(ep, owner=user, model=body.model)
                if not resolved:
                    raise HTTPException(400, "Endpoint is not configured with a usable model.")
                ep_url, ep_model, ep_headers = resolved
            finally:
                db.close()
        else:
            ep_url, ep_model, ep_headers = resolve_endpoint("research", owner=user)
            if not ep_url:
                ep_url, ep_model, ep_headers = resolve_endpoint("utility", owner=user)
            # When neither research nor utility is configured, use the user's
            # configured DEFAULT model (default_endpoint_id/default_model) rather
            # than arbitrarily grabbing the first enabled endpoint's first model
            # (which surfaced gpt-3.5). "Default" should mean the default model.
            if not ep_url:
                ep_url, ep_model, ep_headers = resolve_endpoint("default", owner=user)
            if not ep_url:
                ep_url, ep_model, ep_headers = resolve_endpoint("chat", owner=user)
            if not ep_url:
                from src.database import SessionLocal
                db = SessionLocal()
                try:
                    # Owner-scoped first-enabled fallback: the caller's own rows
                    # + legacy null-owner shared rows only — never borrow another
                    # user's private endpoint/api_key. Same fix as the
                    # /api/v1/chat fallback (webhook_routes._first_enabled_endpoint).
                    ep = _owned_enabled_endpoint(db, user)
                    if ep:
                        resolved = _resolve_endpoint_runtime(ep, owner=user)
                        if resolved:
                            ep_url, ep_model, ep_headers = resolved
                finally:
                    db.close()
            if not ep_url:
                raise HTTPException(400, "No endpoints configured. Add one in Settings first.")
            if body.model:
                ep_model = body.model

        # max_rounds=0 → "Auto", let AI decide; pass 20 as the safety cap.
        effective_max_rounds = body.max_rounds if body.max_rounds > 0 else 20
        connected_options = None
        if body.data_scope == "connected":
            from src.connected_research import source_catalog
            catalog = source_catalog(user)
            available = {s["id"] for s in catalog}
            selected = body.source_ids or [s["id"] for s in catalog]
            if set(selected) - available:
                raise HTTPException(400, "Selected sources are unavailable. Refresh the source list.")
            from src.settings import get_setting
            connected_options = {"source_ids": selected, "source_filters": body.source_filters,
                                 "clarification": body.clarification,
                                 "source_base": get_setting("app_public_url") or str(request.base_url)}
        research_handler.start_research(
            session_id=session_id,
            query=body.query,
            llm_endpoint=ep_url,
            llm_model=ep_model,
            max_time=body.max_time,
            llm_headers=ep_headers,
            max_rounds=effective_max_rounds,
            search_provider=body.search_provider or None,
            category=body.category or None,
            extraction_timeout=body.extraction_timeout,
            extraction_concurrency=body.extraction_concurrency,
            owner=user,
            effort=body.effort,
            connected_options=connected_options,
        )
        return {"session_id": session_id, "status": "running", "query": body.query}

    def _resolve_default_endpoint(user: str, model: Optional[str] = None) -> tuple:
        """The same endpoint-selection waterfall as /api/research/start's
        no-`endpoint_id` branch (research → utility → default → chat → the
        caller's own first enabled endpoint), factored out for /resume so a
        resumed run picks a model the same way a fresh one would."""
        ep_url, ep_model, ep_headers = resolve_endpoint("research", owner=user)
        if not ep_url:
            ep_url, ep_model, ep_headers = resolve_endpoint("utility", owner=user)
        if not ep_url:
            ep_url, ep_model, ep_headers = resolve_endpoint("default", owner=user)
        if not ep_url:
            ep_url, ep_model, ep_headers = resolve_endpoint("chat", owner=user)
        if not ep_url:
            from src.database import SessionLocal
            db = SessionLocal()
            try:
                ep = _owned_enabled_endpoint(db, user)
                if ep:
                    resolved = _resolve_endpoint_runtime(ep, owner=user)
                    if resolved:
                        ep_url, ep_model, ep_headers = resolved
            finally:
                db.close()
        if not ep_url:
            raise HTTPException(400, "No endpoints configured. Add one in Settings first.")
        if model:
            ep_model = model
        return ep_url, ep_model, ep_headers

    @router.post("/api/research/{session_id}/resume")
    async def research_resume(session_id: str, request: Request):
        """Resume an interrupted run from its last confirmed checkpoint.

        Starts a NEW session (same convention as Retry: a fresh session_id,
        never a second writer for the old one) seeded with the checkpoint's
        findings, sources, excluded queries and already-written report parts,
        and with `max_rounds` reduced by the rounds already done — so the
        resumed run does not repeat work the interrupted one already paid
        for. 409 when the marker carries no checkpoint (nothing confirmed
        was saved yet); the screen then offers only Retry-from-scratch.

        The actual resuming (reading the checkpoint, trimming max_rounds,
        seeding the new run) is `ResearchHandler.resume_interrupted` —
        TASK-02/RES-05's capability lives on the handler, alongside
        `recover_interrupted`/`list_interrupted`/`dismiss_interrupted`; this
        route is just the HTTP shell around it (auth, endpoint resolution,
        status codes).
        """
        user = _require_user(request)
        _validate_session_id(session_id)

        from src.research_handler import ResearchHandler
        try:
            return research_handler.resume_interrupted(
                session_id, user,
                resolve_endpoint=lambda model: _resolve_default_endpoint(user, model=model),
            )
        except FileNotFoundError:
            # SECURITY: 404 (not 403) so ownership isn't revealed by the status code.
            raise HTTPException(404, "Research not found")
        except ResearchHandler.NoCheckpointError:
            raise HTTPException(409, "No checkpoint to resume from yet — retry from scratch instead")

    class ResearchRefreshRequest(BaseModel):
        # Days before a cited source is treated as stale (default 7).
        max_age_days: int = Field(default=7, ge=1, le=365)
        # Redo every section even when the ledger says they are still fresh.
        force: bool = False
        max_rounds: Optional[int] = Field(default=None, ge=1, le=20)
        effort: Optional[str] = Field(default=None, max_length=12)
        # Optional map url → {content_hash, changed, unreachable, fetched_at}
        # so a caller that already re-checked pages can drive the plan.
        url_status: Optional[dict] = None

    @router.get("/api/research/source-authority")
    async def research_source_authority(request: Request, url: List[str] = Query(..., max_length=100)):
        """What kind of site each URL is and whether it is an official one (government, university,
        intergovernmental, a vendor's docs./developer. subdomain). Host-only, no network access; `official`
        is True only on a strong signal. Same data the Research source list shows (src/source_authority.py)."""
        _require_user(request)
        from src.source_authority import annotate, summarise
        items = annotate(url)
        return {"sources": [{"url": i["url"], "source_type": i["source_type"], "official": i["official"]} for i in items],
                "summary": summarise(url)}

    @router.get("/api/research/{session_id}/incremental")
    async def research_incremental_plan(
        session_id: str,
        request: Request,
        max_age_days: int = Query(7, ge=1, le=365),
    ):
        """Which sections of a finished report are stale and would be redone.

        Pure planning — no model call, no new session. Pair with
        POST /api/research/{id}/refresh to start the incremental run.
        """
        user = _require_user(request)
        _validate_session_id(session_id)
        try:
            return research_handler.plan_incremental_refresh(
                session_id, user, max_age_days=max_age_days,
            )
        except FileNotFoundError:
            raise HTTPException(404, "Research not found")

    @router.post("/api/research/{session_id}/refresh")
    async def research_incremental_refresh(
        session_id: str,
        request: Request,
        body: ResearchRefreshRequest = None,
    ):
        """Start a new run that only redoes stale sections of a saved report.

        Returns status=noop when every section is still fresh (unless
        body.force). Otherwise starts a new session_id seeded with the prior
        report and with prior_urls limited to still-fresh sources.
        """
        user = _require_user(request)
        _validate_session_id(session_id)
        body = body or ResearchRefreshRequest()
        url_status = body.url_status if isinstance(body.url_status, dict) else None
        try:
            return research_handler.start_incremental_refresh(
                session_id, user,
                resolve_endpoint=lambda model: _resolve_default_endpoint(user, model=model),
                max_age_days=body.max_age_days,
                url_status=url_status,
                force=bool(body.force),
                max_rounds=body.max_rounds,
                effort=body.effort,
            )
        except FileNotFoundError:
            raise HTTPException(404, "Research not found")
        except HTTPException:
            raise
        except Exception as e:
            logger.exception("incremental refresh failed for %s", session_id)
            raise HTTPException(500, f"Incremental refresh failed: {e}")

    @router.get("/api/research/stream/{session_id}")
    async def research_stream(session_id: str, request: Request):
        """SSE stream of research progress events."""
        user = _require_user(request)
        _validate_session_id(session_id)
        if not _owns_in_memory(session_id, user):
            raise HTTPException(404, "No research found for this session")
        async def _generate():
            last_progress = None
            while True:
                status = research_handler.get_status(session_id)
                if status is None:
                    yield f"data: {json.dumps({'status': 'not_found'})}\n\n"
                    return
                st = status.get("status", "")
                progress = status.get("progress", {})
                if progress != last_progress:
                    last_progress = progress
                    yield f"data: {json.dumps({**progress, 'status': st})}\n\n"
                if st != "running":
                    final = {'status': st, 'final': True}
                    task = research_handler._active_tasks.get(session_id, {})
                    if st == "error" and (task.get("error") or task.get("result")):
                        final['error'] = str(task.get("error") or task["result"])[:500]
                    yield f"data: {json.dumps(final)}\n\n"
                    return
                await asyncio.sleep(1.5)

        return StreamingResponse(
            _generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/api/research/result-peek/{session_id}")
    async def research_result_peek(session_id: str, request: Request):
        """Get research result without clearing it (for panel use)."""
        user = _require_user(request)
        _validate_session_id(session_id)
        owned_disk_path = _require_owned_or_active_research_path(session_id, user)
        result = research_handler.get_result(session_id)
        if result is None:
            p = owned_disk_path
            if p is not None:
                d = json.loads(p.read_text(encoding="utf-8"))
                if not d.get("result"):
                    raise HTTPException(404, "No research result available")
                out = {
                    "result": d["result"],
                    "sources": d.get("sources", []),
                    "raw_findings": d.get("raw_findings", []),
                    "category": d.get("category") or "",
                    "connected_progress": d.get("connected_progress"),
                }
                if isinstance(d.get("stats"), dict):
                    out["stats"] = d["stats"]
                _add_blind_review(out, d.get("blind_review"))
                if d.get("resumed_from"):
                    out["resumed_from"] = d["resumed_from"]
                    out["resumed_kept"] = d.get("resumed_kept")
                return out
            raise HTTPException(404, "No research result available")
        sources = research_handler.get_sources(session_id) or []
        raw_findings = research_handler.get_raw_findings(session_id) or []
        out = {"result": result, "sources": sources, "raw_findings": raw_findings, "category": ""}
        entry = research_handler._active_tasks.get(session_id) or {}
        saved = json.loads(owned_disk_path.read_text(encoding="utf-8")) if owned_disk_path else {}
        out["connected_progress"] = entry.get("connected_progress") or saved.get("connected_progress")
        if isinstance(entry.get("stats"), dict):
            out["stats"] = entry["stats"]
        _add_blind_review(out, research_handler.get_blind_review(session_id))
        if entry.get("resumed_from"):
            out["resumed_from"] = entry["resumed_from"]
            out["resumed_kept"] = entry.get("resumed_kept")
        return out

    @router.post("/api/research/{session_id}/open-source")
    async def research_open_source(session_id: str, request: Request):
        """Open a cited original in its app beside a chat carrying the report."""
        from urllib.parse import urlsplit
        from src import app_dock
        from src.connector_sidecar import list_connectors
        user = _require_user(request)
        _require_owned_or_active_research_path(session_id, user)
        body = await request.json()
        source = next((s for s in research_handler.get_sources(session_id) or [] if s.get("url") == body.get("url")), None)
        if not source or not source.get("app_id"):
            raise HTTPException(400, "This source opens in its own window")
        conn = next((c for c in list_connectors() if c.get("preset_id") == source["app_id"]
                     and c.get("owner") in (None, "", user)
                     and urlsplit(c.get("ui_url") or c.get("app_url") or "").netloc == urlsplit(source["url"]).netloc), None)
        if conn is None:
            raise HTTPException(400, "This original is outside the connected app")
        chat = await research_spinoff(session_id, request)
        app_dock.dock(chat["session_id"], source["app_id"], source["app_id"], source["url"])
        return chat

    @router.post("/api/research/spinoff/{session_id}")
    async def research_spinoff(session_id: str, request: Request):
        """Create a new chat session pre-seeded with this research as context.

        Reads the persisted research result + sources for `session_id`, creates
        a fresh session (inheriting endpoint/model/headers from the source
        session if available, otherwise from the resolved chat endpoint), and
        injects a single system message containing the report and sources so
        the user can ask follow-up questions in a clean conversation.
        """
        user = _require_user(request)
        _validate_session_id(session_id)
        # SECURITY: gate on ownership before reading the persisted research —
        # otherwise any authenticated user could spin off (and thereby read)
        # another user's report by guessing its session ID. Mirrors every other
        # endpoint in this file (see result_peek above).
        owned_disk_path = _require_owned_or_active_research_path(session_id, user)
        if session_manager is None:
            raise HTTPException(500, "session_manager not configured")

        # Load research data — prefer in-memory result, fall back to disk
        result = research_handler.get_result(session_id)
        sources = research_handler.get_sources(session_id) or []
        query = ""

        path = owned_disk_path
        if path is not None:
            try:
                disk = json.loads(path.read_text(encoding="utf-8"))
                if not result:
                    result = disk.get("result")
                if not sources:
                    sources = disk.get("sources", []) or []
                query = disk.get("query", "") or ""
            except Exception as e:
                logger.warning(f"Could not read research JSON for spinoff: {e}")

        if not result:
            raise HTTPException(404, "No research result available for this session")

        # Inherit endpoint/model/headers from the source session when possible.
        # For panel-launched research (rp-* IDs), there is no chat session, so
        # fall back through the same chain as /api/research/start: research →
        # utility → first enabled endpoint in the DB.
        ep_url, ep_model, ep_headers = "", "", {}
        try:
            src_sess = session_manager.get_session(session_id)
            ep_url = src_sess.endpoint_url or ""
            ep_model = src_sess.model or ""
            ep_headers = dict(src_sess.headers or {})
        except KeyError:
            pass

        def _merge(r_url, r_model, r_headers):
            nonlocal ep_url, ep_model, ep_headers
            if not ep_url and r_url:
                ep_url = r_url
            if not ep_model and r_model:
                ep_model = r_model
            if not ep_headers and r_headers:
                ep_headers = dict(r_headers)

        if not ep_url or not ep_model:
            _merge(*resolve_endpoint("chat", owner=user))
        if not ep_url or not ep_model:
            _merge(*resolve_endpoint("research", owner=user))
        if not ep_url or not ep_model:
            _merge(*resolve_endpoint("utility", owner=user))
        if not ep_url or not ep_model:
            # Last resort: this user's enabled endpoint, plus legacy shared rows.
            from src.database import SessionLocal
            from src.endpoint_resolver import normalize_base, build_chat_url, build_headers
            db = SessionLocal()
            try:
                ep = _owned_enabled_endpoint(db, user)
                if ep:
                    base = normalize_base(ep.base_url)
                    fallback_url = build_chat_url(base)
                    fallback_headers = build_headers(ep.api_key, base)
                    fallback_model = ""
                    if ep.cached_models:
                        try:
                            models = json.loads(ep.cached_models)
                            if models:
                                fallback_model = _first_chat_model(models)
                        except Exception:
                            pass
                    _merge(fallback_url, fallback_model, fallback_headers)
            finally:
                db.close()

        if not ep_url or not ep_model:
            raise HTTPException(400, "No endpoint configured — add one in Settings first")

        # Create new session
        new_sid = str(uuid.uuid4())

        title_query = (query or "research").strip()
        if len(title_query) > 60:
            title_query = title_query[:57] + "…"
        new_name = f"Follow-up: {title_query}"

        new_sess = session_manager.create_session(
            session_id=new_sid,
            name=new_name,
            endpoint_url=ep_url,
            model=ep_model,
            rag=False,
            owner=user,
        )
        if ep_headers:
            new_sess.headers = ep_headers
            session_manager.save_sessions()
        try:
            from src.event_bus import fire_event
            fire_event("session_created", user)
        except Exception:
            logger.debug("session_created event dispatch failed", exc_info=True)

        # Build the priming system message — report only, no sources injected.
        # The user can open the visual report for source details; keeping sources
        # out of the chat context saves tokens and avoids the AI fabricating
        # citations.
        date_str = datetime.now(_utc_timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d")
        primer = (
            f"[Research context — {date_str}]\n\n"
            f"The user previously ran a deep research investigation. Use the "
            f"report below as your primary knowledge base when answering "
            f"follow-up questions. If the user asks something not covered, "
            f"say so plainly rather than guessing.\n\n"
            f"=== ORIGINAL QUERY ===\n{query or '(not recorded)'}\n\n"
            f"=== REPORT ===\n{result}"
        )

        from core.models import ChatMessage
        new_sess.add_message(ChatMessage(
            role="system",
            content=primer,
            metadata={"research_spinoff_from": session_id},
        ))
        session_manager.save_sessions()

        return {
            "session_id": new_sid,
            "name": new_name,
            "source_count": len(sources),
        }

    # ── hardware presets (FAUSTUS) ───────────────────────────────────────────
    # Roadmap: "Deep Research model presets by hardware." The seven research_*
    # numbers default to values tuned for a fast hosted model; on a local card
    # they produce empty runs that look like the web went missing. See
    # src/research_presets for the tiers and the blocker list.

    @router.get("/api/research/preset")
    async def research_preset(request: Request):
        require_admin(request)
        import asyncio as _asyncio

        from src.research_presets import detect_hardware, recommend
        from src.settings import load_settings
        settings = load_settings() or {}
        hardware = await _asyncio.to_thread(detect_hardware)

        searxng_ok = None
        if str(settings.get("search_provider") or "searxng") == "searxng":
            try:
                from src.service_health import searxng_health
                probe = await _asyncio.to_thread(searxng_health, settings)
                searxng_ok = probe.get("status") in ("ok", "disabled")
            except Exception:
                searxng_ok = None  # probe unavailable: do not invent a blocker

        return recommend(settings, vram_gb=hardware.get("vram_gb"),
                         ram_gb=hardware.get("ram_gb"),
                         gpu_name=hardware.get("gpu_name"),
                         searxng_ok=searxng_ok)

    @router.post("/api/research/preset/apply")
    async def research_preset_apply(request: Request):
        """Apply the recommended tier, optionally with the blocker fixes."""
        require_admin(request)
        import asyncio as _asyncio

        from src.research_presets import apply_patch, detect_hardware, recommend
        from src.settings import load_settings
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        settings = load_settings() or {}
        hardware = await _asyncio.to_thread(detect_hardware)
        rec = recommend(settings, vram_gb=hardware.get("vram_gb"),
                        ram_gb=hardware.get("ram_gb"),
                        gpu_name=hardware.get("gpu_name"))
        patch = dict(rec["patch"])
        if body.get("include_fixes"):
            for blocker in rec["blockers"]:
                if blocker.get("fix"):
                    patch.update(blocker["fix"])
        result = apply_patch(patch)
        result["tier"] = rec["tier"]
        return result

    return router
