"""Shared helpers for chat routes — context building, post-response tasks, auth resolution."""

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from core.models import ChatMessage
from core.database import SessionLocal
from core.database import Session as DBSession, ModelEndpoint
from core.database import get_session_behavior_mode
from src import agent_runs
from src import behavior_modes
from src import chat_mode
from src.settings import get_setting
from src.llm_core import normalize_model_id
from src.endpoint_resolver import normalize_base
from src.context_compactor import annotate_history_positions, maybe_compact, trim_for_context
from src.model_context import estimate_tokens, get_context_length, warm_context_length
from src.auth_helpers import effective_user
from src.prompt_security import untrusted_context_message
from src.attachment_refs import attachment_ref, attachment_refs_from_metadata
from routes.prefs_routes import _load_for_user as load_prefs_for_user

from fastapi import HTTPException

logger = logging.getLogger(__name__)

_CASUAL_OPENING_RE = re.compile(
    r"^\s*(?:h+i+|hey+|hello+|yo+|sup+|what'?s up|wass?up|hiya|howdy|"
    r"lol|lmao|haha+|hehe+|thanks?|thank you|ty|idk|dunno|meh|bruh|bro)\b(?P<tail>.*)$",
    re.IGNORECASE,
)
_CASUAL_BLOCKLIST_RE = re.compile(
    r"\b(?:cookbook|serve|serving|launch|start|vllm|sglang|llama\.?cpp|ollama|"
    r"download|model|email|document|doc|note|calendar|task|search|web|research|"
    r"file|folder|repo|git|settings?|endpoint|api|token|mcp)\b",
    re.IGNORECASE,
)

_ATTACHMENT_CONTINUATION_RE = re.compile(
    r"^\s*(?:"
    r"(?:continue|proceed|go\s+on|keep\s+going|resume|retry|again|do\s+it|"
    r"sigue|contin[uú]a|adelante|hazlo|reintenta|otra\s+vez)\s*[.!?…]*\s*$|"
    # Same family as agent_loop._TASK_CONTINUATION_RE: "Sigue implementando el
    # plan" / "Implementar todo lo posible" must re-attach the prior zip/plan.
    r"(?:sigue|contin[uú]a(?:r)?|continue|keep\s+(?:going|working)|finish|hazlo|adelante)\b"
    r".{0,100}\b(?:implement\w*|plan|patch|zip|fix|tarea|arreglo)|"
    r"implementa(?:r)?\s+todo"
    r")",
    re.IGNORECASE | re.DOTALL,
)


def _is_casual_low_signal(text: str) -> bool:
    """Short greetings/slang should not pull memory, skills, RAG, or docs."""
    s = str(text or "").strip()
    m = _CASUAL_OPENING_RE.match(s)
    if not m:
        return False
    tail = m.group("tail") or ""
    if _CASUAL_BLOCKLIST_RE.search(tail):
        return False
    tail_words = re.findall(r"[A-Za-z0-9_'-]+", tail)
    return len(tail_words) <= 2


def continuation_attachment_ids(sess, message: str, current_ids: list) -> list[str]:
    """Carry the previous user turn's attachments across a terse continuation.

    The files remain owner-checked by ``build_uploaded_file_manifest``. Only
    exact continuation phrases inherit them, so a new unrelated request never
    receives stale attachments implicitly.
    """
    if current_ids or not _ATTACHMENT_CONTINUATION_RE.match(str(message or "")):
        return [str(value) for value in (current_ids or []) if str(value).strip()]
    for item in reversed(list(getattr(sess, "history", None) or [])):
        if getattr(item, "role", None) != "user":
            continue
        refs = attachment_refs_from_metadata(getattr(item, "metadata", None))
        ids = [str(ref.get("attachment_id") or "").strip() for ref in refs]
        ids = [value for value in ids if value]
        if ids:
            return ids
    return []


# Strong references to in-flight fire-and-forget tasks scheduled from this
# module. asyncio only keeps weak references to tasks created via
# create_task, so without this the GC can collect a task mid-execution and
# the background work (extraction, auto-naming) silently never runs.
# Mirrors WebhookManager._spawn_tracked from src/webhook_manager.py.
_BG_TASKS: set[asyncio.Task] = set()
_INCOGNITO_CONTEXTS: dict[str, dict[str, Any]] = {}
_INCOGNITO_CONTEXT_TTL_SECONDS = 6 * 60 * 60
_INCOGNITO_CONTEXT_MAX_MESSAGES = 80


def _spawn_bg(coro) -> asyncio.Task:
    """Schedule a background task and hold a strong reference until it finishes."""
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


def _prune_incognito_contexts(now: float | None = None):
    now = now or time.time()
    stale = [
        sid for sid, bundle in _INCOGNITO_CONTEXTS.items()
        if now - float(bundle.get("updated_at") or 0) > _INCOGNITO_CONTEXT_TTL_SECONDS
    ]
    for sid in stale:
        _INCOGNITO_CONTEXTS.pop(sid, None)


def _incognito_messages(session_id: str) -> list[dict[str, Any]]:
    _prune_incognito_contexts()
    bundle = _INCOGNITO_CONTEXTS.get(str(session_id or ""))
    if not bundle:
        return []
    return [dict(m) for m in bundle.get("messages", []) if isinstance(m, dict)]


def _append_incognito_message(session_id: str, role: str, content: Any, metadata: dict | None = None):
    sid = str(session_id or "").strip()
    if not sid:
        return
    _prune_incognito_contexts()
    bundle = _INCOGNITO_CONTEXTS.setdefault(sid, {"messages": [], "updated_at": time.time()})
    msg: dict[str, Any] = {"role": role, "content": content}
    if metadata:
        msg["metadata"] = dict(metadata)
    messages = bundle.setdefault("messages", [])
    messages.append(msg)
    if len(messages) > _INCOGNITO_CONTEXT_MAX_MESSAGES:
        del messages[:-_INCOGNITO_CONTEXT_MAX_MESSAGES]
    bundle["updated_at"] = time.time()


# ── Data containers ────────────────────────────────────────────────────── #

@dataclass
class PresetInfo:
    """Extracted preset parameters."""
    temperature: Optional[float]
    max_tokens: Optional[int]
    system_prompt: Optional[str]
    character_name: Optional[str]
    # True only when `temperature` is a real user/preset choice (a preset
    # JSON that sets its own "temperature" key), not the engine's bare
    # DEFAULT_TEMPERATURE fallback (LLMConfig.DEFAULT_TEMPERATURE, 1.0) —
    # see `validate_and_extract_preset`. Local-endpoint temperature floors
    # (`local_temperature_default`) must not shadow this; a mere default
    # must not shadow the floor either. Mirrors `_temperature_explicit` in
    # chat_routes.py, which OR's this in for a session-level `/temp`.
    temperature_explicit: bool = False


@dataclass
class PreprocessedMessage:
    """Result of chat_handler.preprocess_message."""
    enhanced_message: str
    user_content: Any  # str or list (multimodal)
    text_for_context: str
    youtube_transcripts: list
    attachment_meta: list


def _preface_counted_now(preface_kwargs: dict) -> bool:
    """Whether `build_context_preface` already counted the memory uses."""
    return bool(preface_kwargs.get("count_memory_uses", True))


def count_sent_memory_uses(ctx: "ChatContext", memory_manager: Any, sent: bool) -> None:
    """Bump the use counters of the preface's saved memories when the preface
    was really sent (no context packet replaced it). Once per context; never
    raises."""
    ids = list(getattr(ctx, "used_memory_ids", None) or [])
    ctx.used_memory_ids = []
    if not (sent and ids and hasattr(memory_manager, "increment_uses")):
        return
    try:
        memory_manager.increment_uses(ids)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to increment memory uses: %s", exc)


@dataclass
class ChatContext:
    """Everything needed to call the LLM after context-building."""
    preface: list
    rag_sources: list
    web_sources: list
    used_memories: list
    messages: list
    context_length: int
    was_compacted: bool
    user: Optional[str]
    uprefs: dict
    preset: PresetInfo
    preprocessed: PreprocessedMessage
    context_trimmed: bool = False
    context_messages_before_trim: int = 0
    context_messages_after_trim: int = 0
    context_tokens_before_trim: int = 0
    context_tokens_after_trim: int = 0
    # Documents auto-created server-side during preprocess (e.g. when an
    # attached fillable PDF gets rendered into a markdown editor doc).
    # The chat route emits a doc_update SSE event for each before streaming
    # begins, so the editor pane switches to the new doc immediately.
    auto_opened_docs: list = field(default_factory=list)
    # Ids of the saved memories the preface carries whose use counters were
    # NOT bumped yet (context engine on): `count_sent_memory_uses` bumps them
    # once the route knows the preface was sent.
    used_memory_ids: list = field(default_factory=list)
    # Uploads attached to this user turn, resolved and owner-checked for the
    # agent's private context. This is not emitted to the browser.
    uploaded_files: list = field(default_factory=list)
    # Route-neutral prompt before any model-window compaction/trimming. This is
    # retained only when explicit foreground fallbacks are enabled so each
    # concrete candidate can apply its own context budget independently.
    route_messages: list = field(default_factory=list)
    # CONTRATO_CABLES2 F1: the wire snapshot `src.side_threads.
    # inherited_context_with_snapshot` returned for this turn — carried on
    # `ChatContext` so every `save_assistant_response(..., wires=...)` call
    # site can stamp it onto the saved reply without re-deriving it. `None`
    # (not `[]`) when side threads were never consulted at all (incognito).
    side_thread_wires: Optional[list] = None
    # CONTRATO_MODOS: the id of the behaviour mode this turn was actually
    # built with (`src.behavior_modes.resolve`'s result) — carried the same
    # way `side_thread_wires` is, so `save_assistant_response` can stamp
    # `metadata["behavior_mode"]` without re-resolving it a second time.
    behavior_mode: Optional[str] = None


