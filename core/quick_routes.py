"""Two thousand routes without preparing them all before the first answer.

FastAPI analyses the signature of an endpoint when its route is declared, and
once more, for the same result, the first time a request walks past the router
that holds it. With every screen and tool of the app that was a good part of
starting up and most of the first request. Here a route is prepared when a
request (or the OpenAPI document) needs it, once, and a request compares plain
text before trying a route's pattern.

Nothing about the routes changes: same order, same dependencies, same schema.
A router included with options, or with start and stop handlers of its own,
goes through FastAPI as always.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

logger = logging.getLogger(__name__)
_lock = threading.RLock()


def install() -> bool:
    """Make ``APIRoute`` prepare itself on first use. Safe to repeat."""
    from fastapi import routing
    from starlette._utils import get_route_path
    from starlette.routing import Match

    route = routing.APIRoute
    if getattr(route, "_prepared_on_use", False):
        return True
    build, match = route.__init__, route.matches
    inside = getattr(routing, "_get_scope_effective_route_context", lambda scope: None)

    def __init__(self, path: str, endpoint: Callable[..., Any], **options: Any) -> None:
        if not path.startswith("/"):
            build(self, path, endpoint, **options)  # its own error, here and now
            return
        fixed = path.split("{", 1)[0]
        self.__dict__.update(_later=(path, endpoint, options), path=path, endpoint=endpoint,
                             _fixed=fixed, _exact=fixed == path)

    def __getattr__(self, name: str) -> Any:
        state = self.__dict__
        if name.startswith("__") or name in ("_later", "_fixed", "_exact"):
            raise AttributeError(name)
        with _lock:
            if name in state:  # another thread prepared it while this one waited
                return state[name]
            later = state.pop("_later", None)
            if later is None:
                raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")
            try:
                build(self, later[0], later[1], **later[2])
            except BaseException:
                state["_later"] = later
                raise
        return getattr(self, name)

    def matches(self, scope):
        state = self.__dict__
        # in a router within a router, the path of the route is only the end of the real one
        if scope["type"] == "http" and "_fixed" in state and state.get("path") is not None and inside(scope) is None:
            path = scope.get("_quick_path")
            if path is None or path[0] != scope["path"] or path[1] != scope.get("root_path", ""):
                path = scope["_quick_path"] = (scope["path"], scope.get("root_path", ""), get_route_path(scope))
            if (path[2] != state["_fixed"]) if state["_exact"] else not path[2].startswith(state["_fixed"]):
                return Match.NONE, {}
        return match(self, scope)

    route.__init__, route.__getattr__, route.matches, route._prepared_on_use = __init__, __getattr__, matches, True
    return True


def _plain(router: Any) -> bool:
    """A router that adds nothing to its routes."""
    from fastapi.routing import APIRoute
    if getattr(router, "on_startup", None) or getattr(router, "on_shutdown", None) or getattr(router, "_low_priority_routes", None):
        return False
    return all(type(route) is APIRoute and "_later" in route.__dict__ for route in router.routes)


def include_directly(app: Any) -> None:
    """Put the routes of a plain router straight into the app's list."""
    through_fastapi = app.include_router

    def include_router(router: Any, **options: Any) -> None:
        if options or not _plain(router):
            through_fastapi(router, **options)
            return
        for route in router.routes:
            path, endpoint, given = route.__dict__["_later"]
            route.__dict__["_later"] = (path, endpoint, {**given, "dependency_overrides_provider": app})
        app.router.routes.extend(router.routes)
        changed = getattr(app.router, "_mark_routes_changed", None)
        if changed is not None:
            changed()

    app.include_router = include_router
