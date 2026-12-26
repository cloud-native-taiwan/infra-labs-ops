from __future__ import annotations

from datetime import UTC, datetime

import pytest

from period_reconcile.periods import (
    enumerate_missed_periods,
    monthly_period_containing,
    previous_monthly_period,
)

TZ = "Asia/Taipei"


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def test_monthly_period_containing_taipei_boundary() -> None:
    # 2026-05-31 16:00 UTC == 2026-06-01 00:00 +08:00 -> June period.
    p = monthly_period_containing(_utc(2026, 5, 31, 16, 0), TZ)
    assert p.label == "2026-06"
    # One second earlier is still May in Taipei.
    p2 = monthly_period_containing(_utc(2026, 5, 31, 15, 59, 59), TZ)
    assert p2.label == "2026-05"


def test_monthly_period_bounds_are_calendar_month() -> None:
    p = monthly_period_containing(_utc(2026, 5, 15), TZ)
    assert p.label == "2026-05"
    assert p.start == datetime(2026, 5, 1, tzinfo=p.start.tzinfo)
    assert p.end == datetime(2026, 6, 1, tzinfo=p.end.tzinfo)


def test_monthly_period_requires_tzaware() -> None:
    with pytest.raises(ValueError):
        monthly_period_containing(datetime(2026, 5, 15), TZ)  # noqa: DTZ001


def test_previous_monthly_period_within_year() -> None:
    p = monthly_period_containing(_utc(2026, 5, 15), TZ)
    prev = previous_monthly_period(p, TZ)
    assert prev.label == "2026-04"


def test_previous_monthly_period_rolls_year() -> None:
    jan = monthly_period_containing(_utc(2026, 1, 15), TZ)
    prev = previous_monthly_period(jan, TZ)
    assert prev.label == "2025-12"


@pytest.mark.parametrize(
    ("last_success_label", "now", "expected"),
    [
        # Mid-June: the newest closed period is May.
        pytest.param(None, _utc(2026, 6, 12), ("2026-05",), id="no-watermark-single-latest"),
        pytest.param("2026-05", _utc(2026, 6, 12), (), id="up-to-date"),
        pytest.param("2026-07", _utc(2026, 6, 12), (), id="watermark-ahead"),
        # June is still open.
        pytest.param(
            "2026-02",
            _utc(2026, 6, 12),
            ("2026-03", "2026-04", "2026-05"),
            id="multiple-oldest-first",
        ),
        pytest.param(
            "2025-11", _utc(2026, 2, 15), ("2025-12", "2026-01"), id="crosses-year-boundary"
        ),
    ],
)
def test_enumerate_missed_periods(
    last_success_label: str | None, now: datetime, expected: tuple[str, ...]
) -> None:
    missed = enumerate_missed_periods(
        last_success_label=last_success_label, now=now, timezone=TZ
    )
    assert tuple(p.label for p in missed) == expected


def test_dst_zone_month_containment() -> None:
    """Month boundaries in a DST-observing zone follow the local offset.

    New York is EDT (-04:00) at the April boundary: 2026-04-01 00:00 local
    is 04:00 UTC.
    """
    assert monthly_period_containing(_utc(2026, 4, 1, 3, 59), "America/New_York").label == "2026-03"
    assert monthly_period_containing(_utc(2026, 4, 1, 4, 0), "America/New_York").label == "2026-04"


def test_dst_zone_month_end_spans_offset_change() -> None:
    """March 2026 in New York starts EST (-05:00) and ends EDT (-04:00);
    the period end must honour the end-of-month offset, not the start's."""
    march = monthly_period_containing(_utc(2026, 3, 15), "America/New_York")
    assert march.start == datetime(2026, 3, 1, tzinfo=march.start.tzinfo)
    assert march.end == _utc(2026, 4, 1, 4, 0)


def test_dst_zone_previous_month_rollover() -> None:
    april = monthly_period_containing(_utc(2026, 4, 15), "America/New_York")
    prev = previous_monthly_period(april, "America/New_York")
    assert prev.label == "2026-03"
    assert prev.end == april.start