# ── Helpers ────────────────────────────────────────────────────────────── #

def _allowed_models_from_privileges(privs: dict) -> Optional[frozenset[str]]:
    if privs.get("block_all_models"):
        return frozenset()
    allowed_raw = privs.get("allowed_models")
    allowed = allowed_raw if isinstance(allowed_raw, list) else []
    restricted = bool(privs.get("allowed_models_restricted")) or bool(allowed)
    return frozenset(model for model in allowed if isinstance(model, str)) if restricted else None


def _allowed_models_for_request(request) -> Optional[frozenset[str]]:
    """Return the caller's model allowlist, or ``None`` when unrestricted."""

    try:
        user = effective_user(request)
    except Exception:
        user = None
    if not user:
        return None
    auth_manager = getattr(getattr(request.app, "state", None), "auth_manager", None)
    if not auth_manager:
        return None
    privs = auth_manager.get_privileges(user) or {}
    return _allowed_models_from_privileges(privs)

def _enforce_chat_privileges(request, sess) -> None:
    """Apply the per-user privilege gates (allowed_models + max_messages_per_day)
    that both /api/chat and /api/chat_stream must enforce BEFORE any LLM work.

    Raises HTTPException(403) if the session's model is not in the user's
    allowlist, or HTTPException(429) if the user has hit their daily message
    cap. No-op for unauthenticated callers or when auth_manager is absent
    (single-user mode). Admins receive ADMIN_PRIVILEGES from get_privileges,
    which means unrestricted allowed_models / zero cap -> no-op for them.
    """
    try:
        user = effective_user(request)
    except Exception:
        user = None
    if not user:
        return
    auth_manager = getattr(getattr(request.app, "state", None), "auth_manager", None)
    if not auth_manager:
        return

    privs = auth_manager.get_privileges(user) or {}

    # Explicit "block everything" sentinel takes precedence over the
    # allowlist — it's the only way to distinguish "user clicked [None]"
    # (block all) from "user clicked [All]" (no restriction), since both
    # otherwise produce an empty `allowed_models` list.
    if privs.get("block_all_models"):
        raise HTTPException(403, f"Your account is not allowed to use model '{sess.model}'.")

    allowed_models = _allowed_models_from_privileges(privs)
    if allowed_models is not None and sess.model and sess.model not in allowed_models:
        raise HTTPException(403, f"Your account is not allowed to use model '{sess.model}'.")

    cap = int(privs.get("max_messages_per_day") or 0)
    if cap <= 0:
        return

    from datetime import datetime as _dt, timedelta as _td
    from core.database import Session as _DbSess, ChatMessage as _Cm
    db = SessionLocal()
    try:
        count = (
            db.query(_Cm)
            .join(_DbSess, _Cm.session_id == _DbSess.id)
            .filter(_DbSess.owner == user,
                    _Cm.role == "user",
                    _Cm.timestamp >= _dt.utcnow() - _td(days=1))
            .count()
        )
    finally:
        db.close()
    if count >= cap:
        raise HTTPException(429, f"Daily message limit reached ({cap}). Try again in 24 hours.")


def needs_auto_name(name: str) -> bool:
    """Check if a session still has its default/placeholder name."""
    if not name:
        return True
    if name.startswith("Chat:") or name == "Chat":
        return True
    # Default frontend name: "modelname HH:MM:SS AM/PM"
    if re.match(r"^.+ \d{1,2}:\d{2}:\d{2}(\s*(AM|PM))?$", name, re.IGNORECASE):
        return True
    return False


async def auto_name_session(session_manager, sess):
    """Generate a short title for a session from its first user message."""
    try:
        from src.llm_core import llm_call_async
        from src.task_endpoint import resolve_task_endpoint

        # Find first user message
        first_msg = ""
        for msg in sess.history:
            if msg.role == "user":
                content = msg.content
                if isinstance(content, list):
                    content = next(
                        (i.get("text", "") for i in content if isinstance(i, dict) and i.get("type") == "text"),
                        "",
                    )
                first_msg = str(content)[:500]
                break

        if not first_msg:
            return

        owner = getattr(sess, "owner", None)
        t_url, t_model, t_headers = resolve_task_endpoint(
            sess.endpoint_url, sess.model, sess.headers, owner=owner
        )
        if not t_model:
            logger.debug("[auto-name] No model provided, skipping")
            return

        # max_tokens big enough that reasoning models (Minimax M2,
        # DeepSeek R1, QwQ, etc.) have headroom for <think>…</think>
        # plus the actual title — 200 used to clip them mid-reasoning
        # so strip_think left an empty string and no rename happened.
        # Timeout matches: 60s gives slow local reasoners room to finish.
        title = await llm_call_async(
            t_url,
            t_model,
            [
                {"role": "system", "content": "Generate a short title (3-6 words, no quotes) for a conversation that starts with this message. Reply with ONLY the title, nothing else. Do NOT include any thinking, reasoning, or explanation — just the title."},
                {"role": "user", "content": first_msg},
            ],
            temperature=0.3,
            max_tokens=4096,
            headers=t_headers,
            timeout=60,
        )

        title = title.strip().strip('"\'').strip()
        # Strip <think>/<thinking> blocks (closed, dangling, or stray tags)
        # via the central helper.
        from src.text_helpers import strip_think
        title = strip_think(title, prose=False, prompt_echo=False)
        if title and len(title) < 80:
            session_manager.update_session_name(sess.id, title)
            logger.info(f"Auto-named session {sess.id}: {title}")

    except Exception as e:
        import traceback
        logger.error(f"Auto-name failed for {sess.id}: {e}\n{traceback.format_exc()}")


def project_system_prompt(sess, owner, preset_prompt):
    """Prepend the project's standing context to whatever the preset says.

    Order matters: the project goes first because it is the ground truth about
    where the work lives and what the standing rules are, while the preset is a
    per-chat style knob the user flips. A chat that belongs to no project gets
    the preset's value back untouched.

    Never raises. A broken projects.json must cost the user their project
    context, not their message.
    """
    try:
        from services.projects import instructions_for_session
        block = instructions_for_session(getattr(sess, "id", None), owner)
    except Exception as e:  # noqa: BLE001 - hot path
        logger.debug("project context unavailable: %s", e)
        block = ""
    if not block:
        return preset_prompt
    return f"{block}\n\n{preset_prompt}" if preset_prompt else block


def extract_preset(chat_handler, preset_id) -> PresetInfo:
    """Extract preset parameters via chat_handler."""
    temperature, max_tokens, system_prompt, char_name, temperature_explicit = (
        chat_handler.validate_and_extract_preset(preset_id)
    )
    return PresetInfo(
        temperature=temperature,
        max_tokens=max_tokens,
        system_prompt=system_prompt,
        character_name=char_name,
        temperature_explicit=temperature_explicit,
    )


async def preprocess(
    chat_handler, message, att_ids, sess,
    auto_opened_docs: Optional[list] = None,
    allow_tool_preprocessing: bool = True,
) -> PreprocessedMessage:
    """Run chat_handler.preprocess_message and wrap the result."""
    enhanced, user_content, text_ctx, yt_transcripts, att_meta = (
        await chat_handler.preprocess_message(
            message,
            att_ids,
            sess,
            auto_opened_docs=auto_opened_docs,
            allow_tool_preprocessing=allow_tool_preprocessing,
        )
    )
    return PreprocessedMessage(
        enhanced_message=enhanced,
        user_content=user_content,
        text_for_context=text_ctx,
        youtube_transcripts=yt_transcripts,
        attachment_meta=att_meta,
    )


def build_uploaded_file_manifest(att_ids: list, upload_handler, owner: Optional[str]) -> list[dict]:
    """Resolve current-turn upload IDs into a small tool-facing manifest.

    The chat UI already sends attachment ids, and preprocessing inlines as much
    text as fits. Agent mode still needs a discoverable bridge for files whose
    content was truncated/omitted or when the model chooses file tools. Only
    owner-authorized uploads are included, and paths must remain inside the
    configured upload directory.
    """
    if not att_ids or not upload_handler or not hasattr(upload_handler, "resolve_upload"):
        return []

    def _read_file_can_open(path: str) -> bool:
        try:
            from src.tool_execution import _resolve_tool_path

            return _resolve_tool_path(path) == os.path.realpath(path)
        except Exception:
            return False

    manifest: list[dict] = []
    for att_id in att_ids:
        try:
            info = upload_handler.resolve_upload(str(att_id), owner=owner)
        except Exception:
            logger.debug("Failed to resolve upload %r for agent manifest", att_id, exc_info=True)
            continue
        if not isinstance(info, dict):
            continue

        path = info.get("path")
        if path:
            try:
                inside = True
                if hasattr(upload_handler, "_inside_upload_dir"):
                    inside = bool(upload_handler._inside_upload_dir(path))
                elif hasattr(upload_handler, "inside_base_dir"):
                    inside = bool(upload_handler.inside_base_dir(path))
                if not inside or not os.path.exists(path) or not _read_file_can_open(path):
                    path = None
            except Exception:
                path = None

        ref = attachment_ref({**info, "id": info.get("id") or str(att_id)})
        ref.update({
            "id": ref["attachment_id"],
            "uri": f"odysseus://attachment/{ref['attachment_id']}",
            "read_policy": "owner_checked_upload",
            # Transitional compatibility: existing built-in tools can still use
            # this path, but only after owner, upload-root, and tool-root checks.
            "path": path,
        })
        manifest.append(ref)
    return manifest


