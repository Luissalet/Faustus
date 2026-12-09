"""Mopple's knowledge service through the Hub. Standard library only."""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import family
from ._famsvc import UNAVAILABLE, as_path, call_tool, fail, hub_timeout, never_raises, owner_of, public_error
from .atomic import write_bytes_atomic

OWNER = owner_of("know")
OUTBOX_NAME = "mopple-outbox.jsonl"
CACHE_S = 30.0
_CACHE_SIZE = 128
_RETRYABLE = UNAVAILABLE | {"timeout"}
_WRITES = frozenset({"remember", "fact", "relate", "ingest", "silence", "restore", "declare"})
_write_lock = threading.Lock()
_cache_lock = threading.Lock()
_cache: dict[tuple, tuple[float, str]] = {}
_cache_generation = 0


def _client() -> tuple[str, str, Path | None]:
    state = family.status()
    directory = state["data_dir"]
    return state["app"], family._hub(), Path(directory) / OUTBOX_NAME if directory else None


def _journal(path: Path | None) -> list[dict]:
    if path is None:
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    rows = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        row = json.loads(line)
        if (not isinstance(row, dict) or not isinstance(row.get("app"), str)
                or not isinstance(row.get("hub"), str) or row.get("operation") not in _WRITES
                or not isinstance(row.get("arguments"), dict) or not isinstance(row.get("idempotency_key"), str)):
            raise ValueError(f"invalid record in {OUTBOX_NAME}")
        rows.append(row)
    return rows


def _pending(client: tuple[str, str, Path | None]) -> list[dict]:
    app, hub, path = client
    return [row for row in _journal(path) if row["app"] == app and row["hub"] == hub]


def _health() -> dict:
    try:
        return {"pending": len(_pending(_client()))}
    except Exception as exc:  # an unreadable outbox should not break /api/health
        return {"pending": None, "kind": "client_error", "error": str(exc)[:300]}


def _edit_journal(path: Path, edit) -> None:
    """Share the short disk transaction with the Node client."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".jsonl.lock")
    deadline = time.monotonic() + 2
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise OSError(f"{OUTBOX_NAME} is locked") from None
            time.sleep(0.02)
    try:
        rows = _journal(path)
        updated = edit(rows)
        if updated != rows:
            data = "".join(json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n" for row in updated)
            write_bytes_atomic(path, data.encode("utf-8"), mode=0o600, private_fallback=True)
    finally:
        lock.rmdir()


def _same_key(a: dict, b: dict) -> bool:
    return all(a[k] == b[k] for k in ("app", "hub", "idempotency_key"))


def _same_write(a: dict, b: dict) -> bool:
    return a["operation"] == b["operation"] and json.dumps(a["arguments"], sort_keys=True) == json.dumps(
        b["arguments"], sort_keys=True)


def _enqueue(path: Path, row: dict) -> None:
    def append(rows: list[dict]) -> list[dict]:
        existing = next((entry for entry in rows if _same_key(entry, row)), None)
        if existing is not None and not _same_write(existing, row):
            raise ValueError("idempotency_key is already queued with different arguments")
        return rows if existing is not None else [*rows, row]

    _edit_journal(path, append)


def _send(operation: str, args: dict, timeout_s: float) -> dict:
    response = call_tool(OWNER, "mopple_" + operation, args, timeout_s=timeout_s)
    data = response.get("data")
    if response["ok"] and isinstance(data, dict) and data.get("ok") is False:
        return fail("tool_error", str(data.get("error") or "the tool failed"), data=data)
    return response


def _send_write(row: dict, timeout_s: float) -> dict:
    global _cache_generation
    args = {**row["arguments"], "idempotency_key": row["idempotency_key"]}
    response = _send(row["operation"], args, timeout_s)
    if response["ok"]:
        with _cache_lock:
            _cache_generation += 1
            _cache.clear()
    return response


def _drain(client: tuple[str, str, Path | None], deadline: float, *, through: str | None = None) -> tuple[dict | None, int]:
    sent = 0
    for row in _pending(client):
        mine = row["idempotency_key"] == through
        if through is not None and not mine and row.get("refused"):
            continue  # the owner said no to this one: it waits for replay() and holds nobody else's write
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return fail("timeout", "replay timed out"), sent
        response = _send_write(row, remaining)
        if not response["ok"]:
            if through is None or mine or response["kind"] in _RETRYABLE:
                return response, sent
            reason = str(response.get("error") or response["kind"])[:200]
            _edit_journal(client[2], lambda rows: [
                {**entry, "refused": reason} if _same_key(entry, row) and _same_write(entry, row) else entry
                for entry in rows
            ])
            continue
        _edit_journal(client[2], lambda rows: [
            entry for entry in rows if not (_same_key(entry, row) and _same_write(entry, row))
        ])
        sent += 1
        if row["idempotency_key"] == through:
            return response, sent
    return None, sent


def _ok(response: dict) -> dict:
    return {"ok": True, "via": OWNER, "result": response["data"]}


@never_raises(OWNER)
def replay(*, timeout_s: float = 30) -> dict[str, Any]:
    """Retry this app's pending writes in order and report where replay stopped."""
    with _write_lock:
        client = _client()
        stopped, sent = _drain(client, time.monotonic() + hub_timeout(timeout_s))
        result = public_error(stopped, OWNER) if stopped else {"ok": True, "via": OWNER}
        return {**result, "sent": sent, "pending": len(_pending(client))}


