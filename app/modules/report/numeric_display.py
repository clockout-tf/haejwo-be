"""Format declared numeric values for report presentation."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext


def format_percentage(numerator: object, denominator: object) -> str:
    """Format a prose ratio once, without changing stored calculation values."""
    if numerator is None or denominator is None:
        return "—"
    top, bottom = Decimal(str(numerator)), Decimal(str(denominator))
    if not top.is_finite() or not bottom.is_finite():
        raise ValueError("Percentage display requires finite values")
    if bottom == 0:
        return "—"
    with localcontext() as context:
        context.prec = max(
            64, len(top.as_tuple().digits) + len(bottom.as_tuple().digits) + 8
        )
        return format_numeric_value(top * 100 / bottom)


def format_numeric_value(
    value: object,
    *,
    display_decimals: int | None = None,
    fixed_decimals: int | None = None,
    minimum_integer_digits: int = 1,
    thousands_separator: bool = False,
    show_positive_sign: bool = False,
) -> str:
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("Numeric display requires a decimal value") from error
    if not number.is_finite():
        raise ValueError("Numeric display requires a finite value")

    if fixed_decimals is not None:
        if not 0 <= fixed_decimals <= 8:
            raise ValueError("Unsupported fixed precision")
        places = fixed_decimals
    else:
        places = 1 if display_decimals is None else max(0, min(display_decimals, 1))
    if minimum_integer_digits > 1 and (
        number < 0 or number != number.to_integral_value()
    ):
        raise ValueError("Zero padding requires a nonnegative integer")
    quantum = Decimal(1).scaleb(-places)
    with localcontext() as context:
        context.prec = max(
            context.prec,
            len(number.as_tuple().digits) + places + 2,
            number.adjusted() + places + 2,
        )
        rounded = number.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = abs(rounded)

    grouping = "," if thousands_separator else ""
    text = format(rounded, f"{grouping}.{places}f")
    if places and fixed_decimals is None:
        text = text.rstrip("0").rstrip(".")
    if minimum_integer_digits > 1:
        integer = text.partition(".")[0].replace(",", "")
        if len(integer) < minimum_integer_digits:
            text = "0" * (minimum_integer_digits - len(integer)) + text
    if show_positive_sign and rounded > 0:
        text = f"+{text}"
    return text
