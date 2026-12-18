from datetime import datetime

import pytest

from app.cron import CronError, parse_cron


def nxt(expr: str, after: datetime) -> datetime:
    return parse_cron(expr).next_after(after)


def test_every_minute_is_strictly_after():
    assert nxt("* * * * *", datetime(2026, 12, 18, 10, 30, 45)) == datetime(
        2026, 12, 18, 10, 31
    )


def test_daily():
    assert nxt("30 9 * * *", datetime(2026, 12, 18, 9, 30)) == datetime(
        2026, 12, 19, 9, 30
    )


def test_step_and_range():
    # Every 15 min during business hours, Mon-Fri.
    assert nxt("*/15 9-17 * * 1-5", datetime(2026, 12, 18, 17, 45)) == datetime(
        2026, 12, 21, 9, 0  # Friday evening -> Monday morning
    )


def test_list_and_names():
    assert nxt("0 0 1 JAN,JUL *", datetime(2026, 3, 1)) == datetime(2026, 7, 1)
    # 2026-12-18 is a Friday; next Monday is the 21st.
    assert nxt("0 8 * * MON", datetime(2026, 12, 18, 12)) == datetime(
        2026, 12, 21, 8
    )


def test_sunday_as_zero_and_seven():
    sunday = datetime(2026, 12, 20, 0, 0)
    assert nxt("0 0 * * 0", datetime(2026, 12, 18)) == sunday
    assert nxt("0 0 * * 7", datetime(2026, 12, 18)) == sunday
    assert nxt("0 0 * * SUN", datetime(2026, 12, 18)) == sunday


def test_dom_dow_or_semantics():
    # Both restricted: 1st of month OR Monday (classic cron rule).
    # From Friday 2026-12-18, Monday 21st comes before Jan 1st.
    assert nxt("0 0 1 * MON", datetime(2026, 12, 18)) == datetime(2026, 12, 21)
    # Only day-of-month restricted: must be the 1st, weekday irrelevant.
    assert nxt("0 0 1 * *", datetime(2026, 12, 18)) == datetime(2027, 1, 1)


def test_leap_day():
    assert nxt("0 0 29 2 *", datetime(2027, 1, 1)) == datetime(2028, 2, 29)
    assert nxt("0 0 29 2 *", datetime(2028, 2, 29)) == datetime(2032, 2, 29)


def test_month_end_skips_short_months():
    assert nxt("0 0 31 * *", datetime(2026, 4, 1)) == datetime(2026, 5, 31)


def test_aliases():
    assert nxt("@daily", datetime(2026, 12, 18, 12)) == datetime(2026, 12, 19)
    assert nxt("@weekly", datetime(2026, 12, 18)) == datetime(2026, 12, 20)
    assert nxt("@hourly", datetime(2026, 12, 18, 12, 30)) == datetime(
        2026, 12, 18, 13
    )


def test_offset_step_means_from_value_to_max():
    # "5/20" in minutes = 5, 25, 45.
    expr = parse_cron("5/20 * * * *")
    assert expr.next_n(datetime(2026, 12, 18, 10, 0), 3) == [
        datetime(2026, 12, 18, 10, 5),
        datetime(2026, 12, 18, 10, 25),
        datetime(2026, 12, 18, 10, 45),
    ]


def test_matches():
    expr = parse_cron("30 9 * * 1-5")
    assert expr.matches(datetime(2026, 12, 18, 9, 30))  # Friday
    assert not expr.matches(datetime(2026, 12, 19, 9, 30))  # Saturday
    assert not expr.matches(datetime(2026, 12, 18, 9, 31))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "* * * *",  # too few fields
        "* * * * * *",  # seconds field not supported
        "60 * * * *",  # minute out of range
        "* 24 * * *",  # hour out of range
        "*/0 * * * *",  # zero step
        "*/x * * * *",  # non-numeric step
        "10-5 * * * *",  # reversed range
        "0 0 32 1 *",  # day-of-month out of range
        "0 0 * FOO *",  # unknown month name
        "0 0 31 4 *",  # April 31 never happens
        "0 0 30 2 *",  # February 30 never happens
        "1,,2 * * * *",  # empty list item
    ],
)
def test_invalid_expressions_rejected(bad):
    with pytest.raises(CronError):
        parse_cron(bad)