def _write(operation: str, args: dict, key: str | None, timeout_s: float) -> dict:
    if key is not None and (not isinstance(key, str) or not key.strip()):
        raise ValueError("idempotency_key must be a non-empty string")
    key = key if key is not None else str(uuid.uuid4())
    args = json.loads(json.dumps(args, allow_nan=False))
    with _write_lock:
        client = _client()
        app, hub, path = client
        row = {"app": app, "hub": hub, "operation": operation, "idempotency_key": key, "arguments": args}
        earlier = next((entry for entry in _pending(client) if _same_key(entry, row)), None)
        if earlier is not None and not _same_write(earlier, row):
            raise ValueError("idempotency_key is already queued with different arguments")
        deadline = time.monotonic() + hub_timeout(timeout_s)
        replayed, _ = _drain(client, deadline, through=key)
        remaining = deadline - time.monotonic()
        response = replayed or (_send_write(row, remaining) if remaining > 0 else fail("timeout", "write timed out"))
        if response["ok"]:
            return {**_ok(response), "idempotency_key": key}
        queued = False
        if response["kind"] in _RETRYABLE and app and path is not None:
            try:
                _enqueue(path, row)
            except (OSError, ValueError) as exc:
                return {**public_error(fail("client_error", str(exc)), OWNER), "queued": earlier is not None,
                        "idempotency_key": key, "hub_error": response["error"]}
            queued = True
        return {**public_error(response, OWNER), "queued": queued or earlier is not None, "idempotency_key": key}


