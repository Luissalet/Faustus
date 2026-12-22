"""Does the server read tools declared in the middle of a conversation?

Some chat formats let a system message anywhere in the conversation carry its
own tool definitions, and the model calls them like the ones at the start. A
tool that arrives late can then be declared where it arrives, and nothing that
the server already read changes (src/late_tools.py).

Measured, never assumed from a model's name: the server is asked to tokenize
one small conversation twice (``/tokenize`` with chat messages), with and
without a definition in its second system message. It has to show up, and after
the text that comes before it. No generation is involved.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from src.turn_reasoning import Post, _post_json, _root

_WORDS = "quartz lantern meadow "
_BEFORE = _WORDS * 24
_KNOWN_S, _UNKNOWN_S, _MAX = 6 * 3600.0, 300.0, 64
_lock = threading.Lock()
_cache: Dict[Tuple[str, str], Tuple[float, Optional[bool]]] = {}


def _conversation(declared: bool) -> List[Dict[str, Any]]:
    late: Dict[str, Any] = {"role": "system", "content": "One more thing."}
    if declared:
        late["tools"] = [{"type": "function", "function": {
            "name": "lookup", "description": _WORDS * 24,
            "parameters": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}}]
    return [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hello."},
            {"role": "assistant", "content": _BEFORE}, late, {"role": "user", "content": "Look up A."}]


def measure(base_url: str, model: str, *, post: Optional[Post] = None, timeout: float = 3.0) -> Optional[bool]:
    """True / False when the server showed it, None when it could not be asked."""
    root = _root(base_url)
    if not root or not model:
        return None

    def tokens(declared: bool) -> Optional[list]:
        answer = (post or _post_json)(root + "/tokenize", {
            "model": model, "messages": _conversation(declared), "add_generation_prompt": True}, timeout)
        found = answer.get("tokens") if isinstance(answer, dict) else None
        return found if isinstance(found, list) and found else None

    try:
        without, declared = tokens(False), tokens(True)
    except Exception:  # noqa: BLE001 - not a server with a chat tokenizer
        return None
    if without is None or declared is None:
        return None
    same = next((i for i, (a, b) in enumerate(zip(without, declared)) if a != b), len(without))
    return len(declared) - len(without) >= 48 and same >= 48


def ensure(base_url: Optional[str], model: Optional[str], *, post: Optional[Post] = None) -> Optional[bool]:
    """The kept answer, or a new one (blocking: call it off the event loop)."""
    root = _root(base_url or "")
    if not root or not model:
        return None
    try:
        from src.llm_core import _is_local_ollama_target, _is_self_hosted_openai_compatible
        if not _is_self_hosted_openai_compatible(base_url) or _is_local_ollama_target(base_url):
            return None
    except Exception:  # noqa: BLE001
        return None
    key = (root, model)
    with _lock:
        at, known = _cache.get(key, (0.0, None))
        if key in _cache and time.monotonic() - at < (_UNKNOWN_S if known is None else _KNOWN_S):
            return known
    found = measure(base_url, model, post=post)
    with _lock:
        # A server that does not answer now does not erase what it showed.
        _cache[key] = (time.monotonic(), known if found is None else found)
        while len(_cache) > _MAX:
            _cache.pop(next(iter(_cache)))
        return _cache[key][1]


def reset_for_tests() -> None:
    with _lock:
        _cache.clear()
