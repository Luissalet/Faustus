"""«Related across the family»: what the other apps know about the thing the person is looking at.

Each app is an island in its own interface: whoever reads a document in one app does not see that another app keeps a
saved link, meeting notes or a study note about the same thing. The family's central memory (``fam_know.recall``)
knows; this module asks it on behalf of a detail view and answers in one stable shape::

    from .hoard_link import fam_related
    fam_related.related(uri="hoard://kafka/document/41", title="Lease renewal 2026",
                        text=first_page_text, scope={"sphere": "personal"})
    # {"ok": True, "items": [{"uri", "title", "app", "kind", "snippet", "when", "locator", "score", "scope"}, ...],
    #  "apps": [{"app", "name", "url", "icon", "count"}], "terms": [...], "took_ms": 84, "reason": None}

    fam_related.install_fastapi(app)        # GET /api/family/related, /api/family/related/open, /api/family/related.js

and in the page, ``<script type="module" src="/api/family/related.js"></script>`` plus
``<hoard-related uri="..." item-title="..." text-from="#doc-body"></hoard-related>`` (the element lives in
:mod:`hoard_link.related_element`; its Node copy is ``js/hoard-commons/related.js``; ``title`` is still read as the
older spelling of ``item-title``).

An item's ``when`` is the first ISO date (or epoch number) among the hit's ``valid_from``, ``created_at`` and
``recorded_from``, then its ``source``'s dates; ``None`` when there is none (the element then shows no date).

How the question is built: the title, then the most distinctive words of the text (frequent, long, written with a
capital, not a common Spanish or English word, not already in the title), cut at :data:`MAX_QUERY_CHARS`. The text
itself never leaves the app: only those few words do. The memory is asked for passages; the answer drops the calling
app (``exclude_app``, by default the configured app), the item itself (``uri``) and anything outside the scope asked
for (personal by default). With :data:`ALL_SCOPE` (also accepted as "todos"), recall reads all scopes and each item
carries its original scope. The answer keeps one entry per document and at most :func:`per_app_cap` of each app,
then groups the items by app.

Never raises and never waits long: the caller waits ``timeout_s`` (1.5 s by default); a slow or absent memory gives
``{"ok": False, "reason": "timeout" | "memory_unavailable" | ...}`` within that time. A slow question goes on by itself
for :data:`LATE_S` seconds: the same question asked again meanwhile waits for the one already running, and its answer is
kept for the next, so «timeout» means «ask again in a moment» and never «the memory is down». Answers are kept
:data:`CACHE_S` seconds per (uri, hash of title and text, scope, excluded app, limit); a failure is kept
:data:`FAIL_CACHE_S` seconds so a page that re-renders does not hammer a memory that is down.

How much is asked: ``limit * overfetch + 2`` passages (``overfetch`` 1-4, default 2; at most 40), one per document,
since the answer keeps one entry per document and drops the item itself and the calling app (:func:`ask_size`).
App rows carry no ``icon`` unless ``icons=True`` (the icon lives on the hub's origin, which pages with
``img-src 'self'`` block; the element draws the app's monogram instead). Each question runs in a daemon thread of
its own, at most :data:`MAX_INFLIGHT` at once; past that a question answers ``reason: "busy"`` at once, so a hung
memory never queues later questions behind it.

``reason`` values: ``None`` (ok), ``"declined"`` (the app refused this item: :data:`DECLINE` / :class:`Declined`),
``"busy"`` (too many questions in flight; not kept), ``"no_query"`` (nothing to
ask: ok with no items), ``"memory_unavailable"`` (the hub or the memory app is not there; ``detail`` says which:
``hub_down``, ``app_down``, ``app_missing``, ``tool_missing``), ``"timeout"`` (still working on it), ``"auth"``
(the hub refused this app's token), ``"memory_error"`` (the memory answered with an error), ``"error"`` (anything
else). Standard library only; ``fastapi``/``starlette`` are
imported only by :func:`install_fastapi`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import unicodedata
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote

from . import fam_know as _know
from . import fam_open as _fam_open
from . import family as _family
from ._hubclient import fetch as _fetch

RELATED_PATH = "/api/family/related"
OPEN_SUFFIX = "/open"
SCRIPT_PATH = "/api/family/related.js"
#: what a session guard must let through for the element to load (the JSON routes stay behind it)
RELATED_PUBLIC_PATHS = (SCRIPT_PATH, "/api/family/known.js")

DEFAULT_LIMIT = 6
MAX_LIMIT = 20
MAX_QUERY_CHARS = 200
MAX_TITLE_CHARS = 120
MAX_TERMS = 8
#: how much of the text is read for distinctive words (the rest is ignored)
TEXT_SCAN_CHARS = 20000
#: how much text the route accepts in the query string
MAX_TEXT_PARAM = 4000
SNIPPET_CHARS = 280
CACHE_S = 20.0
FAIL_CACHE_S = 5.0
APPS_CACHE_S = 60.0
_CACHE_SIZE = 256
DEFAULT_SCOPE = {"sphere": "personal", "project": None, "world": None}
ALL_SCOPE = "all"

#: common Spanish and English words that say nothing about a document (compared folded: no case, no accents)
STOPWORDS = frozenset("""
a al algo algun alguna algunas alguno algunos ante antes aqui asi aun aunque bajo bien cada casi como con contra cual
cuales cuando de del desde donde dos el ella ellas ello ellos en entre era eran es esa esas ese eso esos esta estaba
estado estan estar estas este esto estos fue fueron ha habia han hasta hay la las le les lo los mas me mi mis mucho
muy nada ni no nos nosotros nuestra nuestro o otra otras otro otros para pero poco por porque que quien se sea ser si
sido sin sobre solo son su sus tambien tanto te tiene tienen todo todos tras tu tus un una uno unos usted ya yo
cosa cosas hace hacer puede pueden segun sera seran sino tener toda todas vez veces aqui ahora entonces mismo misma
the of and to in is it that for on with as was were be been are by this these those from at or an but not have has
had will would can could should may might must shall do does did done its their there they them then than which
who whom whose what when where why how all any each other some such only own same so too very just also into over
under about after before between through during without within upon your yours you our ours we he she his her him
more most much many few here every both either neither one two new used using use page pages
""".split())

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_SPACE = re.compile(r"\s+")
_HOARD_URI = re.compile(r"^hoard://([^/?#]+)/", re.IGNORECASE)
_HTTP = re.compile(r"^https?://\S+$", re.IGNORECASE)
_WHEN_KEYS = ("valid_from", "created_at", "recorded_from")
_SOURCE_WHEN_KEYS = ("saved_at", "created_at", "date", "published", "updated_at", "fetched_at", "first_seen", "at")
_UNAVAILABLE = frozenset({"hub_down", "app_down", "app_missing", "tool_missing"})

_lock = threading.Lock()
_cache: dict[tuple, tuple[float, str]] = {}
_apps_cache: dict[str, tuple[float, dict]] = {}
#: questions to the memory running at once; past it a new one answers ``reason: "busy"`` at once instead of queueing
#: behind questions a hung memory still holds (each runs in a daemon thread of its own, freed by the call's own
#: HTTP timeout, so nothing piles up behind it)
MAX_INFLIGHT = 8
_slots = threading.BoundedSemaphore(MAX_INFLIGHT)
#: how long a question goes on after its caller stopped waiting (the memory's own HTTP timeout)
LATE_S = 12.0


class _Question:
    """One question in flight: whoever asks the same one waits for it instead of asking twice."""

    __slots__ = ("done", "answer")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.answer: dict[str, Any] = {}


_pending: dict[tuple, _Question] = {}
#: passages asked per item shown (``overfetch``) and the extra few for the item itself and the calling app's hits:
#: ``min(MAX_ASK, limit * overfetch + ASK_MARGIN)``; one passage per document (the answer keeps one entry per document)
DEFAULT_OVERFETCH = 2
MAX_OVERFETCH = 4
ASK_MARGIN = 2
MAX_ASK = 40


# ---------------------------------------------------------------------------------------------------------------------
# the question
# ---------------------------------------------------------------------------------------------------------------------

def fold(word: str) -> str:
    """``word`` without case or accents (how the memory's text index compares words)."""
    decomposed = unicodedata.normalize("NFKD", str(word or "").lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _collapse(text: Any) -> str:
    return _SPACE.sub(" ", str(text or "")).strip()


def _cut(text: str, limit: int) -> str:
    """``text`` cut at ``limit`` characters, at a word boundary when there is one."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    space = head.rfind(" ")
    return (head[:space] if space > limit // 2 else head).rstrip()


def distinctive_terms(text: Any, *, exclude: Iterable[str] = (), max_terms: int = MAX_TERMS) -> list[str]:
    """The most distinctive words of ``text`` (lower case, as first written), best first.

    A word counts when it has 4 or more letters or digits (a number only when it looks like a year), is not a common
    Spanish or English word and is not in ``exclude`` (compared folded). Its weight is how often it appears, times
    a bonus for length, times 1.5 when it is mostly written with a capital (a name); ties keep the order of the text."""
    skip = {fold(word) for word in exclude}
    counts: dict[str, int] = {}
    capitals: dict[str, int] = {}
    first: dict[str, int] = {}
    shown: dict[str, str] = {}
    for index, match in enumerate(_WORD.finditer(str(text or "")[:TEXT_SCAN_CHARS])):
        word = match.group()
        key = fold(word)
        if len(key) < 4 or key in STOPWORDS or key in skip:
            continue
        if key.isdigit() and not (len(key) == 4 and key[:2] in ("19", "20")):
            continue
        counts[key] = counts.get(key, 0) + 1
        if word[:1].isupper():
            capitals[key] = capitals.get(key, 0) + 1
        if key not in first:
            first[key] = index
            shown[key] = word.lower()

    def weight(key: str) -> float:
        bonus = 1.5 if capitals.get(key, 0) * 2 >= counts[key] else 1.0
        return counts[key] * (1 + min(len(key), 12) / 6) * bonus

    ranked = sorted(counts, key=lambda key: (-weight(key), first[key]))
    return [shown[key] for key in ranked[:max(0, int(max_terms))]]


def query_for(title: Any = None, text: Any = None) -> dict[str, Any]:
    """``{"query", "terms"}``: what is sent to the memory for this title and text (``query`` is ``""`` when there is
    nothing to ask). ``terms`` are the words the element highlights: the title's own words and the distinctive ones."""
    head = _cut(_collapse(title), MAX_TITLE_CHARS)
    title_words = [w.lower() for w in _WORD.findall(head) if len(fold(w)) >= 3 and fold(w) not in STOPWORDS]
    extra = distinctive_terms(text, exclude=title_words)
    query = head
    used: list[str] = []
    for term in extra:
        candidate = (query + " " + term).strip()
        if len(candidate) > MAX_QUERY_CHARS:
            break
        query = candidate
        used.append(term)
    query = _cut(query, MAX_QUERY_CHARS)
    seen: set[str] = set()
    terms = []
    for word in [*title_words, *used]:
        if fold(word) not in seen:
            seen.add(fold(word))
            terms.append(word)
    return {"query": query, "terms": terms}


# ---------------------------------------------------------------------------------------------------------------------
# scope, apps, items
# ---------------------------------------------------------------------------------------------------------------------

def normalize_scope(scope: Any) -> dict[str, Any] | str | None:
    """``{sphere, project, world}`` from a dict, a JSON object string or a sphere name.
    ALL_SCOPE for all scopes, None for no scope.
    Raises ``ValueError`` for anything else."""
    if scope is None or (isinstance(scope, str) and not scope.strip()):
        return None
    if isinstance(scope, str):
        text = scope.strip()
        if text in (ALL_SCOPE, "todos"):
            return ALL_SCOPE
        if text.startswith("{"):
            try:
                scope = json.loads(text)
            except ValueError:
                raise ValueError("scope is not valid JSON") from None
        else:
            scope = {"sphere": text}
    if not isinstance(scope, dict):
        raise ValueError("scope must be an object or a sphere name")
    out = {}
    for name in ("sphere", "project", "world"):
        value = scope.get(name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"scope.{name} must be a string")
        out[name] = value.strip() if isinstance(value, str) and value.strip() else None
    out["sphere"] = out["sphere"] or "personal"
    return out


def _scope_args(scope: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in scope.items() if value is not None}


def _hit_scope(hit_scope: Any) -> dict[str, Any] | None:
    if isinstance(hit_scope, dict):
        try:
            return normalize_scope(hit_scope)
        except ValueError:
            pass
    return None


def app_of(uri: Any, fallback: Any = "") -> str:
    """The app of a ``hoard://<app>/...`` URI (lower case), else ``fallback``."""
    match = _HOARD_URI.match(str(uri or ""))
    return (match.group(1) if match else str(fallback or "")).strip().lower()


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}", value.strip()):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e13:
        seconds = value / 1000 if value > 1e11 else value
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))
    return None