def _read(operation: str, args: dict, timeout_s: float) -> dict:
    args = {k: v for k, v in args.items() if v is not None}
    encoded = json.dumps(args, sort_keys=True, allow_nan=False)
    client = _client()
    key = (*client, family._token(), operation, encoded)
    with _cache_lock:
        generation = _cache_generation
    response = _send(operation, json.loads(encoded), timeout_s)
    with _cache_lock:
        if response["ok"]:
            if generation == _cache_generation:
                _cache.pop(key, None)
                if len(_cache) >= _CACHE_SIZE:
                    _cache.pop(next(iter(_cache)))
                _cache[key] = (time.monotonic() + CACHE_S, json.dumps(response["data"]))
            return _ok(response)
        if response["kind"] in _RETRYABLE and (cached := _cache.get(key)) is not None:
            until, value = cached
            if until > time.monotonic():
                return {"ok": True, "via": OWNER, "result": json.loads(value), "cached": True,
                        "offline_kind": response["kind"]}
            _cache.pop(key, None)
    return public_error(response, OWNER)


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _object(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


@never_raises(OWNER)
def remember(item, *, idempotency_key=None, timeout_s=30):
    return _write("remember", {"item": _object(item, "item")}, idempotency_key, timeout_s)


@never_raises(OWNER)
def fact(entity, attribute, value, valid_from=None, evidence=None, *, idempotency_key=None, timeout_s=30):
    args = {"entity": _text(entity, "entity"), "attribute": _text(attribute, "attribute"), "value": value}
    if valid_from is not None:
        args["valid_from"] = valid_from
    if evidence is not None:
        args["evidence"] = evidence
    return _write("fact", args, idempotency_key, timeout_s)


@never_raises(OWNER)
def relate(a, b, rel, label=None, *, idempotency_key=None, timeout_s=30):
    args = {"a": _text(a, "a"), "b": _text(b, "b"), "rel": _text(rel, "rel")}
    if label is not None:
        args["label"] = label
    return _write("relate", args, idempotency_key, timeout_s)


GRANULARITIES = ("document", "passage")
PER_DOCUMENT_MAX = 20
MATCHES = ("any", "all", "text", "phrase", "substring")
ORDERS = ("relevance", "recent")
#: ``order_by`` values besides ``meta.<key>``.
ORDER_BY = ("valid_from", "recorded_from")
#: The matches ``prefix=True`` / ``with_title=True`` apply to (the knowledge service refuses the others).
PREFIX_MATCHES = ("all", "text", "phrase")
TITLE_MATCHES = ("all", "phrase", "substring")
#: The classic recall lists at most this many hits; the paged one (any paged option named) up to PAGED_LIMIT.
CLASSIC_LIMIT = 100
PAGED_LIMIT = 500
MAX_META_KEYS = 16
MAX_VALUES = 50
#: What a recall answers while the substring index is still being built (``kind``, ``reason``, seconds to wait).
NOT_READY_KIND = "not_available"
SUBSTRING_NOT_READY = "substring_index_building"
SUBSTRING_RETRY_S = 5
_META_KEY = re.compile(r"[\w.:\- ]{1,64}")
_RECALL_BASE = ("query", "scope", "kinds", "as_of", "limit")
_RECALL_OPTIONS = ("source_app", "granularity", "per_document", "match", "order", "offset")
#: Owner options with a named argument that ``options`` may still carry (as before they were named).
_RECALL_FILTERS = ("prefix", "with_title", "meta", "locator_prefix", "locator_prefix_not", "order_by", "freshness",
                   "dates", "facets", "matched_terms")
#: Naming any of these asks for the paged answer (``freshness``, ``dates`` and ``matched_terms`` do not).
_PAGED = ("match", "order", "offset", "prefix", "with_title", "meta", "locator_prefix", "locator_prefix_not", "order_by",
          "facets")
#: What ``facets`` may count by.
FACETS = ("origin_app", "kind")
#: ``source_app`` takes one app or a list of up to this many.
MAX_SOURCE_APPS = 50
#: ``recent``: how its items may be grouped and ordered, and the most it lists in one page.
RECENT_GROUPS = ("app", "kind", "day", "none")
RECENT_ORDER_BY = ("recorded_from", "valid_from")
RECENT_LIMIT = 500
TZ_OFFSET_MAX = 840
#: ``get``: the most URIs one call reads.
GET_MAX = 100


def _granularity(value: Any) -> str | None:
    if value is None:
        return None
    if value not in GRANULARITIES:
        raise ValueError("granularity must be 'document' or 'passage'")
    return value


def _per_document(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= PER_DOCUMENT_MAX:
        raise ValueError(f"per_document must be an integer from 1 to {PER_DOCUMENT_MAX}")
    return value


def _choice(value: Any, name: str, allowed: tuple[str, ...]) -> str | None:
    if value is None:
        return None
    if value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(repr(v) for v in allowed)}")
    return value


def _source_app(value: Any) -> str | list | None:
    """One origin app (a string, as before) or a list of 1 to ``MAX_SOURCE_APPS`` app names."""
    if value is None or isinstance(value, str):
        return value
    if (not isinstance(value, (list, tuple)) or not value or len(value) > MAX_SOURCE_APPS
            or not all(isinstance(item, str) and item and "\x00" not in item for item in value)):
        raise ValueError(f"source_app must be a string or a list of 1 to {MAX_SOURCE_APPS} non-empty strings")
    return list(value)


def _facets(value: Any) -> list | None:
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or not value or len(set(value)) != len(value)
            or not all(isinstance(item, str) and item in FACETS for item in value)):
        raise ValueError(f"facets must be a list of {' and/or '.join(repr(v) for v in FACETS)}")
    return list(value)


