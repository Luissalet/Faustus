"""free_models.py — which model routes cost nothing per token.

The model picker's "Free only" switch and `GET /api/models?free_only=true`
share this rule, so the person and an agent (through `app_api`) see the same
list:

- every model of an endpoint whose base URL stays on this machine or its
  network (`privacy_policy.is_local_destination`: Ollama, llama.cpp, the
  Sparks) is free — no provider bills it;
- on a cloud endpoint only the zero-cost variants count: OpenRouter and the
  gateways that copy it name them with a ``:free`` suffix, and a catalogue
  that publishes prices marks them with a prompt and completion price of 0.

Nothing here calls the network: the rule reads the URL and the model id.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

FREE_SUFFIX = ":free"


def is_local_url(base_url: str) -> bool:
    try:
        from src import privacy_policy
        return bool(privacy_policy.is_local_destination(base_url or ""))
    except Exception:  # noqa: BLE001 - an unreadable URL is not proof of anything free
        return False


def is_free_model(model: str, base_url: str = "", *, local: bool | None = None,
                  pricing: Mapping[str, Any] | None = None) -> bool:
    """True when calling ``model`` on the endpoint at ``base_url`` costs nothing per token."""
    if local is None:
        local = is_local_url(base_url)
    if local:
        return True
    name = str(model or "").strip().lower()
    if name.endswith(FREE_SUFFIX):
        return True
    if pricing:
        try:
            prices = [float(pricing[k]) for k in ("prompt", "completion") if k in pricing]
        except (TypeError, ValueError):
            return False
        return bool(prices) and all(p == 0 for p in prices)
    return False


def annotate_items(items: Iterable[Mapping[str, Any]], *, free_only: bool = False) -> list[dict[str, Any]]:
    """Copy of the `/api/models` items with ``free_models`` on each; with
    ``free_only`` the paid models are dropped and endpoints left empty go too.
    The input (the cached response) is never modified."""
    out: list[dict[str, Any]] = []
    for item in items or []:
        row = dict(item)
        models = [str(m) for m in (row.get("models") or [])]
        local = is_local_url(str(row.get("url") or ""))
        free = [m for m in models if is_free_model(m, local=local)]
        row["free_models"] = free
        row["is_local"] = local
        if free_only:
            extra = [str(m) for m in (row.get("models_extra") or [])]
            keep = [i for i, m in enumerate(models) if m in free]
            keep_extra = [i for i, m in enumerate(extra) if is_free_model(m, local=local)]
            if not keep and not keep_extra:
                continue
            for key, idx in (("models", keep), ("models_display", keep), ("models_extra", keep_extra),
                             ("models_extra_display", keep_extra)):
                seq = list(row.get(key) or [])
                row[key] = [seq[i] for i in idx if i < len(seq)]
        out.append(row)
    return out
