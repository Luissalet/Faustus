"""src/model_price_catalogue.py — published prices by model id, read on request.

`src/workflow_cost_estimate.py` never goes to the network; this is the one
place that does when a caller asks for published prices. The public catalogue
is read without credentials and kept for an hour, and a failed read falls back
to the last good copy, saying how old it is.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Mapping, Optional

CATALOGUE_URL = "https://openrouter.ai/api/v1/models"
TTL_S = 3600.0

_lock = threading.Lock()
_cache: Dict[str, Any] = {"at": 0.0, "models": {}}


class PriceCatalogueError(RuntimeError):
    """The catalogue cannot be read and there is no earlier copy."""


def _fetch() -> Dict[str, Mapping[str, Any]]:
    import httpx

    response = httpx.get(CATALOGUE_URL, timeout=15.0, follow_redirects=True)
    response.raise_for_status()
    return {str(m["id"]): {"pricing": m.get("pricing")} for m in response.json().get("data") or []
            if isinstance(m, Mapping) and m.get("id")}


def catalogue(*, fetch=None) -> Dict[str, Any]:
    """`{"models": {id: {"pricing"}}, "as_of", "stale"}`."""
    with _lock:
        stale = False
        if not _cache["models"] or time.time() - _cache["at"] > TTL_S:
            try:
                models = (fetch or _fetch)()
                if not models:
                    raise PriceCatalogueError("the price catalogue answered with no models")
                _cache.update(at=time.time(), models=models)
            except Exception as exc:  # noqa: BLE001 - an earlier copy is better than nothing
                if not _cache["models"]:
                    raise PriceCatalogueError(f"the price catalogue could not be read: {exc}") from exc
                stale = True
        return {"models": _cache["models"], "stale": stale,
                "as_of": datetime.fromtimestamp(_cache["at"], timezone.utc).isoformat(timespec="seconds")}


def pricing_for(models: Iterable[str], *, fetch=None) -> Dict[str, Mapping[str, Any]]:
    """The catalogue entries of `models`, for `estimate_detailed(capability_pricing=…)`."""
    known = catalogue(fetch=fetch)["models"]
    return {m: known[m] for m in models if m in known}


def price_windows(model: str = "", pricing: Optional[Mapping[str, Any]] = None, *,
                  prompt_tokens: int = 0, when: Optional[datetime] = None, fetch=None) -> Dict[str, Any]:
    """What a model costs now, when it is cheapest, and the week by stretches (UTC)."""
    from src.workflow_cost_estimate import price_from_openrouter_raw

    as_of, stale = "", False
    if pricing is None:
        data = catalogue(fetch=fetch)
        entry, as_of, stale = data["models"].get(model), data["as_of"], data["stale"]
        if entry is None:
            close = [m for m in data["models"] if model and model.lower().split("/")[-1] in m.lower()][:8]
            raise PriceCatalogueError(f"no published price for '{model}'" + (f"; close: {', '.join(close)}" if close else ""))
        pricing = entry.get("pricing")
    price = price_from_openrouter_raw({"pricing": pricing}, as_of=as_of)
    if price is None:
        raise PriceCatalogueError("that price has no readable prompt and completion amounts")
    when = when or datetime.now(timezone.utc)
    now = price.at(when, prompt_tokens)
    windows = price.windows(prompt_tokens)
    cheapest = min(windows, key=lambda w: w["amount_prompt_per_1m"] + w["amount_completion_per_1m"])
    dearest = max(windows, key=lambda w: w["amount_prompt_per_1m"] + w["amount_completion_per_1m"])
    keys = ("amount_prompt_per_1m", "amount_completion_per_1m")
    same = [w for w in windows if all(w[k] == cheapest[k] for k in keys)]
    varies = any(cheapest[k] != dearest[k] for k in keys)
    return {
        "model": model, "price": price.to_dict(), "prompt_tokens": prompt_tokens, "stale": stale,
        "now": {"at": when.astimezone(timezone.utc).isoformat(timespec="minutes"),
                "amount_prompt_per_1m": now[0], "amount_completion_per_1m": now[1],
                "is_cheapest": all(v == cheapest[k] for k, v in zip(keys, now))},
        "varies_by_time": varies,
        "cheapest": {k: cheapest[k] for k in keys}, "dearest": {k: dearest[k] for k in keys},
        "cheapest_windows": same if varies else [], "windows": windows if varies else [],
    }


__all__ = ["catalogue", "pricing_for", "price_windows", "PriceCatalogueError", "CATALOGUE_URL", "TTL_S"]
