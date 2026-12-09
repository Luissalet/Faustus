"""Verified routes and catalogue probes shared by one Hub Link configuration."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Coroutine
from contextvars import Context, ContextVar
from dataclasses import dataclass
import time
from typing import Any, TypeVar

from .errors import InvalidModel
from .types import Resolution

_ROUTE_REFRESH_S = 15.0
_CATALOGUE_BACKOFF_S = 120.0
_MAX_ENTRIES = 256
_T = TypeVar("_T")
RouteKey = tuple[str, str | None, str | None]
_DEFAULT_CHAT: RouteKey = ("llm", None, None)


@dataclass
class _Refresh:
    route: Resolution
    removed: bool = False


class ChatRouting:
    """One event loop owns a generation of Hub route and provider state."""

    def __init__(
        self,
        *,
        read_startup: Callable[[], tuple[float, Resolution] | None] | None = None,
        write_startup: Callable[[Resolution | None], None] | None = None,
    ):
        self.probes: dict[str | tuple, tuple[float, asyncio.Future[Any], Any]] = {}
        self.registry: tuple[dict, float] | None = None
        self.routes: OrderedDict[RouteKey, tuple[float, Resolution]] = OrderedDict()
        self._lookups: dict[RouteKey, asyncio.Task[Resolution]] = {}
        self._unavailable: OrderedDict[str, tuple[float, int | None]] = OrderedDict()
        self._catalogues: dict[str, asyncio.Task[tuple[int | None, Any]]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._refreshing: ContextVar[_Refresh | None] = ContextVar("chat_route_refresh", default=None)
        self._read_startup = read_startup
        self._write_startup = write_startup
        self._seed: tuple[float, Resolution] | None = None
        self._saved_route: Resolution | None = None

    def _task(self, work: Coroutine[Any, Any, _T], *, background: bool = False) -> asyncio.Task[_T]:
        task = asyncio.create_task(work, context=Context() if background else None)
        self._tasks.add(task)

        def completed(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(completed)
        return task

    @staticmethod
    def _remember(cache: OrderedDict, key: Any, value: Any) -> None:
        cache[key] = value
        cache.move_to_end(key)
        if len(cache) > _MAX_ENTRIES:
            cache.popitem(last=False)

    async def resolve(
        self, key: RouteKey, lookup: Callable[[], Coroutine[Any, Any, Resolution]], now: Callable[[], float],
    ) -> Resolution:
        if key == _DEFAULT_CHAT and self._read_startup is not None:
            read, self._read_startup = self._read_startup, None
            self._seed = read()
            if self._seed is not None:
                self._saved_route = self._seed[1]
                self.routes[key] = (float("-inf"), self._saved_route)
        entry = self.routes.get(key)
        seeded = key == _DEFAULT_CHAT and entry is not None and self._seed is not None
        if seeded and time.monotonic() >= self._seed[0]:
            self.routes.pop(key)
            self._persist(key, None)
            entry = None
        if entry is not None:
            self.routes.move_to_end(key)
            if now() - entry[0] < _ROUTE_REFRESH_S:
                return entry[1]

        async def refresh() -> Resolution:
            task = asyncio.current_task()
            check = _Refresh(entry[1]) if entry is not None else None
            token = self._refreshing.set(check)
            try:
                result = await lookup()
                if self._lookups.get(key) is task:
                    if result.resolved and result.url and result.details.get("resident") is not False:
                        self._remember(self.routes, key, (now(), result))
                        if seeded:
                            self._seed = None
                    elif entry is not None and self.routes.get(key) is entry:
                        if seeded or (check is not None and check.removed):
                            self.routes.pop(key, None)
                            if seeded:
                                self._persist(key, None)
                        else:
                            self._remember(self.routes, key, (now(), entry[1]))
                return result
            except Exception as exc:
                if self._lookups.get(key) is task and (seeded or isinstance(exc, InvalidModel)):
                    self.routes.pop(key, None)
                    self._persist(key, None)
                raise
            finally:
                self._refreshing.reset(token)
                if self._lookups.get(key) is task:
                    self._lookups.pop(key, None)

        task = self._lookups.get(key)
        if task is None:
            task = self._lookups[key] = self._task(refresh(), background=entry is not None)
        if entry is not None:
            return entry[1]
        return await asyncio.shield(task)

    def record_success(self, key: RouteKey, route: Resolution) -> None:
        """Save a freshly verified route only after it serves a default chat."""
        entry = self.routes.get(key)
        if (key == _DEFAULT_CHAT and self._write_startup is not None and entry is not None
                and entry[1] is route and route is not self._saved_route
                and route.details.get("verified_registry_origin")):
            self._persist(key, route)

    def _persist(self, key: RouteKey, route: Resolution | None) -> None:
        if key == _DEFAULT_CHAT:
            self._seed = None
            self._saved_route = route
            if self._write_startup is not None:
                self._write_startup(route)

    def observe_registry(self, items: list[dict]) -> None:
        check = self._refreshing.get()
        if check is None or check.route.details.get("source") != "faustus_registry":
            return
        def listed(route: Resolution) -> bool:
            return any(item["url"].rstrip("/") == route.url.rstrip("/")
                       and (not isinstance(models := item.get("models"), list) or not models or route.model in models)
                       for item in items)

        if not listed(check.route):
            self._mark_removed(check)
        if check.route.capability == "llm" and self._saved_route is not None and not listed(self._saved_route):
            self._persist(_DEFAULT_CHAT, None)

    def observe_catalogue(self, url: str, models: list[str]) -> None:
        def removed(route: Resolution) -> bool:
            return url.rstrip("/") == route.url.rstrip("/") and route.model not in models

        check = self._refreshing.get()
        if check is not None and removed(check.route):
            self._mark_removed(check)
        if self._saved_route is not None and removed(self._saved_route):
            self._persist(_DEFAULT_CHAT, None)

    def _mark_removed(self, check: _Refresh) -> None:
        check.removed = True
        if self._seed is not None and check.route is self._seed[1]:
            self.routes.pop(_DEFAULT_CHAT, None)
            self._persist(_DEFAULT_CHAT, None)

    def invalidate(self, key: RouteKey, used: Resolution) -> None:
        entry = self.routes.get(key)
        if entry is not None and (entry[1].url, entry[1].model) == (used.url, used.model):
            self.routes.pop(key, None)
            # The refresh may still finish, but cannot publish this route again.
            self._lookups.pop(key, None)
            saved = self._saved_route
            if saved is not None and (saved.url, saved.model) == (used.url, used.model):
                self._persist(key, None)

    async def catalogue(
        self, url: str, probe: Callable[[], Coroutine[Any, Any, tuple[int | None, Any]]],
        now: Callable[[], float],
    ) -> tuple[int | None, Any]:
        failure = self._unavailable.get(url)
        if failure is not None:
            self._unavailable.move_to_end(url)
            if now() < failure[0]:
                return failure[1], None

        async def fetch() -> tuple[int | None, Any]:
            try:
                status, data = await probe()
                if status in (401, None):
                    self._remember(self._unavailable, url, (now() + _CATALOGUE_BACKOFF_S, status))
                else:
                    self._unavailable.pop(url, None)
                return status, data
            finally:
                self._catalogues.pop(url, None)

        task = self._catalogues.get(url)
        if task is None:
            task = self._catalogues[url] = self._task(fetch())
        # Route revalidation awaits the retry without delaying use of its cached route.
        return await asyncio.shield(task)
