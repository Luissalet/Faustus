"""Stop a model's stream the moment its turn is asked to pause.

A pause used to be read only between two rounds, so "Stop generation" on an
answer with no tools let the model write it to the end where nobody could see
it. `until_paused` relays the stream and, while it relays, asks `stop_when`:
after every chunk and, with a provider that says nothing (a long prompt being
read), a few times a second. The stream is closed on the way out, which
releases the provider's connection and the machine behind it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Callable, Dict, Iterable, Optional

logger = logging.getLogger(__name__)


async def until_paused(
    source,
    stop_when: Optional[Callable[[], bool]],
    state: Dict[str, Any],
    *,
    closing: Iterable[str] = (),
    poll_s: float = 0.2,
) -> AsyncIterator[str]:
    """Yield `source` until `stop_when()` is true; then `closing` and the end.

    `state["paused"]` says which of the two ends it was. `stop_when` may
    consume the request it reports: it is not called again after saying yes.
    """
    def asked() -> bool:
        if state.get("paused"):
            return True
        if stop_when is None:
            return False
        try:
            state["paused"] = bool(stop_when())
        except Exception as err:  # noqa: BLE001 - a broken check never costs the answer
            logger.debug("[pause] check failed: %s", err)
        return bool(state.get("paused"))

    iterator = source.__aiter__()
    try:
        while not asked():
            try:
                chunk = await _next_or_pause(iterator, asked, poll_s)
            except StopAsyncIteration:
                return
            except TimeoutError:
                if state.get("paused"):
                    break
                raise
            yield chunk
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()
    for line in closing:
        yield line


async def _next_or_pause(iterator, asked: Callable[[], bool], poll_s: float):
    """The next chunk, or TimeoutError as soon as `asked()` turns true.

    The wait stays in the caller's task (an HTTP client's cancel scopes must be
    left by the task that entered them), so the poll only moves its deadline.
    """
    loop = asyncio.get_running_loop()
    timer: Optional[asyncio.TimerHandle] = None
    async with asyncio.timeout(None) as limit:
        def look() -> None:
            nonlocal timer
            if asked():
                limit.reschedule(loop.time())
            else:
                timer = loop.call_later(poll_s, look)

        timer = loop.call_later(poll_s, look)
        try:
            return await iterator.__anext__()
        finally:
            timer.cancel()
