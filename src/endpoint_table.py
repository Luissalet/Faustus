"""The saved model endpoints as plain rows, read once and shared.

A turn asks a dozen times what kind of endpoint an address is, which saved
endpoint it belongs to and which others list the same model, and each question
used to be its own query (with the API keys decrypted along the way). The rows
here carry no key, only whether there is one, and are read again as soon as an
endpoint is saved or removed through the ORM, or after ``TTL_S`` for a change
made by another process.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any, List, Optional, Tuple

TTL_S = 1.0
_lock = threading.Lock()
_revision = 0
_cached: Optional[Tuple[Any, int, float, List[SimpleNamespace]]] = None
_FLAG = "_endpoints_changed"


def changed() -> None:
    """Forget the rows; the next question reads the table."""
    global _revision
    with _lock:
        _revision += 1


def _listen(model: Any) -> None:
    from sqlalchemy import event
    from sqlalchemy.orm import Session, object_session

    def _written(_mapper, _connection, target):
        session = object_session(target)
        if session is not None:
            session.info[_FLAG] = True
        changed()

    for name in ("after_insert", "after_update", "after_delete"):
        event.listen(model, name, _written)

    @event.listens_for(Session, "do_orm_execute")
    def _bulk(state):
        if (state.is_update or state.is_delete) and any(m.class_ is model for m in state.all_mappers):
            state.session.info[_FLAG] = True

    @event.listens_for(Session, "after_commit")
    def _committed(session):
        if session.info.pop(_FLAG, False):
            changed()


_listening: Any = None


def rows(factory: Any, model: Any) -> List[Any]:
    """Every saved endpoint, enabled or not, in table order. ``factory`` is the
    session maker to read with. Raises what the query raises."""
    global _cached, _listening
    from sqlalchemy.orm import sessionmaker
    if not isinstance(factory, sessionmaker) or not hasattr(model, "__table__"):
        db = factory()
        try:
            return [SimpleNamespace(**{k: getattr(ep, k, None) for k in ("id", "name", "base_url", "is_enabled", "endpoint_kind",
                                                                         "cached_models", "hidden_models", "pinned_models", "supports_tools", "owner")},
                                    has_api_key=bool(getattr(ep, "api_key", None)))
                    for ep in db.query(model).all()]
        finally:
            db.close()
    with _lock:
        if _listening is not model:
            _listen(model)
            _listening = model
        hit, revision = _cached, _revision
    if hit is not None and hit[0] is factory and hit[1] == revision and time.monotonic() - hit[2] < TTL_S:
        return hit[3]
    table = model.__table__
    columns = [c for c in table.columns if c.name not in ("api_key", "created_at", "updated_at")]
    from sqlalchemy import String, func, type_coerce
    has_key = (func.length(func.coalesce(type_coerce(table.c.api_key, String), "")) > 0).label("has_api_key")
    db = factory()
    try:
        found = [SimpleNamespace(**dict(row._mapping)) for row in db.execute(table.select().with_only_columns(*columns, has_key)).all()]
    finally:
        db.close()
    with _lock:
        _cached = (factory, revision, time.monotonic(), found)
    return found
