"""The provider assigns a remote ID to events created locally."""
import httpx
import pytest

from core.database import CalendarEvent
from src import google_calendar_sync as gsync
from tests.test_google_calendar import (
    _events_list_response,
    _make_account,
    _seed_google_event,
    _use_mock_transport,
    db,
    google_client_env,
    prefs,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_pull_reuses_the_local_uid_after_push(db, prefs, monkeypatch, cancelled):
    _make_account(prefs)
    local_uid = "local-event-1"
    remote_id = "provider-event-1"
    _seed_google_event(db, uid=local_uid)

    def handler(request):
        if request.url.path.endswith("/calendarList"):
            return httpx.Response(200, json={"items": [{"id": "primary", "primary": True}]})
        assert request.url.path.endswith("/primary/events")
        if request.method == "POST":
            return httpx.Response(200, json={"id": remote_id, "etag": "created-etag"})
        return _events_list_response([{
            "id": remote_id,
            "status": "cancelled" if cancelled else "confirmed",
            "summary": "Changed remotely",
            "start": {"date": "2026-03-01"},
            "end": {"date": "2026-03-02"},
        }], next_sync_token="next-token")

    _use_mock_transport(monkeypatch, handler)
    assert (await gsync.push_event_create("tester", local_uid))["ok"]
    assert (await gsync.pull("tester"))["errors"] == []
    with db() as session:
        events = session.query(CalendarEvent).all()
        if cancelled:
            assert events == []
        else:
            assert [(event.uid, event.remote_href, event.summary) for event in events] == [
                (local_uid, remote_id, "Changed remotely"),
            ]