def _offset(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("offset must be an integer >= 0")
    return value


def _flag(value: Any, name: str) -> bool | None:
    if value is not None and type(value) is not bool:
        raise ValueError(f"{name} must be True or False")
    return value


def _scalar(value: Any, name: str) -> Any:
    if isinstance(value, bool) or (isinstance(value, str) and "\x00" not in value):
        return value
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    raise ValueError(f"{name} values must be strings, numbers or booleans")


def _meta(value: Any) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not value or len(value) > MAX_META_KEYS:
        raise ValueError(f"meta must be a dict of 1 to {MAX_META_KEYS} keys")
    out = {}
    for key, wanted in value.items():
        if not isinstance(key, str) or not _META_KEY.fullmatch(key):
            raise ValueError("meta keys must be 1 to 64 letters, digits, spaces or _ . : -")
        if isinstance(wanted, (list, tuple)):
            if not wanted or len(wanted) > MAX_VALUES:
                raise ValueError(f"meta lists must hold 1 to {MAX_VALUES} values")
            out[key] = [_scalar(item, "meta") for item in wanted]
        else:
            out[key] = _scalar(wanted, "meta")
    return out


def _prefixes(value: Any, name: str) -> list | None:
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or not value or len(value) > MAX_VALUES
            or not all(isinstance(item, str) and item and "\x00" not in item for item in value)):
        raise ValueError(f"{name} must be a list of 1 to {MAX_VALUES} non-empty strings")
    return list(value)


def _order_by(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not (value in ORDER_BY or (
            value.startswith("meta.") and _META_KEY.fullmatch(value[5:]))):
        raise ValueError("order_by must be 'valid_from', 'recorded_from' or 'meta.<key>'")
    return value


def _limit(value: Any, paged: bool) -> Any:
    """Integers are checked like the knowledge service does (0 to 100, or to 500 with a paged option); any other value
    is sent as before and left to the service."""
    if isinstance(value, int) and not isinstance(value, bool):
        if not 0 <= value <= PAGED_LIMIT:
            raise ValueError(f"limit must be an integer from 0 to {PAGED_LIMIT}")
        if value > CLASSIC_LIMIT and not paged:
            raise ValueError(f"limit above {CLASSIC_LIMIT} needs a paged option (match, order or offset)")
    return value


_FILTER_CHECKS = {
    "prefix": lambda v: _flag(v, "prefix"), "with_title": lambda v: _flag(v, "with_title"), "meta": _meta,
    "locator_prefix": lambda v: _prefixes(v, "locator_prefix"),
    "locator_prefix_not": lambda v: _prefixes(v, "locator_prefix_not"), "order_by": _order_by,
    "freshness": lambda v: _flag(v, "freshness"), "dates": lambda v: _flag(v, "dates"), "facets": _facets,
    "matched_terms": lambda v: _flag(v, "matched_terms"),
}


def _filters(named: dict, extra: dict) -> dict:
    """The named filter options, checked; one given both by name and in ``options`` is refused. A filter that only
    ``options`` carries (as callers did before it was named) is checked the same way and moved to the named set."""
    out = {}
    for name, check in _FILTER_CHECKS.items():
        value = named[name]
        if name in extra:
            if value is not None:
                raise ValueError(f"{name} is given twice: as the named argument and in options")
            value = extra.pop(name)
        out[name] = check(value)
    return out


def _cross_check(args: dict) -> None:
    """The combinations the knowledge service refuses."""
    if args.get("prefix") and args.get("match") not in PREFIX_MATCHES:
        raise ValueError(f"prefix applies to match {', '.join(PREFIX_MATCHES)}")
    if args.get("with_title") and args.get("match") not in TITLE_MATCHES:
        raise ValueError(f"with_title applies to match {', '.join(TITLE_MATCHES)}")
    if args.get("order_by") is not None and args.get("order") != "recent":
        raise ValueError("order_by applies to order 'recent'")


def _not_ready(answer: dict, match: Any) -> dict:
    """A substring search the service cannot run yet (its index is being built) gets a stable, recognisable shape."""
    if answer.get("ok") or match != "substring":
        return answer
    result = answer.get("result") if isinstance(answer.get("result"), dict) else {}
    text = f"{answer.get('error') or ''} {result.get('error') or ''}".lower()
    if "substring index" not in text:     # other not_available answers (no store, no model) keep their kind
        return answer
    out = {**answer, "kind": NOT_READY_KIND, "reason": SUBSTRING_NOT_READY, "retry_after_s": SUBSTRING_RETRY_S}
    if isinstance(result.get("substring_index"), dict):
        out["substring_index"] = result["substring_index"]
    return out


def _extra_options(options: Any) -> dict:
    """Pass-through options for recall: checked only for shape here, validated by the knowledge service itself."""
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise ValueError("options must be a dict")
    for name, value in options.items():
        if not isinstance(name, str) or not name:
            raise ValueError("options keys must be non-empty strings")
        if name in _RECALL_BASE or name in _RECALL_OPTIONS or name == "timeout_s":
            raise ValueError(f"options cannot set {name}: pass it as the named argument")
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"options[{name!r}] is not JSON serializable: {exc}") from None
    return dict(options)


