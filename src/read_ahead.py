"""Have the model's server read a chat again while the person writes.

The server keeps what it read of a chat until it needs the room for others.
Coming back to a long one after that, it read all of it once more after Enter:
half a minute for 100,000 tokens. What a chat has in front does not change from
turn to turn (src/prompt_layout.py), so the last request of the chat is the
beginning of the next one. When the person starts to write, it is sent again
with room for one token: what the server still has costs nothing, and what it
lost is read during the seconds the message takes to write.

Only for a server of one's own, where nobody pays by the token; never while the
chat is working, and never twice in `FRESH_S`. In the family's queue it goes as
work nobody waits for, so it does not hold up anyone; on an engine of this
computer it waits for its turn, does not start the engine, and gives way to the
first request of a person. The answer is thrown away.

The requests are kept in memory only: a few chats, with a limit of size, and a
deleted chat's goes with it.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Set

logger = logging.getLogger(__name__)

#: Chats whose last request is kept, and characters among all of them.
KEEP_CHATS, KEEP_CHARS = 8, 24_000_000
#: Below this the server reads it in a second or two: not worth a request.
WORTH_CHARS = 24_000
#: The server read the chat this recently: it still has it.
FRESH_S = 90.0
#: A reading ahead that takes longer than this is let go.
LIMIT_S = 180.0

_lock = threading.Lock()
_last: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_tasks: Set[asyncio.Task] = set()
_reading = False


def _enabled() -> bool:
    try:
        from src.settings import get_setting
        return bool(get_setting("agent_read_ahead", True))
    except Exception:  # noqa: BLE001
        return False


def _size(payload: Dict[str, Any]) -> int:
    total = 0
    for message in payload.get("messages") or ():
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            total += sum(len(str(part.get("text") or "")) for part in content if isinstance(part, dict))
    return total


def remember(session_id: Optional[str], url: str, model: str, headers: Dict[str, str], payload: Dict[str, Any]) -> None:
    """Keep the request a chat is about to send, in place of its last one."""
    if not session_id or not payload.get("messages") or not _enabled():
        return
    size = _size(payload)
    with _lock:
        before = _last.get(session_id)
        # A short question about the chat (a title, a check) is not the chat.
        if before and not payload.get("tools") and size * 2 < before["size"]:
            return
        _last.pop(session_id, None)
        if size < WORTH_CHARS or size > KEEP_CHARS:
            return
        body = {k: v for k, v in payload.items() if k not in ("stream_options", "max_completion_tokens")}
        body.update(stream=False, max_tokens=1)
        _last[session_id] = {"url": url, "model": model, "headers": dict(headers), "body": body, "size": size,
                             "at": time.monotonic()}
        while len(_last) > KEEP_CHATS or sum(kept["size"] for kept in _last.values()) > KEEP_CHARS:
            _last.popitem(last=False)


def forget(session_id: str) -> None:
    with _lock:
        _last.pop(session_id, None)


def begin(session_id: str) -> str:
    """Start reading the chat ahead, on the running loop. What was done, in a word."""
    global _reading
    if not _enabled():
        return "off"
    with _lock:
        kept = _last.get(session_id)
        if kept is None:
            return "nothing"
        if time.monotonic() - kept["at"] < FRESH_S:
            return "fresh"
        if _reading:
            return "busy"
        _reading = True
        kept["at"] = time.monotonic()
    task = asyncio.get_running_loop().create_task(_read(session_id, kept), name="read-ahead")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return "reading"


async def _read(session_id: str, kept: Dict[str, Any]) -> None:
    global _reading
    started = time.monotonic()
    try:
        response = await asyncio.wait_for(_send(kept), LIMIT_S)
        if response.status_code != 200:
            logger.info("[read-ahead] chat %s: the server said %s", session_id[:8], response.status_code)
            return
        usage = response.json().get("usage") or {}
        total = usage.get("prompt_tokens")
        had = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        logger.info("[read-ahead] chat %s: %s tokens, the server still had %s, %.1f s",
                    session_id[:8], total, "?" if had is None else had, time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - nothing depends on it
        logger.debug("[read-ahead] chat %s: %s", session_id[:8], exc)
    finally:
        with _lock:
            _reading = False


async def _send(kept: Dict[str, Any]) -> Any:
    from src import llm_core, model_line
    from src.hoard_link import modelq
    url, headers = kept["url"], kept["headers"]
    if llm_core._is_host_dead(url):
        raise ConnectionError("the server does not answer")
    client = llm_core._get_http_client()
    timeout = llm_core.httpx.Timeout(LIMIT_S, connect=5.0)
    if llm_core.is_sparks_url(url):
        with modelq.nobody():
            # Fresh: an answer the queue kept would not make the server read.
            headers = {**headers, **model_line.headers("background", "read-ahead"), "X-Hoard-Fresh": "1"}
        return await model_line.post(client, url, headers=headers, json=kept["body"], timeout=timeout)
    async with llm_core._local_model_slot(url, kept["model"], "background", start_engine=False):
        return await client.post(url, headers=headers, json=kept["body"], timeout=timeout)


def reset_for_tests() -> None:
    global _reading
    with _lock:
        _last.clear()
        _reading = False