def add_user_message(sess, chat_handler, preprocessed: PreprocessedMessage, incognito: bool = False,
                     client_message_id: str = ""):
    """Add user message to session history and update session name.
    Incognito messages must not mutate persistent session history, even in
    memory, because a later normal turn can persist the same session object.
    A ``client_message_id`` is kept in the metadata so a client can recognise
    its own send in the history; without one the metadata is unchanged."""
    if incognito:
        return
    user_meta = {"attachments": preprocessed.attachment_meta} if preprocessed.attachment_meta else None
    if client_message_id:
        user_meta = {**(user_meta or {}), "client_message_id": client_message_id}
    sess.add_message(ChatMessage("user", preprocessed.user_content, metadata=user_meta))
    chat_handler.update_session_name_if_needed(sess, preprocessed.text_for_context)


def fire_message_event(request, webhook_manager, session_id: str, sess, message: str, compare_mode: bool = False):
    """Fire webhook and event_bus events for a new user message."""
    if webhook_manager and not compare_mode:
        webhook_manager.fire_and_forget("chat.message", {
            "session_id": session_id, "model": sess.model, "message": message[:2000],
        })
    from src.event_bus import fire_event
    user = effective_user(request)
    fire_event("message_sent", user)


def _session_url_matches_endpoint(session_url: str, endpoint_base: str) -> bool:
    if not session_url or not endpoint_base:
        return False
    try:
        from src.endpoint_resolver import build_chat_url, normalize_base

        sess_url = session_url.rstrip("/")
        base = normalize_base(endpoint_base).rstrip("/")
        return sess_url in {
            base,
            base + "/chat/completions",
            build_chat_url(base).rstrip("/"),
        }
    except Exception:
        return False


def _has_auth_keys(headers) -> bool:
    """True if a headers dict carries an Authorization/x-api-key entry."""
    return isinstance(headers, dict) and any(
        k.lower() in ('authorization', 'x-api-key') for k in headers
    )


def resolve_session_auth(sess, session_id: str, owner: Optional[str] = None):
    """Ensure session has auth headers — resolve from endpoint DB if missing."""
    try:
        from src.chatgpt_subscription import is_chatgpt_subscription_base
        is_chatgpt_subscription = is_chatgpt_subscription_base(getattr(sess, "endpoint_url", "") or "")
    except Exception:
        is_chatgpt_subscription = False
    has_auth = _has_auth_keys(sess.headers)
    if has_auth and not is_chatgpt_subscription:
        return

    try:
        from src.endpoint_resolver import build_headers, resolve_endpoint_runtime
        db = SessionLocal()
        try:
            target_url = getattr(sess, "endpoint_url", "") or ""
            if not target_url:
                return
            q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
            if owner:
                # Missing headers usually means "recover from the saved endpoint".
                # Scope that lookup to the session owner, otherwise two users
                # with similar endpoint URLs can borrow each other's API key.
                from src.auth_helpers import owner_filter
                q = owner_filter(q, ModelEndpoint, owner)
            for ep in q.all():
                if not _session_url_matches_endpoint(target_url, ep.base_url or ""):
                    continue
                try:
                    base, api_key = resolve_endpoint_runtime(ep, owner=owner)
                except Exception as e:
                    logger.warning("Failed to resolve provider auth for session %s: %s", session_id, e)
                    return
                if not api_key:
                    # No usable key (e.g. ChatGPT Subscription needs re-auth).
                    return
                sess.headers = build_headers(api_key, base)
                if is_chatgpt_subscription:
                    # The bearer is short-lived and re-resolved per request, so it
                    # stays request-local and is never written to the plaintext
                    # sessions.headers column. Proactively strip any bearer an
                    # older code path may have persisted so it does not linger.
                    stale_q = db.query(DBSession).filter(DBSession.id == session_id)
                    if owner:
                        stale_q = stale_q.filter(DBSession.owner == owner)
                    stored = stale_q.first()
                    if stored is not None and _has_auth_keys(stored.headers):
                        stale_q.update({"headers": {}})
                        db.commit()
                        logger.info(f"Cleared persisted ChatGPT Subscription bearer from session {session_id}")
                    logger.debug(f"Resolved request-local ChatGPT Subscription auth for session {session_id}")
                    return
                update_q = db.query(DBSession).filter(DBSession.id == session_id)
                if owner:
                    update_q = update_q.filter(DBSession.owner == owner)
                update_q.update({"headers": sess.headers})
                db.commit()
                logger.info(f"Resolved and persisted auth headers for session {session_id} from endpoint {ep.name}")
                return
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Failed to resolve session headers: {e}")


def _match_cached_model_id(requested: str, models) -> Optional[str]:
    if not requested or not models:
        return None
    model_ids = [str(m) for m in models if m]
    if requested in model_ids:
        return requested

    req_base = os.path.basename(requested.rstrip("/"))
    for model_id in model_ids:
        if os.path.basename(model_id.rstrip("/")) == req_base:
            return model_id
    return None


def _normalize_model_id_from_cache(sess) -> Optional[str]:
    """Use stored endpoint model IDs before falling back to a live /models probe."""
    endpoint_url = getattr(sess, "endpoint_url", "") or ""
    requested = getattr(sess, "model", "") or ""
    if not endpoint_url or not requested:
        return None

    try:
        session_base = normalize_base(endpoint_url)
    except Exception:
        session_base = endpoint_url.rstrip("/")
    if not session_base:
        return None

    db = SessionLocal()
    try:
        q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
        owner = getattr(sess, "owner", None)
        if owner:
            from src.auth_helpers import owner_filter
            q = owner_filter(q, ModelEndpoint, owner)
        endpoints = q.all()
        for ep in endpoints:
            try:
                if normalize_base(getattr(ep, "base_url", "") or "") != session_base:
                    continue
            except Exception:
                continue

            raw_models = getattr(ep, "cached_models", None)
            if not raw_models:
                continue
            try:
                models = json.loads(raw_models) if isinstance(raw_models, str) else raw_models
            except Exception:
                continue

            matched = _match_cached_model_id(requested, models)
            if matched:
                return matched
    except Exception as e:
        logger.debug("Cached model normalization skipped: %s", e)
    finally:
        db.close()

    return None


def _session_is_research_spinoff(sess) -> bool:
    """True if this session was created via research "Discuss" spin-off.

    Detected by the primer system message the spin-off endpoint seeds into
    history (metadata ``research_spinoff_from``). Such sessions are grounded
    on the seeded report, so global memory + personal-doc RAG injection is
    suppressed for them (the report is the sole knowledge base). Handles both
    ChatMessage objects and plain dicts.
    """
    for m in getattr(sess, "history", []) or []:
        role = getattr(m, "role", None)
        if role is None and isinstance(m, dict):
            role = m.get("role")
        if role != "system":
            continue
        md = getattr(m, "metadata", None)
        if md is None and isinstance(m, dict):
            md = m.get("metadata")
        if (md or {}).get("research_spinoff_from"):
            return True
    return False


def _carry_steering(existing: Optional[str], session_id: str, owner: Any) -> Optional[str]:
    """Join the next-turn note about earlier unresolved tool effects with the
    note about messages the user sent that a previous run never read (H19)."""
    try:
        from src import steering_journal
        carried = steering_journal.carry_block(str(session_id or ""), owner=str(owner or "") or None)
    except Exception:  # noqa: BLE001 - a journal problem never costs the turn
        logger.debug("steering carry skipped", exc_info=True)
        carried = None
    parts = [p for p in (existing, carried) if p]
    return "\n\n".join(parts) if parts else None


