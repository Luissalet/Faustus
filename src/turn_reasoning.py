"""Does the served chat template keep a turn's earlier reasoning in the prompt?

Measured on the route, never assumed from a model's name.

Why it matters. An agent turn is many rounds: reason, call a tool, read the
result, reason again. What the model worked out in round 3 (which rule applies,
in which order the steps must go, what a figure was made of) is only available
to round 9 if the prompt still carries it. Two things decide that:

* the chat template: some render the ``reasoning_content`` of every earlier
  assistant message, some only the newest, some none;
* the loop: it used to keep the newest round's reasoning only, for every model
  it had no profile for, and to run follow-up rounds without thinking at all.

Measured on 17-12-2026 against the same served model through two harnesses, on
the same sixteen customer-service tasks: the one that thought on every round
and kept all of the turn's reasoning wrote 2,500 to 12,000 reasoning tokens per
task, most of it at the two or three decision points, and one line ("next
record") on routine rounds. This loop, thinking on the first round only, made
every policy decision of the four tasks it lost with no reasoning at all.
Thinking on every round had been tried on 15-12 and cost five times the output
for no gain, because each round started from nothing and re-derived the turn;
with the earlier reasoning in the prompt a routine round has little to add.

How it is measured. The server is asked to count the tokens of one small
history twice (``/tokenize`` with chat messages, vLLM), once with reasoning on
an earlier assistant message of the turn and once without. If the count grows,
the template renders it. llama-server has no chat tokenizer endpoint but
returns the rendered prompt (``/apply-template``), where the marker text is
looked for. No generation is involved and nothing is inferred when neither
endpoint answers: unknown stays "does not keep".

Scope. A template that renders every earlier reasoning would also carry the
reasoning of finished turns forever. ``scope_to_current_turn`` removes it from
the copy that goes on the wire: reasoning belongs to the request it served.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

_MARKER = "quartz lantern meadow "
_REASONING = _MARKER * 24
_MIN_GROWTH = 24  # tokens; the marker text is ~70, so half of it is unmistakable
_TTL_KNOWN = 6 * 3600.0
_TTL_UNKNOWN = 300.0
_MAX = 128

_lock = threading.Lock()
_cache: Dict[Tuple[str, str], Tuple[float, Optional[bool]]] = {}

Post = Callable[[str, Dict[str, Any], float], Any]


def _root(base_url: str) -> str:
    from src.engine_controls import _schema_base
    base = _schema_base(base_url or "")
    return base[:-len("/v1")] if base else ""


def _post_json(url: str, body: Dict[str, Any], timeout: float) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


def _probe_histories() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """One turn with two tool rounds; the second copy carries reasoning on the
    EARLIER assistant message, which is the one a newest-only template drops."""
    def call(call_id: str, key: str) -> Dict[str, Any]:
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": "lookup", "arguments": json.dumps({"key": key})}}]}

    def history() -> List[Dict[str, Any]]:
        return [{"role": "user", "content": "Look up A, then B."},
                call("c1", "A"), {"role": "tool", "tool_call_id": "c1", "content": "one"},
                call("c2", "B"), {"role": "tool", "tool_call_id": "c2", "content": "two"}]

    plain, carrying = history(), history()
    carrying[1]["reasoning_content"] = _REASONING
    return plain, carrying


_PROBE_TOOLS = [{"type": "function", "function": {
    "name": "lookup", "description": "Look up a record.",
    "parameters": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}}]


def measure(base_url: str, model: str, *, post: Optional[Post] = None, timeout: float = 3.0) -> Optional[bool]:
    """True / False when the server showed it, None when it could not be asked."""
    root = _root(base_url)
    if not root or not model:
        return None
    send = post or _post_json
    plain, carrying = _probe_histories()
    thinking = {"enable_thinking": True}

    def count(messages: List[Dict[str, Any]]) -> Optional[int]:
        answer = send(root + "/tokenize", {"model": model, "messages": messages, "tools": _PROBE_TOOLS,
                                           "add_generation_prompt": True, "chat_template_kwargs": thinking}, timeout)
        value = answer.get("count") if isinstance(answer, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    try:
        without, with_reasoning = count(plain), count(carrying)
        if without is not None and with_reasoning is not None:
            return with_reasoning - without >= _MIN_GROWTH
    except Exception:  # noqa: BLE001 - not a server with a chat tokenizer; try the template endpoint
        pass
    try:
        answer = send(root + "/apply-template", {"messages": carrying, "tools": _PROBE_TOOLS,
                                                 "chat_template_kwargs": thinking}, timeout)
        prompt = answer.get("prompt") if isinstance(answer, dict) else None
        if isinstance(prompt, str) and prompt:
            return _MARKER.strip() in prompt
    except Exception:  # noqa: BLE001 - unknown stays unknown
        pass
    return None


def _key(base_url: str, model: str) -> Optional[Tuple[str, str]]:
    root = _root(base_url)
    return (root, model) if root and model else None


def _cached(key: Tuple[str, str]) -> Tuple[bool, Optional[bool]]:
    entry = _cache.get(key)
    if not entry:
        return False, None
    at, value = entry
    ttl = _TTL_UNKNOWN if value is None else _TTL_KNOWN
    return (time.monotonic() - at < ttl), value


def keeps_turn_reasoning(base_url: str, model: str) -> bool:
    """Cache read only: safe on the generation path."""
    key = _key(base_url, model)
    if key is None:
        return False
    with _lock:
        _fresh, value = _cached(key)
        # A measured answer outlives its freshness until the next measurement
        # replaces it: flipping mid-turn would rewrite a prompt already sent.
        return value is True


def ensure(base_url: str, model: str, *, measure_fn: Callable[..., Optional[bool]] = measure,
           timeout: float = 3.0) -> Optional[bool]:
    """Measure once per route and model (blocking: call it off the event loop,
    at the start of a turn). A failed measurement never erases a known answer."""
    key = _key(base_url, model)
    if key is None:
        return None
    with _lock:
        fresh, value = _cached(key)
        if fresh:
            return value
        previous = value
    measured = measure_fn(base_url, model, timeout=timeout)
    with _lock:
        if measured is None and previous is not None:
            measured = previous
        _cache[key] = (time.monotonic(), measured)
        while len(_cache) > _MAX:
            _cache.pop(min(_cache, key=lambda item: _cache[item][0]))
    return measured


def reset_for_tests() -> None:
    with _lock:
        _cache.clear()


def current_turn_start(messages: List[Dict[str, Any]]) -> int:
    """Index of the message that opened the request being worked on: the last
    user message that came from the conversation itself. Notes the harness
    adds mid-turn are user-role too and do not start a turn."""
    stamped = [i for i, m in enumerate(messages)
               if isinstance(m, dict) and m.get("role") == "user" and "_history_index" in m]
    if stamped:
        return stamped[-1]
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if isinstance(m, dict) and m.get("role") == "user" and not m.get("_harness_note"):
            return i
    return 0


def scope_to_current_turn(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The same history with the reasoning of finished turns removed. Returns
    the list it was given when there is nothing to remove; never mutates it."""
    start = current_turn_start(messages)
    if not any(isinstance(m, dict) and m.get("role") == "assistant" and "reasoning_content" in m
               for m in messages[:start]):
        return messages
    out: List[Dict[str, Any]] = []
    for i, m in enumerate(messages):
        if i < start and isinstance(m, dict) and m.get("role") == "assistant" and "reasoning_content" in m:
            m = {k: v for k, v in m.items() if k not in ("reasoning_content", "_reasoning_origin")}
        out.append(m)
    return out
