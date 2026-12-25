"""Calendar-month boundary math shared by the reporting tools."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo


def month_bounds(year: int, month: int, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Return timezone-aware ``(start, end)`` for the calendar month in ``tz``.

    ``start`` is the first instant of ``month``; ``end`` is the first instant of
    the following month (exclusive), rolling the year over at December.
    """
    start = datetime(year, month, 1, tzinfo=tz)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=tz)
    else:
        end = datetime(year, month + 1, 1, tzinfo=tz)
    return start, end
