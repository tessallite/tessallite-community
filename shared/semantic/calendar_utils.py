"""Calendar arithmetic for selecting a stored KPI history observation."""
from __future__ import annotations

from datetime import date, timedelta


def prior_period_date(ref_date: date, grain: str) -> date:
    """Return the same-position date in the prior period, clamped at month end."""
    if grain == "year":
        return _shift_year(ref_date, -1)
    if grain == "quarter":
        return _shift_months(ref_date, -3)
    if grain == "month":
        return _shift_months(ref_date, -1)
    if grain == "week":
        return ref_date - timedelta(weeks=1)
    return ref_date


def _shift_year(d: date, years: int) -> date:
    """Shift a date by a number of years, clamping to month end."""
    target_year = d.year + years
    try:
        return d.replace(year=target_year)
    except ValueError:
        # Feb 29 in a non-leap year
        import calendar
        last_day = calendar.monthrange(target_year, d.month)[1]
        return d.replace(year=target_year, day=min(d.day, last_day))


def _shift_months(d: date, months: int) -> date:
    """Shift a date by a number of months, clamping to month end."""
    import calendar
    total_months = (d.year * 12 + d.month - 1) + months
    new_year = total_months // 12
    new_month = total_months % 12 + 1
    last_day = calendar.monthrange(new_year, new_month)[1]
    return date(new_year, new_month, min(d.day, last_day))