def _older_owner(answer: dict, sent: tuple[str, ...]) -> dict:
    """Name the options an older knowledge service refused, so the caller can decide (nothing is retried without them)."""
    if answer.get("ok") or answer.get("kind") != "tool_error" or not sent:
        return answer
    low = str(answer.get("error") or "").lower()
    refused = [name for name in sent if re.search(rf"(?<![a-z0-9_]){re.escape(name.lower())}(?![a-z0-9_])", low)]
    if not refused or not any(word in low for word in ("extra", "not permitted", "unexpected", "unknown")):
        return answer
    return {**answer, "unsupported": refused,
            "hint": f"{OWNER} does not accept {', '.join(refused)} (an older version): update it or call without them"}


@never_raises(OWNER)
def recall(query, scope=None, kinds=None, as_of=None, limit=10, *, source_app=None, granularity=None,
           per_document=None, match=None, order=None, offset=None, prefix=None, with_title=None, meta=None,
           locator_prefix=None, locator_prefix_not=None, order_by=None, freshness=None, dates=None, facets=None,
           matched_terms=None, options=None, timeout_s=30):
    """Search the central memory. Every keyword option is sent only when given (the owner's defaults apply).

    ``source_app`` keeps the items of one app, or of any app of a list (up to 50). ``granularity`` is ``"document"`` (owner default: each document once) or
    ``"passage"`` (rank passages; each hit adds ``chunk_uri`` and ``also_in``); ``per_document`` (1-20, owner default 2)
    caps the passages listed from one document. ``match`` (``"any"``/``"all"``/``"text"``/``"phrase"``/
    ``"substring"``), ``order`` (``"relevance"``/``"recent"``), ``offset`` (>= 0) and the filters ``prefix`` (bool, with
    match all/text/phrase), ``with_title`` (bool, with match all/phrase/substring), ``meta`` (``{key: value or
    [values]}``), ``locator_prefix`` / ``locator_prefix_not`` (lists of strings) and ``order_by`` (``"valid_from"``,
    ``"recorded_from"`` or ``"meta.<key>"``, with order recent) ask for the paged answer, which adds ``total``,
    ``has_more``, ``terms`` and ``freshness``; ``freshness`` (bool) adds or leaves out that block. ``limit`` is 0 to
    100, or up to 500 with a paged option (0 with a paged option: the count alone). They are checked here as the
    service checks them. ``dates`` (bool) adds ``valid_from``, ``valid_to`` and ``recorded_from`` to each hit (the paged
    answer has them unless False). ``facets`` (a list of ``"origin_app"`` and/or ``"kind"``) adds the exact counts of
    the whole result list (``facets: {origin_app: {app: n}, kind: {kind: n}}``) and asks for the paged answer.
    ``matched_terms`` (bool) adds to each hit ``matched_terms`` (the query words found) and ``matched_words`` (the
    words of the text they matched), to highlight. A ``substring`` search whose index is still being built answers ``{"ok": False, "kind":
    "not_available", "reason": "substring_index_building", "retry_after_s": 5}``: ask again later.
    ``options`` holds further owner options sent as they are: they are only checked to be JSON serializable and not
    to repeat a named argument (a filter above may still come in ``options``: it is checked like the named one)."""
    extra = _extra_options(options)
    args = {"query": _text(query, "query"), "scope": scope, "kinds": kinds, "as_of": as_of,
            "source_app": _source_app(source_app), "granularity": _granularity(granularity),
            "per_document": _per_document(per_document), "match": _choice(match, "match", MATCHES),
            "order": _choice(order, "order", ORDERS), "offset": _offset(offset),
            **_filters({"prefix": prefix, "with_title": with_title, "meta": meta, "locator_prefix": locator_prefix,
                        "locator_prefix_not": locator_prefix_not, "order_by": order_by, "freshness": freshness,
                        "dates": dates, "facets": facets, "matched_terms": matched_terms},
                       extra)}
    _cross_check(args)
    args["limit"] = _limit(limit, any(args[name] is not None for name in _PAGED))
    args.update(extra)
    sent = tuple(name for name in (*_RECALL_OPTIONS, *_RECALL_FILTERS, *extra) if args[name] is not None)
    return _not_ready(_older_owner(_read("recall", args, timeout_s), sent), args["match"])