async def build_chat_context(
    sess,
    request,
    chat_handler,
    chat_processor,
    message: str,
    session_id: str,
    preset_id=None,
    att_ids: list = None,
    use_web=None,
    use_rag=None,
    use_research=None,
    time_filter=None,
    incognito: bool = False,
    no_memory: bool = False,
    search_context: str = None,
    compare_mode: bool = False,
    webhook_manager=None,
    use_enhanced_message: bool = False,
    agent_mode: bool = False,
    allow_tool_preprocessing: bool = True,
    defer_context_shaping: bool = False,
    continuation_context_message: str | None = None,
    persist_user_message: bool = True,
    behavior_mode: str | None = None,
    no_skills: bool = False,
    client_message_id: str = "",
) -> ChatContext:
    """Build the full context (preface + messages) for an LLM call.

    This is the shared logic between /chat and /chat_stream — preset extraction,
    message preprocessing, memory/RAG/web injection, compaction, normalization.
    """
    # Preset
    preset = extract_preset(chat_handler, preset_id)

    # Preprocess message (CoT, YouTube, VL images, build content). The
    # auto_opened_docs collector captures any docs created server-side
    # (e.g. fillable PDF → markdown editor doc) so the chat route can
    # announce them to the frontend before streaming.
    auto_opened_docs: list = []
    preprocessed = await preprocess(
        chat_handler, message, att_ids or [], sess,
        auto_opened_docs=auto_opened_docs,
        allow_tool_preprocessing=allow_tool_preprocessing,
    )

    # Add user message to history. Nobody/incognito uses a request-local
    # transcript store instead of session history so stale saved chats cannot
    # bleed into context and the turn is not persisted.
    if persist_user_message and incognito:
        user_meta = {"attachments": preprocessed.attachment_meta} if preprocessed.attachment_meta else None
        _append_incognito_message(session_id, "user", preprocessed.user_content, user_meta)
    elif persist_user_message:
        add_user_message(sess, chat_handler, preprocessed, incognito=False,
                         client_message_id=client_message_id)

    # Fire events
    if persist_user_message and not incognito:
        fire_message_event(request, webhook_manager, session_id, sess, message, compare_mode)

    # Resolve owner-scoped prefs/context. Browser requests keep the cookie user;
    # bearer-token chat requests use the token owner instead of the "api" sentinel.
    user = effective_user(request)
    uprefs = load_prefs_for_user(user)
    _manifest_att_ids = continuation_attachment_ids(sess, message, att_ids or []) if agent_mode else (att_ids or [])
    uploaded_files = build_uploaded_file_manifest(
        _manifest_att_ids,
        getattr(chat_handler, "upload_handler", None),
        getattr(sess, "owner", None),
    )
    context_message = (
        str(continuation_context_message).strip()
        if continuation_context_message
        else message
    )
    casual_low_signal = _is_casual_low_signal(context_message)

    # Memory enabled?
    mem_enabled = not incognito and not no_memory and uprefs.get("memory_enabled", True)
    # Skills injection respects its own enable toggle (mirrors memory_enabled).
    # When off, the "Available skills" index is not added to the prompt.
    skills_enabled = not incognito and not no_skills and uprefs.get("skills_enabled", True)
    if not allow_tool_preprocessing:
        mem_enabled = False
        skills_enabled = False
    if casual_low_signal:
        mem_enabled = False
        skills_enabled = False
    # Lean mode pinned per chat (src/chat_mode.py): resolved here (and pinned
    # on the chat's first turn) so a plain chat-mode turn and an agent turn
    # read the same profile. Nobody/incognito turns carry none.
    _chat_profile = None
    if not incognito:
        try:
            _chat_profile = chat_mode.turn_profile(session_id)
        except Exception:  # noqa: BLE001 - the profile is never worth the turn
            logger.debug("chat profile unavailable for %s", session_id, exc_info=True)
    if _chat_profile and _chat_profile.get("lean"):
        skills_enabled = False
    logger.debug(
        "Memory enabled=%s for user=%s (incognito=%s, no_memory=%s, pref=%s)",
        mem_enabled, user, incognito, no_memory, uprefs.get("memory_enabled", "NOT_SET"),
    )

    # Research-spinoff ("Discuss") sessions are grounded on the seeded report:
    # the primer system message IS the knowledge base. Injecting global memory
    # or personal-doc RAG on every turn pulls in keyword-matched but off-topic
    # facts ("wrong data") and competes with the report, so suppress both here.
    is_research_spinoff = _session_is_research_spinoff(sess)
    if is_research_spinoff:
        mem_enabled = False

    # Use RAG?
    use_rag_val = (str(use_rag).lower() != "false") if use_rag is not None else True
    if incognito or not allow_tool_preprocessing or is_research_spinoff or casual_low_signal:
        use_rag_val = False

    # If pre-fetched search context was provided (compare mode), skip live web search
    skip_web = bool(search_context) or not allow_tool_preprocessing or casual_low_signal

    # Build context preface
    # The stream path uses enhanced_message (with CoT/preprocessing applied),
    # the sync path uses text_for_context.
    _ctx_msg = (
        context_message
        if continuation_context_message
        else (
            preprocessed.enhanced_message
            if use_enhanced_message
            else preprocessed.text_for_context
        )
    )
    # CONTRATO_MODOS: resolve the behaviour mode for this turn — request
    # override > session's own persisted mode > global `behavior_mode_default`
    # setting > "default". An unknown id at any of those levels falls through
    # (never raises) inside `resolve` itself, so a stale/typo'd mode id can
    # never break the turn. Applied in agent mode and incognito alike — a
    # mode is a stance, not memory, so neither suppresses it.
    _resolved_mode = behavior_modes.resolve(
        requested=behavior_mode,
        session_mode=get_session_behavior_mode(session_id),
        default_setting=chat_mode.profile_setting(_chat_profile, "behavior_mode_default"),
        owner=user,
    )
    _preface_kwargs = dict(
        message=_ctx_msg,
        session=sess,
        use_web=use_web and not skip_web,
        use_memory=mem_enabled,
        time_filter=time_filter,
        preset_system_prompt=project_system_prompt(sess, user, preset.system_prompt),
        owner=user,
        character_name=preset.character_name,
        agent_mode=agent_mode,
        incognito=incognito,
        use_skills=skills_enabled,
        behavior_mode_block=behavior_modes.system_block(_resolved_mode),
        # A05: only present for the turn right after a restart recovered
        # this session's run with a tool_effect stuck at "pending" — see
        # src.agent_runs.unknown_effects_system_block / recover_interrupted_runs.
        unknown_effects_block=_carry_steering(
            agent_runs.unknown_effects_system_block(sess), session_id, user),
    )
    if use_rag is not None or is_research_spinoff or casual_low_signal:
        _preface_kwargs["use_rag"] = use_rag_val
    # With the context engine on, a packet may replace the preface's memory
    # block before anything is sent; the route counts the uses afterwards
    # (`count_sent_memory_uses`), only when the preface really went out.
    try:
        from src.context_engine import wiring as _ce_count_wiring
        _preface_kwargs["count_memory_uses"] = not _ce_count_wiring.enabled()
    except Exception:  # noqa: BLE001 - counting is never worth the turn
        pass
    preface, rag_sources, web_sources = chat_processor.build_context_preface(**_preface_kwargs)
    used_memory_ids = list(getattr(chat_processor, "_last_used_memory_ids", []) or [])

    # Context Engine on: the saved-memory and document blocks above are the
    # same stores the live packet selects from, so they ride along as a
    # STANDBY — dropped by a model call that really carries a packet, kept or
    # restored in place by one that does not (src/context_engine/standby.py).
    # Flag off: nothing is tagged and the prompt is exactly today's.
    try:
        from src.context_engine import wiring as _ce_wiring
        if _ce_wiring.enabled():
            from src.context_engine.standby import mark_preface_standby
            mark_preface_standby(preface)
    except Exception:
        logger.debug("context engine standby tagging skipped", exc_info=True)

    # Capture used memories immediately
    used_memories = getattr(chat_processor, '_last_used_memories', [])

    # Inject pre-fetched search context (compare mode)
    if search_context and allow_tool_preprocessing and not casual_low_signal:
        preface.append(untrusted_context_message("prefetched search context", search_context))

    # YouTube transcripts
    for transcript in preprocessed.youtube_transcripts:
        preface.append(untrusted_context_message("youtube transcript", transcript))

    # Normalize model ID. Prefer cached endpoint models so group chat does not
    # re-hit slow local /models endpoints on every participant turn.
    norm = _normalize_model_id_from_cache(sess) or normalize_model_id(
        sess.endpoint_url,
        sess.model,
        owner=getattr(sess, "owner", None),
    )
    if norm:
        sess.model = norm

    # Build messages. In Nobody/incognito mode, never read saved session
    # history: the session id may be a temporary wrapper or, in buggy clients, a
    # stale normal session id. Only the ephemeral incognito transcript is safe.
    if incognito:
        _history_messages = _incognito_messages(session_id)
    else:
        _history_messages = sess.get_context_messages()
        # Stamp each history-derived message with the row of sess.history it
        # came from. Compaction deletes transcript rows from the database, and
        # the prompt is preface + filtered history — no offset arithmetic can
        # recover the correspondence, so it is carried explicitly from here.
        # See src.context_compactor.annotate_history_positions. Incognito
        # transcripts are ephemeral and are deliberately left unstamped, so
        # compaction can never rewrite a durable session from that path.
        annotate_history_positions(sess, _history_messages)

    # Excursos y materiales (CONTRATO_EXCURSOS + CONTRATO_CABLES2 F1/F2):
    # whatever is cabled to this session — pinned document/note materials,
    # inherited `reference` blocks and, if this session is itself a side
    # thread, its parent's transcript up to the branch anchor — goes BEFORE
    # the session's own history, and AFTER annotate_history_positions above
    # so these messages never carry `_history_index`: compaction may
    # summarize them in the prompt, but can never delete a row from ANY
    # session because of them (see `src.side_threads.
    # inherited_context_with_snapshot`). `_side_thread_wires` is the F1
    # snapshot every `save_assistant_response(..., wires=...)` call site
    # stamps onto the saved reply so a future source change can be told
    # apart from "this reply already reflects it" — see `ChatContext.
    # side_thread_wires`. Best-effort: a side-thread lookup failure must
    # never break a plain chat turn that has no wires at all.
    _side_thread_wires: Optional[list] = None
    if incognito:
        _inherited: list = []
    else:
        try:
            from src.side_threads import inherited_context_with_snapshot
            _inherited, _side_thread_wires = inherited_context_with_snapshot(
                getattr(chat_handler, "session_manager", None), user, session_id,
            )
        except Exception:
            logger.debug("side_threads.inherited_context_with_snapshot failed", exc_info=True)
            _inherited = []
            _side_thread_wires = None
    messages = preface + _inherited + _history_messages

    # Current date/time — injected as a standalone *user*-role context message
    # placed immediately before the latest user turn, NOT folded into the
    # system prompt. Its text changes every minute, and local OpenAI-compatible
    # backends (llama.cpp / LM Studio) key their KV-cache prefix off the
    # system message byte-for-byte; mixing ever-changing timestamp text into
    # it would invalidate the cached prefix on every request (issue #2927).
    # Placing it at the tail also keeps it out of the stable
    # preface+history prefix, so that prefix stays byte-identical turn over
    # turn (modulo the genuinely new history entries) and the cache survives.
    if not agent_mode:
        # The blocks added below are in English and carry no mark: reading the
        # language after them told the model that a short message in Spanish
        # was written in English.
        _spoken_messages = list(messages)
        if not incognito:
            from src.studio_lessons import context_message as _studio_lesson_message

            lesson_context = await asyncio.to_thread(_studio_lesson_message, user)
            if lesson_context:
                if messages and messages[-1].get("role") == "user":
                    messages.insert(len(messages) - 1, lesson_context)
                else:
                    messages.append(lesson_context)
        try:
            from src.user_time import current_datetime_context_message
            _dt_msg = current_datetime_context_message()
            if messages and messages[-1].get("role") == "user":
                messages.insert(len(messages) - 1, _dt_msg)
            else:
                messages.append(_dt_msg)
        except Exception:
            logger.debug("Failed to add current date/time context", exc_info=True)

        # Agent mode already adds this in agent_loop.  Plain chat bypasses that
        # prompt builder entirely, which meant the language guarantee silently
        # disappeared as soon as the user selected Chat instead of Agent.
        # Put it last among injected messages, immediately before the user's
        # words, so English tools/sources cannot steer a Spanish reply (or the
        # reverse).  context_message marks itself as injected, so later turns
        # never detect the directive instead of the user.
        try:
            from src.reply_language import context_message as _reply_language_message
            _language_msg = _reply_language_message(_spoken_messages)
            if _language_msg:
                if messages and messages[-1].get("role") == "user":
                    messages.insert(len(messages) - 1, _language_msg)
                else:
                    messages.append(_language_msg)
        except Exception:
            logger.debug("Failed to add reply-language context", exc_info=True)

    route_messages = list(messages)
    # Explicit fallback routing must shape from the same route-neutral prompt
    # for every candidate. Running selected-model compaction here would mutate
    # session history before we know which route can answer and would make a
    # later larger-context candidate unable to recover discarded history.
    if defer_context_shaping:
        context_length = await warm_context_length(sess.endpoint_url, sess.model, get_context_length)
        was_compacted = False
    else:
        messages, context_length, was_compacted = await maybe_compact(
            sess, sess.endpoint_url, sess.model, messages, sess.headers, owner=user,
        )
    _before_trim_messages = len(messages)
    _before_trim_tokens = estimate_tokens(messages)
    if not defer_context_shaping:
        messages = trim_for_context(messages, context_length)
    _after_trim_messages = len(messages)
    _after_trim_tokens = estimate_tokens(messages)
    _context_trimmed = _after_trim_messages < _before_trim_messages or _after_trim_tokens < _before_trim_tokens

    return ChatContext(
        preface=preface,
        rag_sources=rag_sources,
        web_sources=web_sources,
        used_memories=used_memories,
        used_memory_ids=used_memory_ids if not _preface_counted_now(_preface_kwargs) else [],
        messages=messages,
        context_length=context_length,
        was_compacted=was_compacted,
        user=user,
        uprefs=uprefs,
        preset=preset,
        preprocessed=preprocessed,
        context_trimmed=_context_trimmed,
        context_messages_before_trim=_before_trim_messages,
        context_messages_after_trim=_after_trim_messages,
        context_tokens_before_trim=_before_trim_tokens,
        context_tokens_after_trim=_after_trim_tokens,
        auto_opened_docs=auto_opened_docs,
        uploaded_files=uploaded_files,
        route_messages=route_messages,
        side_thread_wires=_side_thread_wires,
        behavior_mode=_resolved_mode.id,
    )


