"""The night's model calls: they give way to the person, stop at the hour and stay inside the budget.

A call that is running when the person starts a turn in Faustus is dropped and made again once they have finished. With the
family's queue in front of the model (`src/model_line.py`) it is not dropped: the queue pauses it and it goes on where it was.
Only a model on the person's own machines is used unless `night_shift_hosted_models` says otherwise: a night of work
nobody watched must not turn up on a bill.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

QUIET_S = 90.0          # how long the person has to be away from a turn before the night goes on
POLL_S = 1.5


class Stopped(Exception):
    """The night cannot go on: `reason` is window | off | budget | model | hosted."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason, self.detail = reason, detail


def setting(key: str, default: Any) -> Any:
    try:
        from src.settings import get_setting
        value = get_setting(key, default)
        return default if value is None else value
    except Exception:  # noqa: BLE001
        return default


def _own(url: str) -> bool:
    """A model server on the person's machines or their network."""
    from src import period_budget
    return period_budget.provider_of(url)[0] == "local"


def person_active() -> bool:
    try:
        from src import interactive_gate
        return bool(interactive_gate._has_active_chat_stream())  # noqa: SLF001 - the one place that knows
    except Exception:  # noqa: BLE001
        return False


class Brain:
    def __init__(self, owner: str, *, deadline: float, max_tokens: int = 0, spent: int = 0,
                 still_on: Optional[Callable[[], bool]] = None, on_wait: Optional[Callable[[str], None]] = None):
        self.owner, self.deadline, self.max_tokens, self.tokens = owner, deadline, max(0, int(max_tokens or 0)), int(spent or 0)
        self._still_on, self._on_wait = still_on or (lambda: True), on_wait or (lambda _why: None)
        self._last_active = 0.0
        self.calls = 0
        self.model = ""

    # -- may the night go on? ---------------------------------------------------
    def check(self) -> None:
        if time.time() >= self.deadline:
            raise Stopped("window", "the hour came")
        if not self._still_on():
            raise Stopped("off", "it was switched off or stopped")
        if self.max_tokens and self.tokens >= self.max_tokens:
            raise Stopped("budget", f"{self.tokens} tokens used of {self.max_tokens}")

    async def clear_way(self) -> None:
        """Wait while the person uses Faustus; stop when a budget, the breaker or the hour says so."""
        from src import period_budget
        waiting = False
        while True:
            self.check()
            if person_active():
                self._last_active = time.time()
            quiet = time.time() - self._last_active >= QUIET_S
            info = period_budget.gate("night_shift", self._url(), unattended=True) if quiet else None
            if quiet and info is None:
                if waiting:
                    self._on_wait("")
                return
            if info is not None and info.get("kind") != "interactive":
                raise Stopped("budget", str(info.get("reason") or "the period budget is spent"))
            if not waiting:
                waiting = True
                self._on_wait("person")
            await asyncio.sleep(min(5.0, max(POLL_S, QUIET_S / 10)))

    def route(self) -> Optional[Tuple[str, str, Any, str]]:
        """`(url, model, headers, source)` for the night: the model chosen for it, else the one the person chats with when it
        runs on their machines, else the one for background work. A piece deserves the best writer there is, not the helper."""
        chosen = str(setting("night_shift_model", "") or "")
        found = []
        try:
            if chosen:
                from src import fresh_llm
                return fresh_llm._route(self.owner, chosen)  # noqa: SLF001
            from src.endpoint_resolver import resolve_endpoint
            for role in ("default", "task"):
                url, model, headers = resolve_endpoint(role, owner=self.owner or None)
                if url and model:
                    found.append((url, model, headers, role))
        except Exception as exc:  # noqa: BLE001 - no route: the person reads why in the plan
            logger.info("night: no model: %s", exc)
        return next((r for r in found if _own(r[0])), found[0] if found else None)

    def _url(self) -> Optional[str]:
        found = self.route()
        return found[0] if found else None

    def _in_line(self) -> bool:
        from src import model_line
        return model_line.orders(self._url())

    def usable(self) -> str:
        """Empty when there is a model for the night, else why not."""
        url = self._url()
        if not url:
            return "there is no model configured"
        if not _own(url) and not setting("night_shift_hosted_models", False):
            return "the model is a paid service and the night only uses your own machines"
        return ""

    async def yielding(self, make: Callable[[], Awaitable[Any]]) -> Any:
        """Run `make()`; drop it and start again whenever the person starts a turn."""
        while True:
            await self.clear_way()
            task = asyncio.ensure_future(make())
            try:
                while True:
                    done, _ = await asyncio.wait({task}, timeout=POLL_S)
                    if done:
                        return task.result()
                    self.check()
                    if person_active():
                        self._last_active = time.time()
                        if not self._in_line():
                            break
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def ask(self, system: str, user: str, *, max_tokens: int = 6000, timeout: float = 900.0,
                  history: Optional[List[Dict[str, Any]]] = None) -> str:
        from src import fresh_llm
        why = self.usable()
        if why:
            raise Stopped("hosted" if "paid" in why else "model", why)
        messages = [{"role": "system", "content": system}, *(history or []), {"role": "user", "content": user}]

        async def once() -> str:
            text, info = await fresh_llm.ask(self.owner, messages, route=self.route(), max_tokens=max_tokens, timeout=timeout, run_id="night")
            self.model = str(info.get("model") or self.model)
            return text

        failures = 0
        while True:
            try:
                text = await self.yielding(once)
                break
            except (Stopped, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001 - a server that is loading or restarting deserves a second try
                failures += 1
                logger.warning("night: model call failed (%s): %s", failures, exc)
                if failures >= 3:
                    raise Stopped("model", str(exc)[:300]) from exc
                await asyncio.sleep(10 * failures)
        self.calls += 1
        self.tokens += (sum(len(str(m["content"])) for m in messages) + len(text)) // 4
        return text

    async def ask_json(self, system: str, user: str, *, max_tokens: int = 3000) -> Dict[str, Any]:
        """A JSON object, asked for again once when the first answer is not one."""
        from src import fresh_llm
        text = await self.ask(system, user, max_tokens=max_tokens)
        data = fresh_llm.parse_json(text)
        if not isinstance(data, dict):
            text = await self.ask(system, user + "\n\nAnswer with one JSON object and nothing else.", max_tokens=max_tokens)
            data = fresh_llm.parse_json(text)
        return data if isinstance(data, dict) else {}