def _integer(value: Any, name: str, low: int, high: int | None = None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        raise ValueError(f"{name} must be an integer from {low} to {high}" if high is not None
                         else f"{name} must be an integer >= {low}")
    return value


def _moment(value: Any, name: str) -> str | None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _names(value: Any, name: str) -> list | None:
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or not value or len(value) > MAX_VALUES
            or not all(isinstance(item, str) and item and "\x00" not in item for item in value)):
        raise ValueError(f"{name} must be a list of 1 to {MAX_VALUES} non-empty strings")
    return list(value)


@never_raises(OWNER)
def recent(since=None, *, until=None, scope=None, source_app=None, kinds=None, include_operational=None, as_of=None,
           limit=None, offset=None, group_by=None, order_by=None, freshness=None, tz_offset_minutes=None, counts=None,
           timeout_s=30):
    """What the central memory recorded last, newest first, without a query (``mopple_recent``).

    Every option is sent only when given (the owner's defaults apply). ``since`` is an ISO date or timestamp, or a
    duration back from now (``"30m"``, ``"12h"``, ``"7d"``, ``"2w"``, ``"P7D"``); ``until`` an ISO timestamp.
    ``source_app`` is one app or a list of up to 50; ``kinds`` a list. ``group_by`` (``"app"``, ``"kind"``, ``"day"``,
    ``"none"``) names each item's group and adds ``groups: [{key, count}]``; ``order_by`` is ``"recorded_from"`` (owner
    default) or ``"valid_from"``; ``limit`` 0 to 500, ``offset`` >= 0; ``tz_offset_minutes`` (-840 to 840) sets the days.
    ``counts`` (owner default true) adds ``total`` and ``facets: {app, kind, day}`` for the whole window;
    ``freshness=True`` adds, per app, its newest item and its last import. ``include_operational`` also lists the
    operational kinds. The answer is ``{items: [{uri, title, kind, app, valid_from, recorded_from, change: "new" |
    "changed", group?}], total, has_more, groups, facets, ...}`` under ``result``. An older knowledge service answers
    ``kind: "tool_missing"``."""
    args = {"since": _moment(since, "since"), "until": _moment(until, "until"), "scope": scope,
            "source_app": _source_app(source_app), "kinds": _names(kinds, "kinds"),
            "include_operational": _flag(include_operational, "include_operational"), "as_of": _moment(as_of, "as_of"),
            "limit": _integer(limit, "limit", 0, RECENT_LIMIT), "offset": _integer(offset, "offset", 0),
            "group_by": _choice(group_by, "group_by", RECENT_GROUPS),
            "order_by": _choice(order_by, "order_by", RECENT_ORDER_BY), "freshness": _flag(freshness, "freshness"),
            "tz_offset_minutes": _integer(tz_offset_minutes, "tz_offset_minutes", -TZ_OFFSET_MAX, TZ_OFFSET_MAX),
            "counts": _flag(counts, "counts")}
    return _read("recent", args, timeout_s)


