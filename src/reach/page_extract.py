"""One browser visit, one readiness signal, and visible text in DOM order."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict, defaultdict, deque

from src import browser_lanes
from src.browser_extraction import detect_restricted_access
from src.constants import MAX_OUTPUT_CHARS
from src.contracts.base import now_iso
from src.hoard_link.web import safety
from src.reach.browser import BrowserRequest, _profile_use, browser_for
from src.reach.extract import _safe_ref

# The selectors are arguments, never script fragments. Test readiness and
# collect in the same animation frame so a re-render cannot swap the nodes.
_READ = r"""({selector, wait}) => {
    const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
    const matches = css => document.querySelectorAll(css);
    try {
        const nodes = matches(selector || 'body');
        if (wait && !Array.from(matches(wait)).some(visible)) return false;
        const rows = [];
        let left = 24000, truncated = false;
        outer: for (const node of nodes) {
            if (!visible(node)) continue;
            const text = node.innerText || '';
            for (const part of selector ? [text] : text.split('\n')) {
                const value = part.trim();
                if (!value) continue;
                if (rows.length === 100 || !left) { truncated = true; break outer; }
                rows.push(value.slice(0, left));
                left -= value.length;
                if (left < 0) { truncated = true; break outer; }
            }
        }
        if (!rows.length && !wait) return false;
        return {rows, truncated, title: document.title.slice(0, 256), url: location.href,
                pageText: (document.body?.innerText || '').slice(0, 10000)};
    } catch (error) {
        if (error.name === 'SyntaxError') return {invalid: true};
        throw error;
    }
}"""

# Only fingerprints are retained. A fresh worker or eviction gives a full read.
_history = OrderedDict()
_lock = threading.Lock()


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _result(request, owner, snapshot, status):
    rows = snapshot["rows"]
    result = dict(url=_safe_ref(snapshot["url"]), title=snapshot["title"], status=status,
                  fetched_at=now_iso(), untrusted_content=True, truncated=snapshot["truncated"],
                  view="full", items=[], moved=[], removed=[])
    # A revision must never attest to rows the native chat tool trimmed away.
    budget = MAX_OUTPUT_CHARS - len(json.dumps(result, ensure_ascii=False)) - 256
    for pos, text in enumerate(rows, 1):
        item = {"position": pos, "text": text}
        cost = len(json.dumps(item, ensure_ascii=False)) + 2
        if cost > budget:
            result["truncated"] = True
            if budget > 80:
                # Bound even strings full of JSON escapes.
                item["text"] = text[:budget - 40]
                while len(json.dumps(item, ensure_ascii=False)) > budget:
                    item["text"] = item["text"][:len(item["text"]) // 2]
                result["items"].append(item)
            break
        result["items"].append(item)
        budget -= cost
    if result["truncated"]:
        return result
    scope = _digest([owner, request.profile, request.url, snapshot["url"], request.selector, request.wait_for])
    hashes = tuple(map(_digest, rows))
    revision = _digest([scope, hashes])
    result["revision"] = revision
    with _lock:
        before = _history.get((scope, request.since))
        _history[scope, revision] = hashes
        _history.move_to_end((scope, revision))
        if len(_history) > 128:
            _history.popitem(last=False)
    if request.since == revision:
        return dict(result, items=[], view="unchanged")
    if before is None:
        return result
    positions = defaultdict(deque)
    for pos, digest in enumerate(before, 1):
        positions[digest].append(pos)
    added, moved = [], []
    for item, digest in zip(result["items"], hashes):
        if not positions[digest]:
            added.append(item)
        else:
            previous = positions[digest].popleft()
            if previous != item["position"]:
                moved.append({"from": previous, "to": item["position"]})
    removed = sorted(pos for remaining in positions.values() for pos in remaining)
    delta = dict(result, items=added, moved=moved, removed=removed, view="changes")
    return delta if len(json.dumps(delta, ensure_ascii=False)) <= MAX_OUTPUT_CHARS else result


def browse_and_extract(request: BrowserRequest, *, owner=None, _cancel=None):
    deadline = time.monotonic() + request.timeout_s

    def remaining():
        if _cancel is not None and _cancel.is_set():
            raise ValueError("browser extraction cancelled")
        ms = int((deadline - time.monotonic()) * 1000)
        if ms <= 0:
            raise ValueError("browser extraction timed out")
        return ms

    with _profile_use(owner, request.profile, request.timeout_s, _cancel):
        problem = safety.check_url(request.url, safety.PUBLIC)
        if problem:
            raise ValueError(problem)
        with browser_lanes.read_lane(request.url, purpose="reach_browser extract"):
            remaining()
            with browser_for(owner, request.profile).browser_session(headless=True) as context:
                page = context.new_page()
                try:
                    response = page.goto(request.url, wait_until="domcontentloaded", timeout=remaining())
                    if not response or not 200 <= response.status < 300:
                        raise ValueError(f"browser HTTP {response.status if response else 'unavailable'}")
                    signal = page.wait_for_function(_READ, arg={"selector": request.selector, "wait": request.wait_for},
                                                    timeout=remaining())
                    snapshot = signal.json_value()
                    remaining()
                except ValueError:
                    raise
                except Exception as exc:
                    # Playwright exceptions can include the entire signed URL.
                    if type(exc).__name__ == "TimeoutError":
                        raise ValueError("browser extraction timed out waiting for the page or selector") from None
                    raise ValueError("browser extraction failed") from None
                finally:
                    page.close()
    if snapshot.get("invalid"):
        raise ValueError("invalid CSS selector")
    restricted = detect_restricted_access(snapshot["pageText"])
    if restricted:
        raise ValueError("restricted page: " + restricted)
    return _result(request, owner, snapshot, response.status)
