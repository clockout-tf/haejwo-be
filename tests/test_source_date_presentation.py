import pytest

from app.core.exceptions import AppError
from app.modules.report.bound_document import _display_date


@pytest.mark.parametrize(
    ("value", "mode", "expected"),
    [
        ("2025-12-08", "month_day_dotted", "12.08"),
        ("2025-12-15", "inclusive_end_month_day_dotted", "12.14"),
        ("2026-01-01", "inclusive_end_month_day_dotted", "12.31"),
        ("2024-03-01T15:00:00+00:00", "inclusive_end_month_day_dotted", "03.01"),
    ],
)
def test_weekly_source_dates_keep_calendar_exclusive_end(value, mode, expected):
    assert _display_date(value, mode) == expected


def test_exclusive_month_day_requires_kst_midnight():
    with pytest.raises(AppError):
        _display_date("2026-01-01T00:00:00+00:00", "inclusive_end_month_day_dotted")
