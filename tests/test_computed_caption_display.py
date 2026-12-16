"""계산 설명은 양식 필드별 지정 정밀도로 표시한다."""

from decimal import Decimal

import pytest

from app.modules.report.numeric_display import format_percentage
from app.modules.report.public_calculations import audit_display, finops_variants
from app.modules.report.public_calculations.learning_display import _f
from app.modules.report.public_calculations.performance_facts import number, percent


@pytest.mark.parametrize(
    "number, audit_expected, finops_expected",
    [
        ("2.25", "2.3", "2.25"),
        ("-2.25", "-2.3", "-2.25"),
        ("-0.04", "0", "-0.04"),
        ("12345.678", "12,345.7", "12,345.68"),
    ],
)
def test_계산_설명_금액은_양식별_정밀도로_표시하고_숫자_원본을_보존한다(
    number, audit_expected, finops_expected
):
    value = Decimal(number)
    assert audit_display.money(value) == audit_expected
    assert finops_variants._money(value) == finops_expected
    assert value == Decimal(number)


def test_계산_설명의_부호와_백분율_미관측을_유지한다():
    assert audit_display.signed(Decimal("2.25")) == "+2.3"
    assert finops_variants._signed(Decimal("2.25")) == "+2.25"
    assert finops_variants._signed(Decimal("-0.04")) == "-0.04"
    assert audit_display.percent(Decimal("2.25")) == "2.3%"
    assert audit_display.money(None) == "비교 자료 없음"
    assert _f(None) == "—"
    assert _f(Decimal("2.25")) == "2.3"


def test_설명_백분율은_중간_반올림_없이_원래_비율에서_표시한다():
    assert percent(1, 80, 1) == 1.2  # Existing calculated data stays unchanged.
    assert format_percentage(1, 80) == "1.3"
    assert format_percentage(0, 80) == "0"
    assert format_percentage(1, 0) == "—"
    assert number(Decimal("2.25"), 2) == "2.3"
    assert number(Decimal("2.25"), 0) == "2"