def accumulate_token_usage(session_id: str, metrics: dict):
    """Add input/output token counts to the session's running totals."""
    in_t = metrics.get("input_tokens", 0)
    out_t = metrics.get("output_tokens", 0)
    if not (in_t or out_t):
        return
    db = SessionLocal()
    try:
        db_s = db.query(DBSession).filter(DBSession.id == session_id).first()
        if db_s:
            db_s.total_input_tokens = (db_s.total_input_tokens or 0) + in_t
            db_s.total_output_tokens = (db_s.total_output_tokens or 0) + out_t
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _normalize_thinking(text: str) -> str:
    """Wrap inline thinking patterns in <think> tags so they persist on reload.

    Handles:
    - "Thinking Process:" (Qwen3.5)
    - Garbled <think> tags (reasoning before the tag, unclosed tags)
    """
    import re
    if not text:
        return text
    from src.text_helpers import normalize_thinking_markup
    text = normalize_thinking_markup(text)
    reasoning_prefix_re = re.compile(
        r'^\s*(?:thinking(?:\s+process)?\s*:|the user |i need |i should |i will |they are |the question |i can )',
        re.IGNORECASE,
    )
    thinking_prefix_re = re.compile(r'^thinking(?:\s+process)?\s*:\s*', re.IGNORECASE)

    # Handle garbled <think> tags: reasoning text followed by <think> as separator
    # e.g. "The user said...I should respond.\n<think>Hey! What's up?"
    garbled = re.match(
        r'^([\s\S]+?)\n*<think(?:ing)?>\s*([\s\S]*?)(?:</think(?:ing)?>)?\s*$',
        text, re.IGNORECASE
    )
    if garbled:
        before = garbled.group(1).strip()
        after = garbled.group(2).strip()
        # Only treat as garbled if the part before <think> looks like reasoning
        reasoning_starts = (
            'The user ', 'I need ', 'I should ', 'I will ',
            'They are ', 'The question ', 'I can ',
            'Thinking Process', 'Thinking:',
        )
        stripped_before = before.lstrip()
        if any(stripped_before.startswith(p) for p in reasoning_starts) or reasoning_prefix_re.match(stripped_before):
            # Strip "Thinking:" prefix from the thinking content
            stripped_before = thinking_prefix_re.sub('', stripped_before)
            return '<think>' + stripped_before + '</think>\n' + after

    if '<think' in text.lower():
        return text  # already has proper think tags

    # Qwen3.5: "Thinking Process:" or "Thinking:" prefix
    if thinking_prefix_re.match(text.lstrip()):
        # Try clean boundary first
        m = re.match(
            r'^(Thinking(?:\s+Process)?:[\s\S]*?)(\n\n(?=[A-Z]|Hey|Yo|Hi|Sure|I |What|Here|Let|The |This |OK|Ok|Yes|No |So |Well |Thank|Alright|Of course|Absolutely|Great|Hello|As ))',
            text, re.IGNORECASE | re.MULTILINE
        )
        if m:
            think = thinking_prefix_re.sub('', m.group(1)).strip()
            return '<think>' + think + '</think>' + text[m.end()-2:]
        # Fallback: find last non-indented paragraph as reply
        parts = text.split('\n\n')
        for i in range(len(parts) - 1, 0, -1):
            line = parts[i].strip()
            if line and not re.match(r'^[\d*\-\s(]', line) and len(line) > 5:
                think = thinking_prefix_re.sub('', '\n\n'.join(parts[:i])).strip()
                reply = '\n\n'.join(parts[i:])
                return '<think>' + think + '</think>\n\n' + reply
        # Last resort: look for a quoted final response inside the thinking
        # Qwen often drafts the reply as "Option: ..." or * "reply text"
        last_quote = re.findall(r'["\u201c]([^"\u201d]{10,})["\u201d]', text)
        if last_quote:
            reply = last_quote[-1].strip()
            think = thinking_prefix_re.sub('', text).strip()
            return '<think>' + think + '</think>\n\n' + reply
        # Truly no reply found
        think = thinking_prefix_re.sub('', text).strip()
        return '<think>' + think + '</think>'

    # Ordinary prose is not a reasoning channel. In particular, "I will check"
    # is visible progress narration; guessing from it hid whole paragraphs on
    # reload. Only the explicit markers handled above can separate thinking.
    return text


def _extract_thinking_meta(text: str) -> dict | None:
    """Extract thinking content into metadata, return {thinking, reply, time} or None."""
    import re
    if not text:
        return None
    from src.text_helpers import normalize_thinking_markup
    original_text = text
    text = normalize_thinking_markup(text)
    normalized_changed = text != original_text

    # Check for <think> tags (native or injected)
    time_match = re.search(r'<think(?:ing)?\s+time="([\d.]+)"', text)
    think_time = time_match.group(1) if time_match else None
    # Strip time attr for parsing
    clean = re.sub(r'<think(?:ing)?\s+time="[\d.]+"', '<think', text)

    think_match = re.match(r'^[\s]*<think(?:ing)?>([\s\S]*?)</think(?:ing)?>\s*([\s\S]*)', clean, re.IGNORECASE)
    if think_match:
        thinking = think_match.group(1).strip()
        reply = think_match.group(2).strip()
        # Only strip the thinking out into metadata when there's an actual reply
        # left over. If reply is empty (model hit max_tokens inside <think>, or
        # the turn was reasoning-only), keep the raw text as content — otherwise
        # the saved message has empty content and the bubble looks blank on
        # reload. The renderer's processWithThinking still extracts the <think>
        # block visually at display time, so nothing changes for the normal case.
        if thinking and reply:
            return {"thinking": thinking, "reply": reply, "time": think_time}

    # Detect explicitly marked Thinking Process sections only.
    normalized = _normalize_thinking(text)
    if '<think>' in normalized:
        think_match2 = re.match(r'^[\s]*<think(?:ing)?>([\s\S]*?)</think(?:ing)?>\s*([\s\S]*)', normalized, re.IGNORECASE)
        if think_match2:
            thinking = think_match2.group(1).strip()
            reply = think_match2.group(2).strip()
            if thinking and reply:
                return {"thinking": thinking, "reply": reply, "time": think_time}

    if normalized_changed and text.strip() and text.strip() != original_text.strip():
        return {"thinking": "", "reply": text.strip(), "time": think_time}

    return None


