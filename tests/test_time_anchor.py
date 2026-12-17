from datetime import datetime

from src.time_anchor import annotate, declared_now


def _clock(clock):
    return {"role": "user", "content": f"The current time is {clock}"}


def test_latest_real_clock_and_no_invented_midnight():
    now = declared_now([_clock("2030-01-03 14:00"), _clock("2030-01-05 9:05:10"),
                        {**_clock("2030-01-05 19:00"), "_harness_note": True}])
    assert now == datetime(2030, 1, 5, 9, 5, 10)
    assert declared_now([_clock("2030-01-01")]) is None


def test_boundary_does_not_decide_a_policy():
    now = datetime(2030, 1, 5, 14)
    out = annotate("2030-01-04T14:00:00 2030-01-04T14:00:01 2030-01-04T13:59:59", now)
    assert "1 d 0 h 0 min before now" in out
    assert "23 h 59 min 59 s before now" in out
    assert "1 d 0 h 0 min 1 s before now" in out
    assert "within" not in out and "more than" not in out


def test_explicit_offsets_and_mixed_clocks():
    now = declared_now([_clock("2030-01-05 15:00:00+02:00")])
    out = annotate("2030-01-05T13:00:00Z 2030-01-05T12:15:00+00:00", now)
    assert "= now" in out and "45 min before now" in out
    naive = "2030-01-05 15:00"
    assert annotate(naive, now) == naive
    assert annotate(naive, None) == naive


def test_calendar_dates_are_separate_from_elapsed_intervals():
    out = annotate("2030-01-04 2030-01-05 2030-01-06 2030-01-06T15:00:00", datetime(2030, 1, 5, 14))
    assert "past (1 d before today)" in out and "= today" in out and "future (in 1 d)" in out
    assert "in 1 d 1 h 0 min" in out