def _when(hit: dict) -> Optional[str]:
    for name in _WHEN_KEYS:
        found = _iso(hit.get(name))
        if found:
            return found
    source = hit.get("source")
    if isinstance(source, dict):
        for name in _SOURCE_WHEN_KEYS:
            found = _iso(source.get(name))
            if found:
                return found
    return None


def _score(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (math.inf, -math.inf):
        return None
    return round(float(value), 4)


def _item(hit: dict) -> dict[str, Any]:
    uri = str(hit.get("uri") or "")
    return {
        "uri": uri,
        "title": _collapse(hit.get("title")) or uri,
        "app": app_of(uri, hit.get("by_app")),
        "kind": str(hit.get("kind") or ""),
        "snippet": _cut(_collapse(hit.get("snippet")), SNIPPET_CHARS),
        "when": _when(hit),
        "locator": hit.get("locator") if isinstance(hit.get("locator"), str) and hit.get("locator") else None,
        "score": _score(hit.get("score")),
        "scope": _hit_scope(hit.get("scope")),
    }


def per_app_cap(limit: int) -> int:
    return max(2, math.ceil(limit / 2))


def select(hits: Iterable[Any], *, uri: Optional[str] = None, exclude: Iterable[str] = (),
           scope: dict[str, Any] | str | None = None, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """The items to show for these memory hits (best first): other apps only, not ``uri`` itself, within ``scope``
    (personal by default; all with ALL_SCOPE), one per document, at most :func:`per_app_cap` per app, grouped by app
    (apps in the order of their best item)."""
    wanted = scope or dict(DEFAULT_SCOPE)
    banned = {str(app).strip().lower() for app in exclude if str(app or "").strip()}
    me = str(uri or "").strip()
    cap = per_app_cap(limit)
    taken: dict[str, int] = {}
    seen: set[str] = set()
    chosen: list[dict[str, Any]] = []
    for hit in hits:
        if not isinstance(hit, dict) or not hit.get("uri"):
            continue
        item = _item(hit)
        if me and (item["uri"] == me or hit.get("chunk_uri") == me or item["uri"].startswith(me + "#")):
            continue
        if not item["app"] or item["app"] in banned or item["uri"] in seen:
            continue
        if wanted != ALL_SCOPE and item["scope"] != wanted:
            continue
        seen.add(item["uri"])
        if taken.get(item["app"], 0) >= cap:
            continue
        taken[item["app"]] = taken.get(item["app"], 0) + 1
        chosen.append(item)
        if len(chosen) >= limit:
            break
    order: dict[str, int] = {}
    for item in chosen:
        order.setdefault(item["app"], len(order))
    return sorted(chosen, key=lambda item: order[item["app"]])      # stable: rank order inside each app


def _apps(timeout: float) -> dict[str, dict[str, str]]:
    """``{app_id: {"name", "url"}}`` from the hub's app list, kept :data:`APPS_CACHE_S` seconds ({} when unknown)."""
    hub = _family._hub()
    now = time.monotonic()
    with _lock:
        saved = _apps_cache.get(hub)
        if saved and saved[0] > now:
            return saved[1]
    if timeout <= 0:
        return {}
    status, body = _fetch(hub + "/api/apps", timeout=timeout, headers=_family._headers())
    listing: dict[str, dict[str, str]] = {}
    if status == 200 and isinstance(body, dict) and isinstance(body.get("apps"), list):
        for row in body["apps"]:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                url = str(row.get("url") or "").rstrip("/")
                listing[row["id"].lower()] = {"name": str(row.get("name") or row["id"]),
                                              "url": url if _HTTP.match(url) else ""}
    with _lock:
        _apps_cache[hub] = (now + (APPS_CACHE_S if listing else FAIL_CACHE_S), listing)
    return listing


def _app_rows(items: list[dict[str, Any]], listing: dict[str, dict[str, str]], icons: bool = False) -> list[dict[str, Any]]:
    """One row per app of ``items``. ``icon`` (the hub's ``/api/apps/<id>/icon``, another origin that a page with
    ``img-src 'self'`` blocks) only with ``icons=True``; without it the element draws the app's monogram."""
    hub = _family._hub()
    rows: dict[str, dict[str, Any]] = {}
    for item in items:
        app = item["app"]
        if app not in rows:
            known = listing.get(app, {})
            rows[app] = {"app": app, "name": known.get("name") or app.capitalize(), "url": known.get("url") or ""}
            if icons:
                rows[app]["icon"] = f"{hub}/api/apps/{quote(app, safe='')}/icon" if known else ""
            rows[app]["count"] = 0
        rows[app]["count"] += 1
    return list(rows.values())


def ask_size(limit: int, overfetch: int = DEFAULT_OVERFETCH) -> int:
    """How many passages the memory is asked for to show ``limit`` items: ``limit * overfetch + ASK_MARGIN`` (the
    item itself and the calling app's own hits are dropped, and an app past its cap is cut), at most ``MAX_ASK``."""
    return min(MAX_ASK, limit * overfetch + ASK_MARGIN)


# ---------------------------------------------------------------------------------------------------------------------
# related
# ---------------------------------------------------------------------------------------------------------------------

class _Decline:
    """The value of :data:`DECLINE` (one instance)."""

    def __repr__(self) -> str:
        return "fam_related.DECLINE"


#: What ``scope(request)`` of :func:`install_fastapi` returns (or :func:`related` gets as ``scope``) to refuse this
#: item on purpose: a private record, one that is not final yet... The answer is ``{ok: False, reason: "declined"}``
#: with HTTP 200, and the element shows nothing (or its ``private-label``), never «the memory does not answer».
DECLINE = _Decline()


class Declined(Exception):
    """Raised by ``scope(request)`` to refuse this item on purpose, like returning :data:`DECLINE`; ``reason`` (a
    short word such as ``"private"`` or ``"draft"``) travels in the answer as ``detail``."""

    def __init__(self, reason: str = ""):
        super().__init__(reason)
        self.reason = str(reason or "")


def declined(detail: str = "") -> dict[str, Any]:
    """The stable answer to a refused item: ``{ok: False, items: [], apps: [], terms: [], took_ms: 0, reason:
    "declined"}`` (+ ``detail`` when given)."""
    return {"ok": False, "items": [], "apps": [], "terms": [], "took_ms": 0, "reason": "declined",
            **({"detail": detail} if detail else {})}


def _reason(kind: Any) -> str:
    if kind in _UNAVAILABLE:
        return "memory_unavailable"
    if kind == "timeout":
        return "timeout"
    if kind == "auth":
        return "auth"
    if kind == "tool_error":
        return "memory_error"
    return "error"


def _failure(reason: str, started: float, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "items": [], "apps": [], "terms": [], "took_ms": int((time.monotonic() - started) * 1000),
            "reason": reason, **extra}


def forget() -> None:
    """Drop the kept answers and the kept app list (after reconfiguring, or in tests)."""
    with _lock:
        _cache.clear()
        _apps_cache.clear()
        _pending.clear()
    _fam_open.forget()


def _ask(query: str, terms: list[str], uri: Optional[str], scope: dict[str, Any] | str | None, exclude: list[str], limit: int,
         timeout_s: float, started: float, overfetch: int = DEFAULT_OVERFETCH, icons: bool = False) -> dict[str, Any]:
    deadline = started + timeout_s
    scope_options = (
        {"options": {"scope_mode": ALL_SCOPE}} if scope == ALL_SCOPE else {"scope": _scope_args(scope) if scope else None}
    )
    answer = _know.recall(query, limit=ask_size(limit, overfetch), granularity="passage", per_document=1,
                          timeout_s=max(LATE_S, timeout_s), **scope_options)
    if not answer.get("ok"):
        kind = answer.get("kind")
        return _failure(_reason(kind), started, **({"detail": str(kind)} if kind in _UNAVAILABLE else {}))
    result = answer.get("result")
    hits = result.get("hits") if isinstance(result, dict) else result
    items = select(hits if isinstance(hits, list) else [], uri=uri, exclude=exclude, scope=scope, limit=limit)
    left = deadline - time.monotonic()
    listing = _apps(min(0.5, left) if left > 0 else 0.5) if items else {}      # a late answer still gets the names
    return {"ok": True, "items": items, "apps": _app_rows(items, listing, icons), "terms": terms,
            "took_ms": int((time.monotonic() - started) * 1000), "reason": None,
            **({"cached": True} if answer.get("cached") else {})}


def _keep(key: tuple, answer: dict[str, Any]) -> None:
    """Keep an answer for the next one who asks the same (call it holding :data:`_lock`)."""
    if len(_cache) >= _CACHE_SIZE:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (time.monotonic() + (CACHE_S if answer["ok"] else FAIL_CACHE_S), json.dumps(answer))


def _run(key: tuple, work: Callable[[], dict[str, Any]], started: float, timeout_s: float) -> dict[str, Any]:
    """``work()`` in a daemon thread of its own, waited for until the deadline; its answer is kept whenever it comes,
    also when the caller no longer waits. The same question in flight is joined, not repeated. Holds one of
    :data:`MAX_INFLIGHT` slots until the work really ends (a hung memory frees it at the call's own HTTP timeout); with
    none free the answer is ``reason: "busy"`` at once (not kept: a slot may be free for the very next question)."""
    with _lock:
        question = _pending.get(key)
        mine = question is None
        if mine:
            if not _slots.acquire(blocking=False):
                return _failure("busy", started)
            question = _pending[key] = _Question()

    def target() -> None:
        try:
            answer = work()
        except Exception as exc:  # noqa: BLE001
            answer = _failure("error", started, error=f"{type(exc).__name__}: {exc}"[:300])
        question.answer = answer
        with _lock:
            if _pending.get(key) is question:
                del _pending[key]
                _keep(key, answer)
        _slots.release()
        question.done.set()

    if mine:
        try:
            threading.Thread(target=target, name="hoard-related", daemon=True).start()
        except RuntimeError:
            with _lock:
                _pending.pop(key, None)
            _slots.release()
            return _failure("busy", started)
    if not question.done.wait(max(0.05, started + timeout_s - time.monotonic())):
        return _failure("timeout", started)
    return question.answer


def related(*, uri: Optional[str] = None, title: Optional[str] = None, text: Optional[str] = None, scope: Any = None,
            exclude_app: Any = None, limit: int = DEFAULT_LIMIT, timeout_s: float = 1.5, icons: bool = False,
            overfetch: int = DEFAULT_OVERFETCH) -> dict[str, Any]:
    """Items of other apps related to the one being viewed (see the module docstring). Never raises.

    ``uri``: the item's URI in the memory, when it has one (it is left out of the answer and keys the cache).
    ``title`` and ``text``: what the question is built from (only the title and a few words of the text are sent).
    ``scope``: a dict ``{sphere, project, world}``, a JSON string of one or a sphere name. None uses the default scope.
    ALL_SCOPE (or "todos") searches across scopes. ``exclude_app``: an app id or a list of them (default: this app). ``limit``: 1-20 items.
    ``icons``: add each app's ``icon`` URL (on the hub's origin; off by default). ``overfetch`` (1-4, default 2):
    passages asked per item shown, see :func:`ask_size`. With :data:`MAX_INFLIGHT` questions already running the
    answer is ``{ok: False, reason: "busy"}`` at once (not kept)."""
    started = time.monotonic()
    if scope is DECLINE:
        return declined()
    try:
        try:
            wanted = normalize_scope(scope)
        except ValueError as exc:
            return _failure("bad_scope", started, error=str(exc))
        try:
            limit = max(1, min(int(limit), MAX_LIMIT))
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        try:
            timeout_s = max(0.2, min(float(timeout_s), 30.0))
        except (TypeError, ValueError):
            timeout_s = 1.5
        try:
            overfetch = max(1, min(int(overfetch), MAX_OVERFETCH))
        except (TypeError, ValueError):
            overfetch = DEFAULT_OVERFETCH
        icons = bool(icons)
        if exclude_app is None:
            exclude = [str(_family.status().get("app") or "")]
        elif isinstance(exclude_app, str):
            exclude = [exclude_app]
        else:
            exclude = [str(app) for app in exclude_app]
        exclude = sorted({app.strip().lower() for app in exclude if app and app.strip()})
        built = query_for(title, text)
        if not built["query"]:
            return {"ok": True, "items": [], "apps": [], "terms": [], "took_ms": 0, "reason": "no_query"}
        uri = str(uri).strip() if uri else None
        # The title and the excerpt are part of the key even with a uri: a renamed item or a new excerpt asks again.
        digest = hashlib.sha256(
            (_collapse(title) + "\0" + str(text or "")[:TEXT_SCAN_CHARS]).encode("utf-8", "replace")).hexdigest()
        identity = ("uri:" + uri + "\0" if uri else "") + "h:" + digest
        key = (_family._hub(), str(_family.status().get("app") or ""), identity,
               json.dumps(wanted, sort_keys=True), tuple(exclude), limit, icons, overfetch)
        now = time.monotonic()
        with _lock:
            saved = _cache.get(key)
            if saved and saved[0] > now:
                return {**json.loads(saved[1]), "took_ms": 0, "cached": True}
            _cache.pop(key, None)
        return _run(key, lambda: _ask(built["query"], built["terms"], uri, wanted, exclude, limit, timeout_s, started,
                                      overfetch, icons), started, timeout_s)
    except Exception as exc:  # noqa: BLE001 - the contract: never raise into a detail view
        return _failure("error", started, error=f"{type(exc).__name__}: {exc}"[:300])


def open_target(uri: Any, locator: Any = None, *, timeout_s: float = 1.5, full: bool = False) -> dict[str, Any]:
    """Where to open ``uri`` (at ``locator`` when given): ``{ok, url, app, state, exact, via}``; ``full`` adds the
    Hub's ``action`` (``open`` | ``start`` | ``unavailable``), ``app_name`` and ``note``. The shared «family links»
    resolver, :func:`hoard_link.fam_open.open_target`, kept here under its old name. Never raises."""
    if full:
        return _fam_open.open_target(uri, locator, timeout_s=timeout_s, full=True, fetch=_fetch)
    return _fam_open.open_target(uri, locator, timeout_s=timeout_s, fetch=_fetch)


def open_in_app(uri: Any, locator: Any = None, *, start: bool = False, mode: str = "window",
                origin: Any = None, title: Any = None) -> dict[str, Any]:
    """Open ``uri`` the way the Hub's Buscar and palette do: the Hub's ``POST /api/open`` (its own window, the app's
    bridge, a start only with ``start=True``), relayed with this app's token (:func:`hoard_link.fam_open.open_in_app`)."""
    return _fam_open.open_in_app(uri, locator, start=start, mode=mode, origin=origin, title=title)


# ---------------------------------------------------------------------------------------------------------------------
# the routes
# ---------------------------------------------------------------------------------------------------------------------

def install_fastapi(app: Any, *, path: str = RELATED_PATH, scope: Any = None, exclude_app: Any = None,
                    timeout_s: float = 1.5, script: bool = True, icons: bool = False,
                    overfetch: int = DEFAULT_OVERFETCH) -> dict[str, Any]:
    """Add to a FastAPI/Starlette app, ahead of any catch-all the app registered:

    * ``GET <path>?uri=&title=&text=&scope=&limit=`` → :func:`related` (the page's own call; same origin, behind the
      app's guard like the rest of its API),
    * ``GET <path>/open?uri=&locator=`` → :func:`open_target` (the hub's ``/api/open`` relayed with the app's token,
      with the Hub's ``action``),
    * ``POST <path>/open {uri, locator?, start?, mode?}`` → :func:`open_in_app` (the Hub opens it: its window, the
      app's bridge, a stopped app started only with ``start: true``),
    * ``GET /api/family/related.js`` → the ``<hoard-related>`` element (``script=False`` leaves it out).

    ``scope``: a fixed scope, or ``scope(request)`` returning one, which wins over the page's ``scope`` parameter (an
    app that knows the person's sphere should pass it). To refuse an item on purpose (private, not final yet...),
    ``scope(request)`` returns :data:`DECLINE` or raises :class:`Declined` (``Declined("draft")``): the route answers
    HTTP 200 ``{ok: False, reason: "declined"}`` (+ ``detail``) and the memory is not asked; the element then draws
    nothing, or its ``private-label``. ``icons`` / ``overfetch``: as in :func:`related` (an app
    whose pages allow images from the hub's origin may turn icons on). Returns ``{"installed", "path", "script"}``."""
    try:
        from starlette.responses import JSONResponse, Response
    except Exception:  # noqa: BLE001
        return {"installed": False, "path": path, "error": "starlette is not installed"}
    from .related_element import RELATED_JS
    import asyncio

    def _scope_for(request: Any) -> Any:
        if callable(scope):
            return scope(request)
        return scope if scope is not None else request.query_params.get("scope")

    async def related_route(request: Any) -> Any:
        q = request.query_params
        try:
            limit = int(q.get("limit") or DEFAULT_LIMIT)
        except ValueError:
            limit = DEFAULT_LIMIT
        try:
            asked_scope = _scope_for(request)
        except Declined as exc:
            asked_scope, detail = DECLINE, exc.reason
        else:
            detail = ""
        if asked_scope is DECLINE:
            return JSONResponse(declined(detail), status_code=200, headers={"Cache-Control": "no-store"})
        body = await asyncio.to_thread(related, uri=q.get("uri") or None, title=q.get("title") or None,
                                       text=(q.get("text") or "")[:MAX_TEXT_PARAM] or None, scope=asked_scope,
                                       exclude_app=exclude_app, limit=limit, timeout_s=timeout_s, icons=icons,
                                       overfetch=overfetch)
        return JSONResponse(body, status_code=400 if body.get("reason") == "bad_scope" else 200,
                            headers={"Cache-Control": "no-store"})

    async def open_route(request: Any) -> Any:
        q = request.query_params
        body = await asyncio.to_thread(open_target, q.get("uri"), q.get("locator") or None, timeout_s=timeout_s,
                                       full=True)
        return JSONResponse(body, status_code=200, headers={"Cache-Control": "no-store"})

    async def open_post_route(request: Any) -> Any:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = None
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "reason": "bad_request"}, status_code=400,
                                headers={"Cache-Control": "no-store"})
        body = await asyncio.to_thread(open_in_app, payload.get("uri"), payload.get("locator"),
                                       start=payload.get("start") is True,
                                       mode=payload["mode"] if payload.get("mode") in ("browser", "page") else "window", title=payload.get("title"),
                                       origin=_fam_open.page_origin(payload.get("origin"), request.headers.get("referer")))
        return JSONResponse(body, status_code=int(body.get("status") or 200), headers={"Cache-Control": "no-store"})

    async def script_route(request: Any) -> Any:
        return Response(RELATED_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    # What the memory already knows about the thing goes with its related items: same rules, same panel.
    from . import fam_known
    fam_known.install_fastapi(app, scope=scope, script=script)

    routes = getattr(getattr(app, "router", None), "routes", None)
    before = len(routes) if isinstance(routes, list) else 0
    app.add_route(path, related_route, methods=["GET"], include_in_schema=False)
    app.add_route(path + OPEN_SUFFIX, open_route, methods=["GET"], include_in_schema=False)
    app.add_route(path + OPEN_SUFFIX, open_post_route, methods=["POST"], include_in_schema=False)
    if script:
        app.add_route(SCRIPT_PATH, script_route, methods=["GET"], include_in_schema=False)
    if isinstance(routes, list) and len(routes) > before:
        ours = routes[before:]
        del routes[before:]
        routes[0:0] = ours
    return {"installed": True, "path": path, "script": SCRIPT_PATH if script else None}


__all__ = ["RELATED_PATH", "OPEN_SUFFIX", "SCRIPT_PATH", "RELATED_PUBLIC_PATHS", "DEFAULT_LIMIT", "MAX_QUERY_CHARS",
           "STOPWORDS", "fold", "distinctive_terms", "query_for", "normalize_scope", "app_of", "per_app_cap", "select",
           "related", "open_target", "open_in_app", "forget", "install_fastapi", "ask_size", "MAX_INFLIGHT", "DEFAULT_OVERFETCH",
           "DECLINE", "Declined", "declined"]
