"""Exceptions raised by :mod:`hoard_link`."""

from __future__ import annotations

from typing import Optional


class HoardLinkError(Exception):
    """Base class for every error this package raises on purpose."""


class InvalidModel(HoardLinkError):
    """The request names a model outside the capability's registered choices."""

    def __init__(self, model: str, capability: str):
        super().__init__(f"model {model!r} is not registered for capability {capability!r}")


class Unavailable(HoardLinkError):
    """No server could be resolved for a capability.

    ``reasons`` is the list of short strings collected while walking the
    resolution order (one per source that was tried and did not pan out),
    so the caller (or its Settings screen) can show *why*.
    """

    def __init__(self, capability: str, reasons: list[str]):
        self.capability = capability
        self.reasons = list(reasons)
        joined = "; ".join(self.reasons) if self.reasons else "no reason recorded"
        super().__init__(f"{capability} unavailable: {joined}")


class BackendError(HoardLinkError):
    """A resolved server failed a real call.

    ``status`` is the HTTP status, or ``0`` when there was no HTTP response
    at all (connection refused, timeout, a local command that could not
    start) — e.g. a stale address in explicit configuration.
    """

    def __init__(self, provider: Optional[str], status: int, body_excerpt: str):
        self.provider = provider
        self.status = status
        self.body_excerpt = body_excerpt
        self.model: Optional[str] = None
        self.resolved_endpoint: Optional[str] = None
        who = provider or "backend"
        if status == 0:
            message = f"{who} unreachable: {body_excerpt}"
        else:
            message = f"{who} returned HTTP {status}: {body_excerpt}"
        super().__init__(message)


class ModelAway(BackendError, Unavailable):
    """The model is not there now (unloaded for other work, loading, or down) and this call does not wait for it. It is both an
    :class:`Unavailable` and a :class:`BackendError`, so whoever already looked after either of them looks after this one.

    ``es`` and ``en`` say it in a few words; ``back_at`` is when it is expected (seconds since 1970) or ``None``; ``retry_after``, in seconds,
    is how long to leave it alone: nobody has to try again before."""

    def __init__(self, provider: Optional[str], status: int, body_excerpt: str, *, es: str = "", en: str = "", why: str = "",
                 back_at: Optional[float] = None, retry_after: Optional[float] = None):
        Exception.__init__(self, es or body_excerpt)
        self.provider, self.status, self.body_excerpt, self.model, self.resolved_endpoint = provider, status, body_excerpt, None, None
        self.capability, self.reasons = "llm", [es or body_excerpt]
        self.es, self.en, self.why, self.back_at, self.retry_after = es or body_excerpt, en or es or body_excerpt, why, back_at, retry_after

    def __str__(self) -> str:
        return self.es


class ModelStopped(BackendError):
    """The person stopped it: this call (``cancelled``) or everything this function asks for (``paused_by_person``)."""

    def __init__(self, provider: Optional[str], status: int, body_excerpt: str, *, code: str = "cancelled", es: str = "", en: str = ""):
        super().__init__(provider, status, body_excerpt)
        self.code, self.es, self.en = code, es or body_excerpt, en or es or body_excerpt

    def __str__(self) -> str:
        return self.es


def missing_dependency(package: str, feature: str = "", *, pip_name: Optional[str] = None) -> Unavailable:
    """The :class:`Unavailable` the commons raise when an optional package is not installed:
    ``raise missing_dependency("bs4", "html extraction", pip_name="beautifulsoup4")``."""
    what = feature or package
    return Unavailable(what, [f"the optional package {package!r} is not installed (pip install {pip_name or package})"])