def clean_thinking_for_save(content: str, metadata: dict | None = None) -> tuple[str, dict]:
    """Extract thinking from content into metadata. Use for save paths that bypass save_assistant_response."""
    md = dict(metadata) if metadata else {}
    info = _extract_thinking_meta(content)
    if info:
        if info.get("thinking"):
            md["thinking"] = info["thinking"]
        if info.get("time"):
            md["thinking_time"] = info["time"]
        return info["reply"], md
    return content, md


def stamp_behavior_mode_metadata(md: dict, behavior_mode: Optional[str], content: str, owner: Optional[str]) -> None:
    """Shared by `save_assistant_response` and the non-streaming `/api/chat`
    route (which builds its own metadata dict instead of going through that
    helper) so the two paths can't drift on what gets stamped.

    Mutates `md` in place: `metadata["behavior_mode"] = id` when the turn
    used anything other than `"default"`, and `metadata["mode_check"]` on
    top of that when the mode declares checks AND at least one was actually
    run (`check_response(...)["checked"]` non-empty) — a mode with no
    `checks` never gets a hollow `{"checked": [], "violations": []}` stamped
    onto every reply. Best-effort: a lookup/check failure is logged and
    swallowed, never raised — a bad mode id must not break a saved turn.
    """
    if not behavior_mode or behavior_mode == "default":
        return
    md["behavior_mode"] = behavior_mode
    try:
        mode = behavior_modes.get_mode(behavior_mode, owner=owner)
        if mode is not None:
            mode_check = behavior_modes.check_response(mode, content)
            if mode_check.get("checked"):
                md["mode_check"] = mode_check
    except Exception:
        logger.debug("behavior_modes.check_response failed for mode %r", behavior_mode, exc_info=True)


def _stamp_thinking_leak(md: dict, metrics, incognito: bool = False, thinking=None) -> None:
    """Add `thinking_leak_tokens` / `thinking_leak_chars` to the turn's `think_mode`
    record when it was a fast turn (src/thinking_inertia.py, #275). Best effort."""
    try:
        turn = md.get("think_mode")
        if not isinstance(turn, dict) or turn.get("mode") != "fast":
            return
        from src import thinking_inertia
        text = thinking if thinking is not None else md.get("thinking")
        model = md.get("requested_model") or md.get("model")
        if incognito:
            stamp = {k: v for k, v in thinking_inertia.measure(text, metrics).items() if k != "source"}
            stamp = {"thinking_leak_tokens": stamp["tokens"], "thinking_leak_chars": stamp["chars"]}
        else:
            stamp = thinking_inertia.leak_stamp(turn, text, metrics, model)
        md["think_mode"] = {**turn, **stamp}
    except Exception:  # noqa: BLE001
        logger.debug("thinking leak stamp failed", exc_info=True)


def _stamp_tools_offered(md: dict, session_id: str) -> None:
    """OBJ-56 (#327): the tools the agent loop really offered this turn and what they weighed
    (`src/turn_tool_offer.py`), as `metadata["tools_offered"]`. Best effort."""
    if "tools_offered" in md:
        return
    try:
        from src import turn_tool_offer
        offered = turn_tool_offer.take(session_id)
        if offered:
            md["tools_offered"] = offered
    except Exception:  # noqa: BLE001
        logger.debug("tools_offered stamp failed", exc_info=True)


