"""
model_context.py

Query and cache model context window sizes from OpenAI-compatible APIs.
Provides token estimation for context usage tracking.
"""

import asyncio
import ipaddress
import logging
import os
import sys
import threading
from typing import Dict, List, Optional, Tuple

from urllib.parse import urlparse

import time

import httpx

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}
_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

# Tailscale uses the CGNAT range 100.64.0.0/10, NOT all of 100.0.0.0/8.
# A bare "100." prefix would classify public addresses (e.g. AWS ranges
# under 100.x outside the CGNAT block) as local; routes/model_routes.py
# already narrows this the same way for endpoint classification.
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _in_tailscale_range(host: str) -> bool:
    try:
        return ipaddress.ip_address(host) in _TAILSCALE_CGNAT
    except ValueError:
        return False


def _is_private_ip_literal(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in network for network in _PRIVATE_NETWORKS)


def _normalize_base_for_compare(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/models", "/completions", "/v1/messages"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url


def _configured_endpoint_kind(url: str) -> Optional[str]:
    """Return configured endpoint kind for a chat/base URL when available."""
    target = _normalize_base_for_compare(url)
    if not target:
        return None
    if "core.database" not in sys.modules:
        return None
    try:
        from core.database import SessionLocal, ModelEndpoint
        from src import endpoint_table
        for ep in endpoint_table.rows(SessionLocal, ModelEndpoint):
            if not ep.is_enabled:
                continue
            base = _normalize_base_for_compare(ep.base_url or "")
            if not base:
                continue
            if target != base and not target.startswith(base + "/"):
                continue
            kind = (ep.endpoint_kind or "auto").strip().lower()
            if kind in ("local", "api", "proxy"):
                return kind
            if ep.has_api_key:
                parsed = urlparse(base)
                host = (parsed.hostname or "").lower()
                path = (parsed.path or "").rstrip("/")
                if parsed.port != 11434 and "ollama" not in host and (path.endswith("/v1") or "/openai" in path):
                    return "proxy"
            return "auto"
    except Exception:
        return None


def is_local_endpoint(url: str) -> bool:
    """Check if URL points to a local/private/tailscale address."""
    kind = _configured_endpoint_kind(url)
    if kind in ("api", "proxy"):
        return False
    if kind == "local":
        return True
    try:
        host = urlparse(url).hostname or ""
        return host in _LOCAL_HOSTS or _is_private_ip_literal(host) or _in_tailscale_range(host)
    except Exception:
        return False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_CONTEXT = 128000
REQUEST_TIMEOUT = 5

# Known context windows for major API models (used as fallback when /models
# endpoint doesn't report context_length).
# Substring matching — use the shortest unique prefix so variants get caught.
KNOWN_CONTEXT_WINDOWS = {
    # --- Anthropic ---
    'claude-sonnet-4-5': 200000,
    'claude-sonnet-4-6': 200000,
    'claude-sonnet-4': 200000,
    'claude-opus-4': 200000,
    'claude-haiku-4': 200000,
    'claude-haiku-3-5': 200000,
    'claude-3-5-sonnet': 200000,
    'claude-3-5-haiku': 200000,
    'claude-3-opus': 200000,
    'claude-3-sonnet': 200000,
    'claude-3-haiku': 200000,

    # --- OpenAI ---
    'gpt-5': 400000,
    'gpt-4.1': 1047576,
    'gpt-4.1-mini': 1047576,
    'gpt-4.1-nano': 1047576,
    'gpt-4o': 128000,
    'gpt-4o-mini': 128000,
    'gpt-4-turbo': 128000,
    'gpt-4': 8192,
    'gpt-3.5-turbo': 16385,
    'o1': 200000,
    'o1-mini': 128000,
    'o1-pro': 200000,
    'o3': 200000,
    'o3-mini': 200000,
    'o4-mini': 200000,

    # --- DeepSeek ---
    'deepseek-chat': 64000,
    'deepseek-coder': 64000,
    'deepseek-reasoner': 64000,
    'deepseek-r1': 64000,
    'deepseek-v3': 64000,
    'deepseek-v2': 64000,

    # --- Google ---
    'gemini-2.5-pro': 1048576,
    'gemini-2.5-flash': 1048576,
    'gemini-2.0-flash': 1048576,
    'gemini-1.5-pro': 1048576,
    'gemini-1.5-flash': 1048576,
    'gemma-4': 262144,
    'gemma-3': 128000,
    'gemma-2': 8192,

    # --- Mistral ---
    'mistral-large': 128000,
    'mistral-medium': 32000,
    'mistral-small': 32000,
    'mistral-nemo': 128000,
    'mistral-7b': 32000,
    'mixtral': 32000,
    'codestral': 32000,
    'pixtral': 128000,

    # --- xAI ---
    'grok-4': 131072,
    'grok-3': 131072,
    'grok-2': 131072,

    # --- Meta / Llama ---
    'llama-4': 1048576,
    'llama-3.3': 131072,
    'llama-3.2': 131072,
    'llama-3.1': 131072,
    'llama-3': 131072,

    # --- Qwen ---
    # Flash-Next's native window, distinct from the generic Qwen3 family.
    # Source: https://huggingface.co/Qwen/Qwen3.8-Flash-Next
    'qwen3.8-flash-next': 262144,
    'qwen3': 131072,
    'qwen2.5': 131072,
    'qwen2': 32768,
    'qwq': 32768,

    # --- Cohere ---
    'command-r-plus': 128000,
    'command-r': 128000,
    'command-a': 256000,

    # --- Perplexity ---
    'sonar-pro': 200000,
    'sonar': 128000,

    # --- MiniMax ---
    'minimax': 1000000,

    # --- Moonshot / Kimi ---
    'moonshot': 128000,
    'kimi': 128000,

    # --- Microsoft ---
    'phi-4': 16000,
    'phi-3': 128000,

    # --- Nvidia ---
    'nemotron': 131072,

    # --- Yi ---
    'yi-large': 32768,
    'yi-1.5': 16384,

    # --- 01.ai ---
    'yi-lightning': 16384,

    # --- Nous ---
    'hermes': 131072,
    'nous-hermes': 131072,

    # --- Xiaomi ---
    'mimo-v2.5-pro': 1048576,
    'mimo-v2.5': 1048576,

    # --- Open community ---
    'dolphin': 32768,
    'mythomax': 4096,
    'wizard': 32768,
    'openchat': 8192,
    'solar': 32768,
}

# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------
_context_cache: Dict[Tuple[str, str], Tuple[int, bool]] = {}

# Local endpoints are re-queried because they can restart with another window,
# but one turn asks several times within a few seconds; against a server that
# is down every ask paid a refused connect (~2 s on Windows each). Remember a
# local answer this long, then ask again.
LOCAL_CONTEXT_TTL_S = 5.0
_local_context_recent: Dict[Tuple[str, str], Tuple[int, bool, float]] = {}


# The last answer per (endpoint, model), whatever it was. A probe is a blocking HTTP call (5 s timeout) and the
# window is asked for on the event loop once per round of a turn; on the loop an expired answer is served from
# here while a thread asks again, so the loop never waits for the network (task #1725).
_last_seen: Dict[Tuple[str, str], Tuple[int, bool]] = {}
_refreshing: set = set()
_refresh_lock = threading.Lock()


def clear_context_caches() -> None:
    """Forget every remembered context window (remote and recent local)."""
    _context_cache.clear()
    _local_context_recent.clear()
    _last_seen.clear()


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _refresh_in_background(endpoint_url: str, model: str) -> None:
    """Ask for the window again in a worker thread (one per endpoint and model at a time)."""
    key = (endpoint_url, model)
    with _refresh_lock:
        if key in _refreshing:
            return
        _refreshing.add(key)

    def run() -> None:
        try:
            _get_context_length_cached(endpoint_url, model)
        except Exception:  # noqa: BLE001 - the old answer stays
            logger.debug("background context-length refresh failed", exc_info=True)
        finally:
            with _refresh_lock:
                _refreshing.discard(key)

    threading.Thread(target=run, name="context-length-refresh", daemon=True).start()


async def warm_context_length(endpoint_url: str, model: str, getter=None) -> int:
    """`get_context_length` for a coroutine: the first answer for an endpoint and model is fetched in a thread,
    so the event loop is not held while the endpoint is probed. Later calls are served from memory.
    `getter` is the caller's own `get_context_length` (default: this module's)."""
    getter = getter or get_context_length
    key = (endpoint_url, model)
    if key in _last_seen or key in _context_cache:
        return getter(endpoint_url, model)  # on the loop: stale-while-revalidate, never a probe
    return await asyncio.to_thread(getter, endpoint_url, model)


def _probe_host_dead(url: str) -> bool:
    """True while `llm_core`'s shared dead-host cooldown or the probe back-off
    for refused connections (`src.probe_backoff`) covers `url`."""
    try:
        from src import probe_backoff
        return bool(probe_backoff.should_skip(url))
    except Exception:  # noqa: BLE001 -- the cooldown is an optimisation
        return False


def _probe_failed(url: str, exc: Exception) -> None:
    """Feed the shared cooldown when a probe found nobody answering."""
    try:
        from src import probe_backoff
        probe_backoff.note_failure(url, exc)
    except Exception:  # noqa: BLE001
        pass
    if isinstance(exc, (OSError, ConnectionError, httpx.ConnectError, httpx.TimeoutException)) \
            or "onnect" in str(exc) or "imeout" in str(exc):
        try:
            from src.llm_core import _mark_host_dead
            _mark_host_dead(url)
        except Exception:  # noqa: BLE001
            pass


def _get_context_length_cached(endpoint_url: str, model: str) -> Tuple[int, bool]:
    """Return (context_length, known). ``known`` is False only when the value is a
    bare DEFAULT_CONTEXT fallback (no endpoint report and not in the known table)."""
    configured_kind = _configured_endpoint_kind(endpoint_url)
    is_local = is_local_endpoint(endpoint_url)
    # Key on (endpoint_url, model): the same model id can be served by two
    # different remote endpoints with different real context windows (e.g. a
    # capped proxy vs. the full provider), so caching by model id alone would
    # serve one endpoint's window for the other (issue #2603).
    cache_key = (endpoint_url, model)
    if not is_local and cache_key in _context_cache:
        return _context_cache[cache_key]
    if is_local:
        recent = _local_context_recent.get(cache_key)
        if recent and time.monotonic() - recent[2] < LOCAL_CONTEXT_TTL_S:
            return recent[0], recent[1]

    if _on_event_loop() and cache_key in _last_seen:
        # Expired, and this is the event loop: serve the last answer and let a thread refresh it.
        _refresh_in_background(endpoint_url, model)
        return _last_seen[cache_key]

    ctx, known = _query_context_length(endpoint_url, model)
    _last_seen[cache_key] = (ctx, known)
    if is_local:
        _local_context_recent[cache_key] = (ctx, known, time.monotonic())
    # Only cache non-default values to allow retry on next request.
    # Local endpoints can restart with a different --max-model-len while keeping
    # the same model id, so always re-query them instead of serving stale cache.
    if not is_local and (ctx != DEFAULT_CONTEXT or configured_kind in ("api", "proxy")):
        _context_cache[cache_key] = (ctx, known)
    logger.info(f"Context length for {model}: {ctx}")
    return ctx, known


def get_context_length(endpoint_url: str, model: str) -> int:
    """Get the context window size for a model.

    Queries /v1/models on the endpoint and looks for context_length
    or context_window fields. Caches result per (endpoint, model).
    Falls back to DEFAULT_CONTEXT if unavailable.
    """
    return _get_context_length_cached(endpoint_url, model)[0]


def get_context_length_known(endpoint_url: str, model: str) -> Tuple[int, bool]:
    """Like ``get_context_length`` but also returns whether the window was actually
    discovered (endpoint-reported or in the known-models table) rather than the bare
    DEFAULT_CONTEXT fallback. Callers that *scale* a budget off the window must not
    trust an unknown value — a fallback 128K isn't proof the model holds 128K
    (review on #4122)."""
    return _get_context_length_cached(endpoint_url, model)


def budget_context_for_model(endpoint_url: str, model: str, *, fallback: int = 0) -> int:
    """Context window to scale the agent input budget against.

    Returns the *freshly discovered* window when it was actually proven
    (endpoint-reported / known table), else 0 so auto-scaling stays conservative.
    Crucially this binds the ``known`` flag to the value it proves — callers must
    not pair this flag with a context length from a *different* lookup (a stale
    local re-query, or a caller that didn't pass one), which would budget off an
    unproven number (review on #4122). On probe error, returns ``fallback`` (the
    caller's best-known value) to preserve prior behaviour."""
    try:
        ctx, known = get_context_length_known(endpoint_url, model)
        return ctx if known else 0
    except Exception:
        return fallback


#: How old a proven window may be for a turn to use it while it is asked again.
STALE_CONTEXT_OK_S = 300.0


def turn_context_for_model(endpoint_url: str, model: str, *, fallback: int = 0) -> int:
    """`budget_context_for_model` for a request being prepared.

    That runs in a worker thread, where an answer older than a few seconds is
    asked again on the spot: two calls to the model server before every other
    turn. Here a window proven a moment ago is used and asked again meanwhile;
    a server restarted with another window is known from the next request on."""
    key = (endpoint_url, model)
    recent = _local_context_recent.get(key)
    if recent and recent[1] and time.monotonic() - recent[2] < STALE_CONTEXT_OK_S:
        if time.monotonic() - recent[2] >= LOCAL_CONTEXT_TTL_S:
            _refresh_in_background(endpoint_url, model)
        return recent[0]
    return budget_context_for_model(endpoint_url, model, fallback=fallback)


def _lookup_known(model: str) -> Optional[int]:
    """Check known context windows by substring match.

    Picks the LONGEST matching key so a short key never shadows a more specific
    one. Without this, 'o1' (200k) precedes 'o1-mini' (128k) in the table and a
    first-match return would report o1-mini's window as 200k.
    """
    name = model.lower()
    basename = name.split("/")[-1] if "/" in name else name
    basename = basename.split(":")[0]  # strip :free, :extended etc.
    best_key: Optional[str] = None
    best_ctx: Optional[int] = None
    for key, ctx in KNOWN_CONTEXT_WINDOWS.items():
        if key in basename or key in name:
            if best_key is None or len(key) > len(best_key):
                best_key, best_ctx = key, ctx
    return best_ctx


def _model_ctx_from_entry(m: dict) -> Optional[int]:
    """Extract a positive context window from one /models catalog entry.

    Checks the common top-level fields first, then a nested meta/model_extra
    object. Returns None when no positive window is reported.
    """
    if not isinstance(m, dict):
        return None
    for field in (
        "context_length",
        "context_window",
        "max_model_len",
        "max_context_length",
        "max_seq_len",
    ):
        val = m.get(field)
        if val and isinstance(val, (int, float)) and val > 0:
            return int(val)
    meta = m.get("meta") or m.get("model_extra") or {}
    if isinstance(meta, dict):
        # n_ctx is the actual serving context (set via -c flag in llama.cpp)
        for field in ("n_ctx", "context_length", "context_window", "max_model_len"):
            val = meta.get(field)
            if val and isinstance(val, (int, float)) and val > 0:
                return int(val)
    return None


# Per-endpoint cache of the {model_id: context_length} map parsed from a
# proxy/api catalog. api/proxy endpoints skip the /models download on every
# lookup because a large catalog is expensive; caching the whole map lets us
# pay that download at most once per endpoint instead of once per model.
_catalog_ctx_cache: Dict[str, Dict[str, int]] = {}


def _proxy_catalog_context(endpoint_url: str, model: str) -> Optional[int]:
    """Context window for a model read from the endpoint's /models catalog.

    Fetches the catalog once per endpoint and caches the full id->context map,
    so an api/proxy endpoint serving a model that isn't in KNOWN_CONTEXT_WINDOWS
    (e.g. a new OpenRouter model) still reports its real window instead of the
    bare default. Returns None when the catalog can't be read or doesn't list a
    positive window for the model.
    """
    cat = _catalog_ctx_cache.get(endpoint_url)
    if cat is None:
        from src.endpoint_resolver import build_models_url
        try:
            r = httpx.get(build_models_url(endpoint_url), timeout=REQUEST_TIMEOUT)
        except Exception as e:
            logger.debug(f"Failed to fetch proxy catalog for context length: {e}")
            return None
        if not r.is_success:
            return None
        cat = {}
        try:
            for m in (r.json().get("data") or []):
                mid = m.get("id") if isinstance(m, dict) else None
                ctx = _model_ctx_from_entry(m) if mid else None
                if mid and ctx:
                    cat[mid] = ctx
        except Exception as e:
            logger.debug(f"Failed to parse proxy catalog for context length: {e}")
            return None
        _catalog_ctx_cache[endpoint_url] = cat

    if model in cat:
        return cat[model]
    # Catalog ids may carry a provider prefix (e.g. "openai/gpt-4o") while the
    # session stores the bare id; match on the trailing segment as a fallback.
    base = model.split("/")[-1]
    for mid, ctx in cat.items():
        if mid.split("/")[-1] == base:
            return ctx
    return None


# Last context window seen loaded per (ollama base, model). When the model is
# not resident right now, this is the best evidence of how it WILL be loaded
# (the runner keeps the same num_ctx across loads unless the user changes it).
_ollama_ctx_seen: Dict[Tuple[str, str], int] = {}


def _looks_like_ollama_url(url: str) -> bool:
    u = (url or "").lower()
    return ":11434" in u or "/api/chat" in u or "ollama" in u


def _ollama_base(url: str) -> str:
    base = url.split("/v1")[0] if "/v1" in url else url.split("/api/")[0]
    return base.rstrip("/")


def _ollama_model_matches(loaded: str, wanted: str) -> bool:
    a = (loaded or "").strip().lower()
    b = (wanted or "").strip().lower().split("/")[-1]
    if not a or not b:
        return False
    if a == b:
        return True
    # "qwen3-coder:30b" vs "qwen3-coder" / implicit ":latest"
    return a.split(":")[0] == b.split(":")[0] and (":" not in b or ":" not in a or a.endswith(":latest") or b.endswith(":latest"))


def _saved_num_ctx(endpoint_url: str, model: str) -> Optional[int]:
    """The num_ctx Faustus will send on the next Ollama request.

    Settings → Local models stores this per model. llm_core merges it into
    the request *after* get_context_length, so the ledger used to show the
    model-card or currently-loaded /api/ps window (often 32k) while the
    request actually ran at the expanded value (256k).
    """
    try:
        from src.model_load_options import resolve_for_request
        ctx = (resolve_for_request(endpoint_url, model) or {}).get("num_ctx")
        if isinstance(ctx, int) and ctx > 0:
            return ctx
    except Exception:
        return None
    return None


def _ollama_runtime_context(endpoint_url: str, model: str) -> Optional[int]:
    """The context window Ollama is actually serving `model` with.

    1. Saved num_ctx (Settings → Local models) — what the next request sends.
    2. /api/ps → `context_length` of the resident model (exact).
    3. Otherwise the last value seen loaded for this model.
    4. Otherwise OLLAMA_CONTEXT_LENGTH from the environment, if set.
    None when nothing is known (caller falls back to the model-card table)."""
    saved = _saved_num_ctx(endpoint_url, model)
    if saved:
        return saved
    base = _ollama_base(endpoint_url)
    key = (base, (model or "").lower())
    ps_url = f"{base}/api/ps"
    try:
        if _probe_host_dead(ps_url):
            raise ConnectionError(f"{base} is in the dead-host cooldown")
        r = httpx.get(ps_url, timeout=REQUEST_TIMEOUT)
        if r.is_success:
            for m in (r.json().get("models") or []):
                if _ollama_model_matches(m.get("name") or m.get("model") or "", model):
                    ctx = m.get("context_length")
                    if isinstance(ctx, int) and ctx > 0:
                        _ollama_ctx_seen[key] = ctx
                        return ctx
    except Exception as e:
        logger.debug(f"ollama /api/ps probe failed: {e}")
        if "dead-host cooldown" not in str(e):
            _probe_failed(ps_url, e)
    if key in _ollama_ctx_seen:
        return _ollama_ctx_seen[key]
    env_ctx = os.environ.get("OLLAMA_CONTEXT_LENGTH", "").strip()
    if env_ctx.isdigit() and int(env_ctx) > 0:
        return int(env_ctx)
    return None


def _query_context_length(endpoint_url: str, model: str) -> Tuple[int, bool]:
    """Query the model API for context length. Returns (context_length, known) where
    ``known`` is False only for the bare DEFAULT_CONTEXT fallback."""
    known = _lookup_known(model)
    api_ctx = None
    configured_kind = _configured_endpoint_kind(endpoint_url)

    # Large OpenAI-compatible proxies can make /models expensive. If the
    # endpoint is explicitly configured as API/proxy, prefer known context
    # metadata (or the default) over downloading the full catalog.
    if configured_kind in ("api", "proxy"):
        if known:
            logger.info(f"Using known context window for {model}: {known}")
            return known, True
        # Not in the known table: read the real window from the catalog (cached
        # once per endpoint) instead of capping every unknown model at the
        # default — that under-reported large windows on aggregators like
        # OpenRouter (issue #4886).
        api_ctx = _proxy_catalog_context(endpoint_url, model)
        if api_ctx:
            logger.info(f"Proxy catalog reports context window for {model}: {api_ctx}")
            return api_ctx, True
        return DEFAULT_CONTEXT, False

    # Ollama: the window that matters is the one the runner LOADED (num_ctx),
    # not the model card maximum. qwen3-coder advertises 262k/131k but Ollama
    # serves it at OLLAMA_CONTEXT_LENGTH (4k default) — trusting the table made
    # the agent think it had 128k, so long tool outputs were silently truncated
    # from the front, the system prompt fell off, and the model hallucinated.
    if is_local_endpoint(endpoint_url) and _looks_like_ollama_url(endpoint_url):
        ollama_ctx = _ollama_runtime_context(endpoint_url, model)
        if ollama_ctx:
            logger.info(f"Ollama runtime context for {model}: {ollama_ctx}")
            return ollama_ctx, True

    # Try llama.cpp /slots endpoint first — reports actual serving context
    if is_local_endpoint(endpoint_url) and not _looks_like_ollama_url(endpoint_url):
        try:
            base = endpoint_url.split("/v1")[0] if "/v1" in endpoint_url else endpoint_url.rsplit("/", 1)[0]
            slots_url = f"{base}/slots"
            if _probe_host_dead(slots_url):
                raise ConnectionError(f"{base} is in the dead-host cooldown")
            r = httpx.get(slots_url, timeout=REQUEST_TIMEOUT)
            if r.is_success:
                slots = r.json()
                if isinstance(slots, list) and slots:
                    try:
                        from src.llama_slots import note_slots
                        note_slots(endpoint_url, slots)
                    except Exception:  # noqa: BLE001 - a perf hint only
                        pass
                    n_ctx = slots[0].get("n_ctx")
                    if n_ctx and isinstance(n_ctx, int) and n_ctx > 0:
                        logger.info(f"llama.cpp /slots reports n_ctx={n_ctx} for {model}")
                        return n_ctx, True
        except Exception as e:
            if "dead-host cooldown" not in str(e):
                _probe_failed(f"{base}/slots", e)

    # GitHub Copilot's /models requires auth + X-GitHub-Api-Version headers that
    # aren't available here; an unauthenticated probe just 400s. All Copilot
    # picker models are major API models covered by the known-context table, so
    # rely on that instead of a doomed network call.
    from src.copilot import is_copilot_base
    if is_copilot_base(endpoint_url):
        if known:
            logger.info(f"Using known context window for {model}: {known}")
            return known, True
        return DEFAULT_CONTEXT, False

    from src.endpoint_resolver import build_models_url

    models_url = build_models_url(endpoint_url)
    # A probe of a host that is not answering costs the full timeout, and this
    # runs on the mid-turn pressure path -- once per round, every round. With
    # the endpoint down that is the whole budget spent on a question we
    # already have a fallback answer for. `llm_core` keeps a shared dead-host
    # cooldown; honour it, and feed it when this probe is the one that finds
    # out. (Found chasing a suite that sat near the end with no output: one
    # test drives ~30 turns and paid this every round.)
    try:
        from src.llm_core import _is_host_dead
        if _is_host_dead(models_url):
            logger.debug("Context length: %s is in the dead-host cooldown, using what is known", endpoint_url)
            if known:
                return known, True
            return DEFAULT_CONTEXT, False
    except Exception:  # noqa: BLE001 -- the cooldown is an optimisation
        pass
    try:
        r = httpx.get(models_url, timeout=REQUEST_TIMEOUT)
        if r.is_success:
            data = r.json()
            models_list = data.get("data") or []

            for m in models_list:
                mid = m.get("id", "")
                if mid == model or mid.split("/")[-1] == model.split("/")[-1]:
                    api_ctx = _model_ctx_from_entry(m)
                    break
    except Exception as e:
        logger.debug(f"Failed to query context length for {model}: {e}")
        # Nobody answered: say so once, so the next round is a lookup rather
        # than another full timeout.
        if isinstance(e, (OSError, ConnectionError)) or "onnect" in str(e) or "imeout" in str(e):
            try:
                from src.llm_core import _mark_host_dead
                _mark_host_dead(models_url)
            except Exception:  # noqa: BLE001
                pass

    # For local/self-hosted endpoints, trust the API value (user set --max-model-len)
    # For cloud APIs, use the larger value (API can report low defaults)
    if api_ctx and known:
        _is_local = is_local_endpoint(endpoint_url)
        if _is_local and api_ctx < known:
            logger.info(f"Local endpoint reports {api_ctx} for {model} (known max: {known}) — using API value")
            return api_ctx, True
        result = max(api_ctx, known)
        if api_ctx < known:
            logger.info(f"API reported {api_ctx} for {model}, using known {known} instead")
        return result, True
    if api_ctx:
        return api_ctx, True
    if known:
        logger.info(f"Using known context window for {model}: {known}")
        return known, True

    return DEFAULT_CONTEXT, False


# Flat cost charged per image block (FAUSTUS). Vision models spend a fixed
# token budget per image tile regardless of the base64 length: a 1280 px
# screenshot is ~1000-1600 tokens on Qwen-VL / Gemma 3 / GPT-4o-class models.
# Before this, an image block counted 0, so a run that took a screenshot every
# round piled up megabytes the trim/compaction gates could not see.
IMAGE_BLOCK_TOKENS = 1200


def estimate_tokens(messages: List[Dict]) -> int:
    """Rough token estimate for a list of messages.

    Uses chars * 0.3 which is closer to real BPE tokenizer output
    than the commonly-cited chars/4 (which underestimates by ~20-30%).
    Also adds ~4 tokens per message for role/formatting overhead, and counts
    assistant tool_calls (name + arguments) — a tool-only turn carries
    content=None with the real payload in tool_calls, so ignoring them made the
    estimate (and the compaction/trim gates that rely on it) blind to large
    tool arguments. Every image block (``image_url`` / ``image``) is charged
    ``IMAGE_BLOCK_TOKENS``, independent of its base64 length.
    """
    total = 0
    for msg in messages:
        total += 4  # per-message overhead (role, separators)
        content = msg.get("content", "")
        if isinstance(content, str):
            total += int(len(content) * 0.3)
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                if item_type == "text":
                    total += int(len(item.get("text", "")) * 0.3)
                elif item_type in ("image_url", "image", "input_image"):
                    total += IMAGE_BLOCK_TOKENS
        # Reasoning echoed back on assistant turns is prompt too: Qwen3-family
        # templates render every assistant turn's reasoning since the last
        # question (agent_loop keeps it on purpose for the prompt cache).
        # Measured 26-09: 76k characters of it in one exam request, ~23k
        # tokens this function did not see, which also dragged the model's
        # token calibration to x2.2 and inflated every text-only estimate.
        reasoning = msg.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            total += int(len(reasoning) * 0.3)
        # Tool calls carry real payload too: a tool-only assistant turn is stored
        # with content=None and the actual args (e.g. a create_document body) in
        # tool_calls[].function.arguments. Ignoring them made large tool arguments
        # read as ~0 tokens, so the compaction/trim gates missed genuine overflow.
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                name = fn.get("name", "") or ""
                args = fn.get("arguments", "") or ""
                if not isinstance(args, str):
                    args = str(args)  # some shapes store arguments as a dict
                total += 4  # per tool-call overhead (id, type, wrapper)
                total += int((len(str(name)) + len(args)) * 0.3)
    return total
