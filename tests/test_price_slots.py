"""Prices that change by day, UTC hour or prompt size (src/workflow_cost_estimate.py)."""

from datetime import datetime, timezone

import pytest

from src.workflow_cost_estimate import estimate_detailed, price_from_openrouter_raw

_WORKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday"]
_TIMED = {"pricing": {"prompt": "0.0000001", "completion": "0.0000004", "overrides": [
    {"utc_days": ["saturday", "sunday"], "prompt": "0.0000001", "completion": "0.0000004"},
    {"utc_days": _WORKDAYS, "utc_start": 100, "utc_end": 430, "prompt": "0.0000002", "completion": "0.0000008"},
    {"utc_days": _WORKDAYS, "utc_start": 1000, "utc_end": 0, "prompt": "0.0000001", "completion": "0.0000004"}]}}
_SIZED = {"pricing": {"prompt": "0.000008", "completion": "0.00004", "overrides": [
    {"min_prompt_tokens": 200000, "prompt": "0.000016", "completion": "0.00006"}]}}


def _definition(model):
    return {"id": "w", "title": "w", "version": "1.0.0", "nodes": [{"id": "n", "type": "skill", "config": {"model": model}}]}


def test_the_price_in_force_depends_on_day_hour_and_prompt_size():
    price = price_from_openrouter_raw(_TIMED)
    tuesday = datetime(2026, 12, 15, 4, 29, tzinfo=timezone.utc)
    assert price.at(tuesday) == (pytest.approx(0.2), pytest.approx(0.8))
    assert price.at(tuesday.replace(minute=30))[0] == pytest.approx(0.1)
    assert price.at(datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc))[0] == pytest.approx(0.1)  # Saturday
    sized = price_from_openrouter_raw(_SIZED)
    assert sized.at(prompt_tokens=199_999)[0] == pytest.approx(8.0)
    assert sized.at(prompt_tokens=200_000)[0] == pytest.approx(16.0)


def test_the_week_reads_as_consecutive_windows():
    windows = price_from_openrouter_raw(_TIMED).windows()
    monday = [(w["from"], w["to"], round(w["amount_prompt_per_1m"], 3)) for w in windows if w["day"] == "monday"]
    assert monday == [("00:00", "01:00", 0.1), ("01:00", "04:30", 0.2), ("04:30", "24:00", 0.1)]
    assert len([w for w in windows if w["day"] == "sunday"]) == 1


def test_an_estimate_is_bounded_by_the_cheapest_and_the_dearest_slot():
    kwargs = dict(capability_pricing={"m": _TIMED}, default_tokens_per_call=(1_000_000, 0))
    out = estimate_detailed(_definition("m"), **kwargs).to_dict()
    assert out["cost_known_usd"]["min"] == pytest.approx(0.1)
    assert out["cost_known_usd"]["max"] == pytest.approx(0.2)
    assert any("changes by day" in a for a in out["assumptions"])
    assert out["prices_used"]["m"]["range"]["prompt_per_1m"] == [pytest.approx(0.1), pytest.approx(0.2)]
    at = estimate_detailed(_definition("m"), price_at=datetime(2026, 12, 15, 2, tzinfo=timezone.utc), **kwargs)
    assert at.cost_known_usd["min"] == at.cost_known_usd["max"] == pytest.approx(0.2)


def test_an_unreadable_slot_is_left_out_and_a_single_price_keeps_its_shape():
    raw = {"pricing": {"prompt": "0.000001", "completion": "0.000002", "overrides": [
        {"utc_days": ["someday"], "prompt": "0.5", "completion": "0.5"}, {"utc_start": 2590, "prompt": "0.5"}]}}
    price = price_from_openrouter_raw(raw)
    assert price.slots == () and "slots" not in price.to_dict()
    assert price.cost(1_000_000, 0) == (pytest.approx(1.0), pytest.approx(1.0))


def test_the_estimate_route_takes_the_moment(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routes.workflows_routes as wr

    monkeypatch.setattr(wr, "require_admin", lambda request: None)
    app = FastAPI()
    app.include_router(wr.setup_workflows_routes())
    client = TestClient(app)
    body = {"definition": _definition("m"), "capability_pricing": {"m": _TIMED}, "price_at": "2026-12-15T02:00:00Z"}
    out = client.post("/api/workflows/estimate?detail=1", json=body).json()["estimate"]
    assert out["cost_known_usd"]["min"] == pytest.approx(out["cost_known_usd"]["max"])
    assert client.post("/api/workflows/estimate?detail=1", json={**body, "price_at": "tomorrow"}).status_code == 400
    windows = client.post("/api/workflows/price-windows", json={"pricing": _TIMED["pricing"]}).json()
    assert windows["ok"] and windows["cheapest"]["amount_prompt_per_1m"] == pytest.approx(0.1)