def save_assistant_response(
    sess,
    session_manager,
    session_id: str,
    full_response: str,
    last_metrics: dict | None,
    *,
    character_name: str = None,
    web_sources: list = None,
    rag_sources: list = None,
    research_sources: list = None,
    used_memories: list = None,
    do_research: bool = False,
    tool_events: list = None,
    incognito: bool = False,
    wires: list | None = None,
    behavior_mode: str | None = None,
):
    """Add assistant response to session history.

    Incognito responses are intentionally not added to the session object. The
    session may later be saved by a normal turn, so "in-memory only" is not
    private enough.

    `wires` (CONTRATO_CABLES2 F1) is the side-thread wire snapshot this
    reply was built against (`ChatContext.side_thread_wires` /
    `src.side_threads.inherited_context_with_snapshot`'s second return
    value). When non-empty it is stamped onto the saved message as
    `metadata["side_thread_wires"]` — the record `src.side_threads.
    stale_turns_map` later reads to tell "written against a stale wire"
    apart from "already fresh" — and `src.side_threads.note_wires_used`
    advances each wire's own `source_fingerprint` to match, so `stale`
    resets right after a response that actually used the current version.

    `behavior_mode` (CONTRATO_MODOS) is `ChatContext.behavior_mode` — the id
    `src.behavior_modes.resolve` picked for this turn. When it is anything
    other than `"default"` it is stamped as `metadata["behavior_mode"]`, and
    `src.behavior_modes.check_response` is run against the saved text and
    stamped as `metadata["mode_check"]` — but only when that mode actually
    declares checks to run (`check_response(...)["checked"]` non-empty), so
    a mode with no `checks` (like most built-ins) never adds a hollow
    `{"checked": [], "violations": []}` to every one of its replies.
    `check_response` is a detector: it never changes `full_response` itself.
    """
    md = dict(last_metrics) if last_metrics else {}
    def _model_value(value) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        return value.strip()

    requested_model = _model_value(md.get("requested_model") or md.get("selected_model") or getattr(sess, "model", ""))
    actual_model = _model_value(md.get("model") or md.get("actual_model") or requested_model)
    if requested_model:
        md["requested_model"] = requested_model
    if actual_model:
        md["model"] = actual_model
    if character_name:
        md["character_name"] = character_name
    # H23: which detached run produced this message, so the turn's cost view
    # can be opened for it after a reload (the live `metrics` event already
    # carries the same id as `trace_id`).
    if not incognito and "run_id" not in md:
        try:
            _saved_run = agent_runs.get_run_id(session_id)
            if _saved_run:
                md["run_id"] = _saved_run
        except Exception:  # noqa: BLE001
            pass
    if web_sources:
        md["web_sources"] = web_sources
    if rag_sources:
        md["rag_sources"] = rag_sources
    if research_sources:
        md["research_sources"] = research_sources
    if used_memories:
        md["memories_used"] = used_memories
    if do_research and not research_sources:
        md["research_clarification"] = True
    if tool_events:
        md["tool_events"] = tool_events
    if wires:
        md["side_thread_wires"] = wires
    _stamp_tools_offered(md, session_id)
    # The reasoning mode this turn really ran with (chat_routes stamps it on the
    # session before the turn); the next turn's Auto reads it (OBJ-58, #227).
    _turn_mode = getattr(sess, "_turn_think_mode", None)
    if isinstance(_turn_mode, dict) and _turn_mode.get("mode") and "think_mode" not in md:
        md["think_mode"] = {k: v for k, v in _turn_mode.items() if v is not None}
    try:
        sess._turn_think_mode = None
    except Exception:  # noqa: BLE001
        pass

    # Extract thinking into metadata (don't pollute message content with <think> tags)
    _think_info = _extract_thinking_meta(full_response)
    if _think_info:
        if _think_info.get("thinking"):
            md["thinking"] = _think_info["thinking"]
        if _think_info.get("time"):
            md["thinking_time"] = _think_info.get("time")
        _content = _think_info["reply"]
    else:
        _content = full_response
    _stamp_thinking_leak(md, last_metrics, incognito)

    # A round whose entire text is the synthetic (or legacy) untrusted-context
    # boundary marker is never a real answer — a local model on Ollama has
    # been seen parroting it back verbatim as the whole completion. Strip it
    # here too (agent_loop already retries live, but any path that reaches
    # save_assistant_response directly must not persist the marker either),
    # so the person never sees `<<faustus_ctx_ack>>` in their history.
    from src.llm_core import strip_reference_context_echo
    _content = strip_reference_context_echo(_content)

    stamp_behavior_mode_metadata(md, behavior_mode, _content, getattr(sess, "owner", None))

    # CONTRATO_CONECTORES F2.4: advisory only, never a fallback — if this
    # chat cannot use tools at all AND has an explicit connector selection,
    # say so on the reply instead of leaving a silent no-op. Never changes
    # `sess.model`/`sess.endpoint_url`.
    try:
        from src.connector_policy import tool_support_notice
        _notice = tool_support_notice(
            session_id, getattr(sess, "endpoint_url", None), getattr(sess, "owner", None),
        )
        if _notice:
            md["notice"] = _notice
    except Exception:
        logger.debug("tool_support_notice failed for session %s", session_id, exc_info=True)

    if incognito:
        _append_incognito_message(session_id, "assistant", _content, md)
        return None
    _saved_reply = ChatMessage("assistant", _content, metadata=md)
    sess.add_message(_saved_reply)

    from core.database import update_session_last_accessed
    update_session_last_accessed(session_id)
    session_manager.save_sessions()

    # Mobile lot M-A: a turn just landed its final assistant text. This is
    # the single place every `/api/chat_stream` finalization branch (normal
    # completion, image generation, the various error-recovery paths) ends
    # up, so it is the one hook point that fires exactly once per turn
    # regardless of which branch produced the reply. Never for incognito
    # (already returned above) — a private chat has no business waking a
    # phone notification. Best-effort: emit() never raises.
    # Nor for a turn an app, a task or a job asked for: nobody is waiting for
    # it, and an app that asks every minute would ring the phone every minute.
    try:
        from src import notifications as _notifications
        from src.session_origin import is_machine
        if not is_machine(session_id):
            _notifications.emit(
                "turn_finished",
                owner=getattr(sess, "owner", None),
                title=getattr(sess, "name", "") or "Chat",
                body=_content,
                session_id=session_id,
            )
    except Exception:
        logger.debug("notifications.emit(turn_finished) failed", exc_info=True)

    # #268: the turn's receipt on the family Hub's bus (`faustus.turn.completed`,
    # counters only - never the text). Fire-and-forget on a daemon thread; the
    # persisted-turn path above is the only place it can come from, so it is
    # emitted once per saved reply and never for incognito (returned earlier).
    try:
        from src import turn_receipt as _turn_receipt
        # The identity comes from the message object just persisted, never
        # from the end of the shared history: another message can be added
        # between the save and this point (#268 review).
        _receipt_msg_md = getattr(_saved_reply, "metadata", None)
        _turn_receipt.emit_turn_receipt(
            session_id,
            (_receipt_msg_md or {}).get("_db_id") if isinstance(_receipt_msg_md, dict) else None,
            md,
            incognito=incognito,
            owner=getattr(sess, "owner", None),
        )
    except Exception:
        logger.debug("turn receipt dispatch failed", exc_info=True)

    # Post-turn automation, all best-effort and never blocking the reply:
    # lifecycle hooks (`turn_end`, src/lifecycle_hooks.py — side effects and
    # the run log only, there is no prompt left to inject into) and the
    # background instinct extraction (src/instincts.py). Incognito turns
    # returned above, so this only ever runs for a persisted turn.
    try:
        _post_turn_owner = getattr(sess, "owner", None)
        _post_turn_history = [
            m for m in (sess.get_context_messages() or []) if isinstance(m, dict)
        ]
        _post_turn_last_user = next(
            (str(m.get("content") or "") for m in reversed(_post_turn_history)
             if m.get("role") == "user" and isinstance(m.get("content"), str)),
            "",
        )
        try:
            from services.projects import project_context_for_session
            _post_turn_ctx = project_context_for_session(session_id, _post_turn_owner)
            _post_turn_workspace = _post_turn_ctx.workspace or None
            _post_turn_project_id = _post_turn_ctx.project_id or ""
            _post_turn_project_name = _post_turn_ctx.project_name or ""
        except Exception:
            _post_turn_workspace, _post_turn_project_id, _post_turn_project_name = None, "", ""

        async def _post_turn_automation():
            try:
                from src import lifecycle_hooks as _hooks
                await _hooks.run_async("turn_end", {
                    "session_id": session_id,
                    "workspace": _post_turn_workspace,
                    "user_message": _post_turn_last_user,
                })
            except Exception:
                logger.debug("[lifecycle_hooks] turn_end run failed", exc_info=True)
            # Harness refinement (src/harness_refinement/): queue this turn for the
            # background proposer. Off by default; when off this is one setting
            # read. It only ever queues: the proposer runs on its own thread, after
            # the model guard, and what it produces is a pending proposal.
            try:
                from src.harness_refinement import runner as _harness_runner
                _harness_runner.maybe_queue_after_turn(session_id, _post_turn_owner)
            except Exception:
                logger.debug("[harness_refinement] queueing failed", exc_info=True)
            # Fix memory (src/fix_memory.py): remember what this turn changed and
            # how it was verified, before the instincts branch may return early.
            if not _post_turn_owner:
                return
            try:
                from src import fix_memory
                await fix_memory.record_from_turn(
                    _post_turn_owner,
                    project_key=fix_memory.project_key(_post_turn_workspace, _post_turn_project_id),
                    user_message=_post_turn_last_user,
                    tool_events=list(tool_events or []),
                    harness_meta=md,
                    workspace=_post_turn_workspace or "",
                )
            except Exception:
                logger.debug("[fix_memory] record_from_turn failed", exc_info=True)
            try:
                if not _post_turn_owner:
                    return
                from src.instincts import extract_from_turn, project_key, should_extract, should_offer
                _tool_count = len(tool_events or [])
                _round_texts = md.get("round_texts")
                _round_count = (
                    len(_round_texts) if isinstance(_round_texts, list)
                    else int(md.get("round_count") or 0)
                )
                if not should_extract(_round_count, _tool_count, _post_turn_last_user):
                    return
                # With approval on, only long turns are worth a proposal.
                if not should_offer(_tool_count):
                    return
                history = [
                    {"role": m.get("role"), "content": m.get("content")}
                    for m in _post_turn_history
                    if isinstance(m.get("content"), str)
                ]
                from src import memory_journal
                with memory_journal.attribution(session_id=session_id, source="instinct_extractor",
                                                turn_id=md.get("turn_id")):
                    await extract_from_turn(
                        _post_turn_owner, session_id, history,
                        project=project_key(_post_turn_workspace, _post_turn_project_id),
                        project_name=_post_turn_project_name,
                        workspace=_post_turn_workspace,
                    )
            except Exception:
                logger.debug("[instincts] extract_from_turn failed", exc_info=True)

        try:
            _post_turn_task = asyncio.get_running_loop().create_task(
                _post_turn_automation()
            )
            # Adopt so ASGI shutdown can drain before closing the LLM HTTP pool (#1093).
            try:
                from app import background_supervisor as _bg_sup
                _bg_sup.adopt(_post_turn_task, name="post-turn-automation")
            except Exception:
                logger.debug("post-turn adopt failed", exc_info=True)
        except RuntimeError:
            import threading as _threading
            from src import owned_loop as _owned_loop
            _threading.Thread(
                target=lambda: _owned_loop.run(_post_turn_automation()), daemon=True
            ).start()
    except Exception:
        logger.debug("post-turn automation dispatch failed", exc_info=True)

    if wires:
        try:
            from src.side_threads import note_wires_used
            note_wires_used(wires)
        except Exception:
            logger.debug("side_threads.note_wires_used failed", exc_info=True)

    # Return the persisted message's DB id so the stream can wire it onto the
    # freshly-rendered bubble — lets the user edit/delete a just-streamed reply
    # without reloading.
    try:
        _last = sess.history[-1]
        _meta = getattr(_last, "metadata", None)
        if isinstance(_meta, dict):
            return _meta.get("_db_id")
    except (IndexError, AttributeError):
        pass
    return None


def last_finish_reason(metrics: dict | None) -> str:
    """The provider's finish_reason for a turn, from the metrics an agent turn
    carries (`harness.finish_reasons`, one per round; the last round counts) or
    a plain `finish_reason`. '' when it was never reported."""
    try:
        md = metrics if isinstance(metrics, dict) else {}
        reasons = (md.get("harness") or {}).get("finish_reasons") if isinstance(md.get("harness"), dict) else None
        if isinstance(reasons, (list, tuple)):
            for item in reversed(reasons):
                if item:
                    return str(item).strip().lower()
        return str(md.get("finish_reason") or "").strip().lower()
    except Exception:  # noqa: BLE001
        return ""


