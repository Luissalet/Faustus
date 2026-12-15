from datetime import datetime

from src.time_anchor import annotate, declared_now

POLICY = {"role": "system", "content": "# Airline policy\nThe current time is 2024-05-15 15:00:00 EST.\n"}


def test_the_declared_current_time_is_found():
    assert declared_now([POLICY, {"role": "user", "content": "hi"}]) == datetime(2024, 5, 15, 15, 0, 0)
    assert declared_now([{"role": "user", "content": "no clock here"}]) is None


def test_a_booking_from_the_previous_afternoon_is_within_24_hours():
    now = declared_now([POLICY])
    out = annotate('{"reservation_id": "K1", "created_at": "2024-05-14T16:03:16"}', now)
    assert "2024-05-14 16:03:16 = 22 h 56 min before now (within 24 h)" in out
    out = annotate('{"created_at": "2024-05-01T10:00:00", "flight": "2024-05-20 08:00"}', now)
    assert "more than 24 h" in out and "2024-05-20 08:00 = in 4 d 17 h 0 min" in out


def test_nothing_changes_without_a_declared_time_or_timestamps():
    assert annotate('{"created_at": "2024-05-14T16:03:16"}', None) == '{"created_at": "2024-05-14T16:03:16"}'
    assert annotate("no dates", datetime(2024, 5, 15)) == "no dates"


def test_bare_dates_are_placed_before_on_or_after_the_current_day():
    now = datetime(2024, 5, 15, 15, 0)
    out = annotate('{"flights": [{"date": "2024-05-03"}, {"date": "2024-05-15"}, {"date": "2024-05-20"}], '
                   '"created_at": "2024-04-30T10:00:00"}', now)
    assert "2024-05-03 = past (12 d before today)" in out
    assert "2024-05-15 = today" in out and "2024-05-20 = future (in 5 d)" in out
    # the timestamp is judged by time, not counted again as a bare date
    assert "2024-04-30 10:00:00 = 15 d 5 h 0 min before now" in out and "2024-04-30 =" not in out