@never_raises(OWNER)
def get(uris, *, scope=None, as_of=None, include_silenced=None, timeout_s=30):
    """The short card of one URI or of up to 100, in one call (``mopple_get``): ``{items: [card], missing: [uri]}``
    under ``result``, both in the order asked. A card has ``uri``, ``title``, ``kind``, ``app``, ``valid_from``,
    ``recorded_from``, ``change`` and ``silenced``. An item of another scope, silenced (unless ``include_silenced``),
    not valid at ``as_of`` or unknown is listed in ``missing``."""
    if isinstance(uris, str):
        uris = [uris]
    if (not isinstance(uris, (list, tuple)) or not uris or len(uris) > GET_MAX
            or not all(isinstance(uri, str) and uri.strip() for uri in uris)):
        raise ValueError(f"uris must be a URI or a list of 1 to {GET_MAX} URIs")
    args = {"uris": list(uris), "scope": scope, "as_of": _moment(as_of, "as_of"),
            "include_silenced": _flag(include_silenced, "include_silenced")}
    return _read("get", args, timeout_s)


@never_raises(OWNER)
def ask(question, scope=None, *, timeout_s=30):
    return _read("ask", {"question": _text(question, "question"), "scope": scope}, timeout_s)


@never_raises(OWNER)
def around(uri, depth=1, *, timeout_s=30):
    return _read("around", {"uri": _text(uri, "uri"), "depth": depth}, timeout_s)


@never_raises(OWNER)
def where(thing, *, timeout_s=30):
    return _read("where", {"thing": _text(thing, "thing")}, timeout_s)


@never_raises(OWNER)
def recommend(context, *, timeout_s=30):
    return _read("recommend", {"context": _object(context, "context")}, timeout_s)


@never_raises(OWNER)
def entity(name_or_uri, as_of=None, *, timeout_s=30):
    return _read("entity", {"name_or_uri": _text(name_or_uri, "name_or_uri"), "as_of": as_of}, timeout_s)


@never_raises(OWNER)
def ingest(path_or_url, scope=None, *, idempotency_key=None, timeout_s=120):
    locator = _text(os.fspath(path_or_url), "path_or_url")
    if not locator.lower().startswith(("http://", "https://")):
        locator = as_path(locator)
    args = {"path_or_url": locator}
    if scope is not None:
        args["scope"] = scope
    return _write("ingest", args, idempotency_key, timeout_s)


@never_raises(OWNER)
def silence(uri, *, idempotency_key=None, timeout_s=30):
    return _write("silence", {"uri": _text(uri, "uri")}, idempotency_key, timeout_s)


@never_raises(OWNER)
def restore(uri, *, idempotency_key=None, timeout_s=30):
    return _write("restore", {"uri": _text(uri, "uri")}, idempotency_key, timeout_s)


@never_raises(OWNER)
def declare(catalog, *, idempotency_key=None, timeout_s=30):
    return _write("declare", {"catalog": _object(catalog, "catalog")}, idempotency_key, timeout_s)