def save_empty_answer_record(
    sess,
    session_manager,
    session_id: str,
    last_metrics: dict | None,
    *,
    thinking: str = "",
    thinking_time: float | None = None,
    finish_reason: str | None = None,
    stopped: bool = False,
    paused: bool = False,
    incognito: bool = False,
) -> Optional[dict[str, Any]]:
    """Keep a durable record of a turn that reasoned but never answered.

    A turn whose provider streamed only reasoning (typically `finish_reason`
    "length": the budget went on thinking), or that the person stopped while it
    was still reasoning, has no final text, so `save_assistant_response` is
    never reached and nothing would remain of it. The next turn's Auto could not
    tell that a deep pass had just been spent for nothing (OBJ-58, #227).

    This saves an assistant message with EMPTY content - no text is invented as
    if the model had said it - whose metadata says what happened:
    `empty_answer: true`, `empty_answer_reason` (`length` | `paused` |
    `stopped` | `other`), `finish_reason`, the reasoning (`thinking`) and the
    `think_mode` the turn ran with. The prompt never carries it
    (`Session.get_context_messages` leaves it out); the history keeps it, Studio
    shows the reasoning with a short note, and `src.think_mode.prior_signals`
    reads it.

    Nothing is saved for an incognito session (nothing new may persist there),
    nor for a turn that neither reasoned nor ran out of tokens (a plain empty
    reply keeps its old behaviour) unless the person paused it: then the record
    is what says, after a reload, why nothing follows their message. Best effort: a failure is logged and
    swallowed. Returns `{"id", "reason"}` when a row was saved, else None.
    """
    turn_mode = getattr(sess, "_turn_think_mode", None)
    try:
        sess._turn_think_mode = None  # the record belongs to one turn only
    except Exception:  # noqa: BLE001
        pass
    fr = str(finish_reason or "").strip().lower()
    reasoned = bool(str(thinking or "").strip())
    if incognito or not (reasoned or paused or fr == "length"):
        return None
    try:
        md = dict(last_metrics) if last_metrics else {}
        requested_model = str(md.get("requested_model") or md.get("selected_model") or getattr(sess, "model", "") or "").strip()
        actual_model = str(md.get("model") or md.get("actual_model") or requested_model).strip()
        if requested_model:
            md["requested_model"] = requested_model
        if actual_model:
            md["model"] = actual_model
        if "run_id" not in md:
            try:
                _run = agent_runs.get_run_id(session_id)
                if _run:
                    md["run_id"] = _run
            except Exception:  # noqa: BLE001
                pass
        reason = "paused" if paused else "length" if fr == "length" else ("stopped" if stopped else "other")
        md["empty_answer"] = True
        md["empty_answer_reason"] = reason
        if fr:
            md["finish_reason"] = fr
        elif stopped:
            md["finish_reason"] = "stopped"
        if stopped:
            md["stopped"] = True
        if paused:
            md["paused"] = True
        if isinstance(turn_mode, dict) and turn_mode.get("mode") and "think_mode" not in md:
            md["think_mode"] = {k: v for k, v in turn_mode.items() if v is not None}
        _stamp_thinking_leak(md, last_metrics, False, thinking=thinking)
        _stamp_tools_offered(md, session_id)
        if reasoned and not md.get("thinking"):
            md["thinking"] = str(thinking).strip()
        if thinking_time and not md.get("thinking_time"):
            md["thinking_time"] = thinking_time
        _row = ChatMessage("assistant", "", metadata=md)
        sess.add_message(_row)
        from core.database import update_session_last_accessed
        update_session_last_accessed(session_id)
        session_manager.save_sessions()
        return {"id": (getattr(_row, "metadata", None) or {}).get("_db_id"), "reason": reason, "finish_reason": fr}
    except Exception:  # noqa: BLE001
        logger.debug("empty-answer record failed for session %s", session_id, exc_info=True)
        return None


def _is_session_stream_active(session_id: str) -> bool:
    """Best-effort check for "is a chat completion currently streaming for
    this session?" — used to keep background extraction from overlapping a
    main completion and competing for the local backend's processing slots
    (issue #2927). Lazily imports the route module's live registry to avoid
    a circular import (chat_routes imports this module at load time)."""
    try:
        from routes import chat_routes as _cr
        return session_id in getattr(_cr, "_active_streams", {})
    except Exception:
        return False


async def _run_extraction_jobs_sequentially(session_id: str, jobs: list, max_wait_s: float = 120.0):
    """Run queued background-extraction coroutines one at a time, only once
    no chat completion is actively streaming for this session.

    As diagnosed in issue #2927, firing memory/skill extraction concurrently
    with the main chat completion (or with each other) makes them compete for
    the local backend's limited processing slots, evicting the main
    conversation's cached KV-cache checkpoint and forcing a full prompt
    re-evaluation on the next turn. Waiting for the stream to go idle and then
    running the jobs strictly in sequence keeps at most one "side" request in
    flight against the backend at any time, and never alongside the user's
    own conversation.
    """
    # Wait for the triggering turn's own stream to finish winding down (it
    # almost always already has by the time this task gets scheduled — this
    # is a small safety margin, not the primary mechanism).
    waited = 0.0
    poll = 0.25
    while _is_session_stream_active(session_id) and waited < max_wait_s:
        await asyncio.sleep(poll)
        waited += poll

    for name, job in jobs:
        # Re-check before each job: a fast follow-up message from the user
        # may have started a new stream for this session while we waited.
        waited = 0.0
        while _is_session_stream_active(session_id) and waited < max_wait_s:
            await asyncio.sleep(poll)
            waited += poll
        try:
            await job
        except Exception:
            logger.warning("[bg-extract] %s extraction job failed for session %s", name, session_id, exc_info=True)


async def _journal_attributed(coro, **attribution):
    """Run a background memory writer with its changes attributed to the
    session that triggered it (journal of memory changes, #242)."""
    from src import memory_journal
    with memory_journal.attribution(**attribution):
        return await coro


def run_post_response_tasks(
    sess,
    session_manager,
    session_id: str,
    message: str,
    full_response: str,
    last_metrics: dict | None,
    uprefs: dict,
    memory_manager,
    memory_vector,
    webhook_manager,
    *,
    incognito: bool = False,
    compare_mode: bool = False,
    character_name: str = None,
    agent_rounds: int = 0,
    agent_tool_calls: int = 0,
    skills_manager=None,
    owner: str = None,
    extract_skills: bool = True,
    allow_background_extraction: bool = True,
    no_memory: bool = False,
):
    """Fire background tasks after a completed response: memory extraction, webhooks, auto-name, skill extraction.

    `no_memory` is the turn's own "skip memory" request (the composer's switch,
    a voice session with the brain off): such a turn is not mined for memories.

    Memory/skill extraction are queued to run *sequentially*, after the main
    completion stream for this session has fully wound down — never
    concurrently with it or with each other. As diagnosed in issue #2927,
    firing these "side" LLM calls in parallel with the main chat completion
    makes them compete for the local backend's limited processing slots
    (llama.cpp defaults to 4), evicting the main conversation's cached
    checkpoint and forcing a full prompt re-evaluation on the next turn. By
    the time this function runs the main response is already saved, but the
    extraction calls themselves are still async — queuing them through
    ``_queue_background_extraction`` keeps them from overlapping the *next*
    turn's request too.
    """
    _extraction_jobs: list = []
    # A turn a procedure answered by itself (src/procedures/turn.py) spends no model afterwards either.
    _without_model = bool((last_metrics or {}).get("procedure")) and not (last_metrics or {}).get("total_tokens")
    allow_background_extraction = allow_background_extraction and not _without_model
    if allow_background_extraction:
        # What an app or a job asks for is not the person's life nor their way
        # of working: nothing to remember from it, and no model call to look.
        from src.session_origin import is_machine
        allow_background_extraction = not is_machine(session_id)

    # Memory extraction — only every 4th message pair to avoid excess LLM calls
    _msg_count = len(sess.history) if hasattr(sess, 'history') else 0
    _should_extract = (_msg_count >= 4) and (_msg_count % 4 == 0)
    if (allow_background_extraction and not incognito and not no_memory and not compare_mode
            and _should_extract and uprefs.get("auto_memory", True)):
        from services.memory.memory_extractor import extract_and_store
        from src.task_endpoint import resolve_task_endpoint
        t_url, t_model, t_headers = resolve_task_endpoint(
            sess.endpoint_url, sess.model, sess.headers, owner=owner,
        )
        _extraction_jobs.append(("memory", _journal_attributed(extract_and_store(
            sess, memory_manager, memory_vector,
            t_url, t_model, t_headers,
        ), session_id=session_id, source="memory_extractor",
            turn_id=(last_metrics or {}).get("turn_id") if isinstance(last_metrics, dict) else None)))

    # Skill extraction from complex agent runs. Only when the user actually
    # chose agent mode — not a chat we auto-escalated for a notes/calendar
    # intent, and never in incognito/compare.
    auto_skills_enabled = bool(uprefs.get("auto_skills", True))
    # Quiet by default — full gate/dispatch/start trace runs at DEBUG so
    # users can re-enable diagnostics with LOG_LEVEL=DEBUG when something
    # silently breaks. INFO-level only shows the outcome inside
    # maybe_extract_skill (Auto-extracted / dropped / failed).
    logger.debug(
        "[skill-extract] gate: extract_skills=%s auto_skills=%s incognito=%s "
        "compare=%s rounds=%d tools=%d skills_manager=%s",
        extract_skills, auto_skills_enabled, incognito, compare_mode,
        agent_rounds, agent_tool_calls, "set" if skills_manager else "MISSING",
    )
    if (
        extract_skills
        and allow_background_extraction
        and auto_skills_enabled
        and not incognito
        and not compare_mode
        and (agent_rounds >= 2 or agent_tool_calls >= 2)
    ):
        if skills_manager is None:
            logger.warning(
                "[skill-extract] gate PASSED but skills_manager is None — "
                "extraction skipped. (Bug: caller didn't pass skills_manager.)"
            )
        else:
            from services.memory.skill_extractor import maybe_extract_skill
            from src.task_endpoint import resolve_task_endpoint
            s_url, s_model, s_headers = resolve_task_endpoint(
                sess.endpoint_url, sess.model, sess.headers, owner=owner,
            )
            logger.debug("[skill-extract] dispatching extractor (model=%s)", s_model)
            _extraction_jobs.append(("skill", maybe_extract_skill(
                sess, skills_manager,
                s_url, s_model, s_headers,
                agent_rounds, agent_tool_calls,
                owner=owner,
            )))

    if _extraction_jobs:
        _spawn_bg(_run_extraction_jobs_sequentially(session_id, _extraction_jobs))

    # Token accumulation
    if last_metrics:
        accumulate_token_usage(session_id, last_metrics)

    # Webhook
    if webhook_manager and not compare_mode:
        webhook_manager.fire_and_forget("chat.completed", {
            "session_id": session_id, "model": sess.model,
            "user_message": message, "response": full_response[:2000],
        })

    # Auto-name
    if needs_auto_name(sess.name):
        if _without_model:
            session_manager.update_session_name(sess.id, " ".join(str(message or "").split())[:60] or sess.name)
        else:
            _spawn_bg(auto_name_session(session_manager, sess))
