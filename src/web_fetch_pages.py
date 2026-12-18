"""Short-lived, session-private copies of web text that did not fit in a tool result.

The offset counts characters in the extracted text followed by any labelled
capture. It never refers to bytes in the original HTTP response. Reading an
expired id must fail locally, even when the caller also provided a valid URL.
"""
from __future__ import annotations

import re
import secrets
import sys
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass

from src.constants import MAX_OUTPUT_CHARS

_MAX_PAGES = 64
_MAX_BYTES = 64 * 1024 * 1024
_LIFETIME = 30 * 60
_lock = threading.Lock()


@dataclass(eq=False)
class Session:
    session_id: str
    owner: str
    project: str


@dataclass
class _Page:
    session: Session
    url: str
    text: str
    size: int
    expires: float
    partial: bool
    browser: bool
    capture_start: int | None
    fetched_bytes: int | None


# A fetch holds its session identity from before the first await. Deleting a
# session invalidates pending writes even if the same id is immediately reused.
_sessions = weakref.WeakValueDictionary()
_pages: OrderedDict[str, _Page] = OrderedDict()


def session(ctx: dict) -> Session | None:
    key = tuple(str(ctx.get(k) or "") for k in ("session_id", "owner", "project_id"))
    if not key[0].strip():
        return None
    with _lock:
        return _sessions.setdefault(key, Session(*key))


def forget(session_id: str | None = None) -> None:
    with _lock:
        for key in list(_sessions):
            if session_id is None or key[0] == session_id:
                _sessions.pop(key, None)
        for key, page in list(_pages.items()):
            if session_id is None or page.session.session_id == session_id:
                del _pages[key]


def _prune() -> None:
    now = time.monotonic()
    for key in [key for key, page in _pages.items() if page.expires <= now]:
        del _pages[key]


def _save(scope: Session | None, url: str, text: str, partial: bool, browser: bool,
          capture_start: int | None, fetched_bytes: int | None) -> str:
    if scope is None:
        return ""
    # One non-BMP character can widen the whole string in memory.
    size = sys.getsizeof(text) + sys.getsizeof(url)
    if size > _MAX_BYTES:
        return ""
    key = secrets.token_hex(12)
    with _lock:
        if _sessions.get((scope.session_id, scope.owner, scope.project)) is not scope:
            return ""
        _prune()
        _pages[key] = _Page(scope, url, text, size, time.monotonic() + _LIFETIME, partial, browser,
                            capture_start, fetched_bytes)
        used = sum(p.size for p in _pages.values())
        while len(_pages) > _MAX_PAGES or used > _MAX_BYTES:
            used -= _pages.popitem(last=False)[1].size
    return key


def _with_output(result: dict, output: str, fetched_bytes: int | None) -> dict:
    result["output"] = output
    if result["truncated"]:
        result["output_bytes"] = len(output.encode("utf-8", "replace"))
        result["kept_bytes"] = (fetched_bytes if result["download_truncated"] and fetched_bytes is not None
                                else result["output_bytes"])
    return result


def preview(scope: Session | None, url: str, prefix: str, text: str, capture: str = "", *,
            partial: bool = False, fetched_bytes=None, browser: bool = False) -> dict:
    """Keep the original before reserving space for the capture and the continuation hint."""
    clipped = len(prefix) + len(text) + len(capture) > MAX_OUTPUT_CHARS
    result = {"exit_code": 0, "untrusted_content": True, "download_truncated": partial,
              "output_truncated": clipped, "truncated": partial or clipped}
    if clipped:
        key = _save(scope, url, text + capture, partial, browser, len(text) if capture else None, fetched_bytes)
        hint = "[Preview truncated. The omitted text was not retained.]\n"
        if key:
            result["page_id"] = key
            hint = (f'[Preview truncated. Use web_fetch with the same url, page_id="{key}" '
                    'and offset={offset} to continue or query="..." to search the saved text.]\n')
        # Reserve space for the offset and explicitly separate any non-contiguous preview parts.
        gap = "\n[...page text omitted...]" if capture else ""
        available = max(0, MAX_OUTPUT_CHARS - len(hint.format(offset=MAX_OUTPUT_CHARS)) - len(prefix) - len(gap))
        body_end = min(len(text), max(min(2000, available), available - len(capture)))
        shot_end = min(len(capture), available - body_end)
        result.update(body_truncated=body_end < len(text), capture_truncated=shot_end < len(capture))
        offset = body_end if body_end < len(text) else body_end + shot_end
        if key:
            result.update(next_offset=offset, total_chars=len(text) + len(capture))
        note = hint.format(offset=offset)
        output = prefix[:MAX_OUTPUT_CHARS - len(note)] + note + text[:body_end]
        if shot_end:
            output += (gap if body_end < len(text) else "") + capture[:shot_end]
    else:
        output = prefix + text + capture
    return _with_output(result, output, fetched_bytes)


def read(scope: Session | None, url: str, args: dict, ctx: dict) -> dict:
    def error(detail):
        return {"error": "web_fetch: " + detail, "exit_code": 1}

    key = args.get("page_id")
    disabled = ctx.get("disabled_tools") or ()
    policy = ctx.get("tool_policy")
    if "web_fetch" in disabled or (policy is not None and policy.blocks("web_fetch")):
        return error("web_fetch is disabled")
    if not isinstance(key, str) or not key:
        return error("a saved page_id is required for offset or query")
    with _lock:
        _prune()
        page = _pages.get(key)
        if page is None or page.session is not scope or page.url != url:
            return error("saved page not found in this session or expired")
        _pages.move_to_end(key)
    if page.browser and any(name in disabled for name in (
            "builtin_browser", "mcp__builtin_browser__browser_navigate", "mcp__builtin_browser__browser_snapshot")):
        return error("browser access is disabled")
    start = args.get("offset", 0)
    query = args.get("query", "")
    if type(start) is not int or not 0 <= start <= len(page.text):
        return error("offset must be a character position in the saved page")
    if not isinstance(query, str) or len(query) > 512:
        return error("query must be a string of at most 512 characters")
    result = {"exit_code": 0, "untrusted_content": True, "page_id": key,
              "total_chars": len(page.text), "download_truncated": page.partial,
              "web_sources": [{"url": url, "title": url}]}
    note = "[Partial download] " if page.partial else ""
    if query:
        match = re.compile(re.escape(query), re.IGNORECASE).search(page.text, start)
        if not match:
            result.update(found=False, offset=start, truncated=page.partial, output_truncated=False)
            return _with_output(result, note + "No match in the saved text from this offset.", page.fetched_bytes)
        result.update(found=True, match_offset=match.start())
        start = max(start, match.start() - 400)
    end = min(len(page.text), start + MAX_OUTPUT_CHARS - 256)
    more = end < len(page.text)
    result.update(offset=start, end=end, truncated=more or page.partial, output_truncated=more)
    if more:
        result["next_offset"] = end
    follow = f", next offset={end}" if more else ""
    if page.browser:
        result["read_with"] = "integrated_browser"
        note += "[Browser snapshot] "
    if page.capture_start is not None and end > page.capture_start:
        result.update(from_capture=True, capture_start=page.capture_start)
        note += f"[Screenshot interpretation from char {page.capture_start}] "
    header = f"{note}[Saved web page {key}, chars {start}..{end} of {len(page.text)}{follow}]\n"
    return _with_output(result, header + page.text[start:end], page.fetched_bytes)
