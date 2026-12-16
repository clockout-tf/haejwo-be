"""Decimal axis ranges for explicitly opted-in report charts."""

from dataclasses import dataclass
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)


@dataclass(frozen=True)
class Axis:
    minimum: Decimal
    maximum: Decimal
    step: Decimal
    ticks: tuple[Decimal, ...]


def _decimal(value: object) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid axis value") from exc
    if not number.is_finite():
        raise ValueError("Nonfinite axis value")
    return number


def _step(raw: Decimal, integral: bool) -> Decimal:
    if integral:
        raw = max(raw, Decimal(1))
    if raw <= 0:
        raise ValueError("Axis step must be positive")
    magnitude = Decimal(10) ** raw.adjusted()
    for multiplier in ("1", "2", "2.5", "5", "10"):
        candidate = Decimal(multiplier) * magnitude
        if candidate >= raw and (
            not integral or candidate == candidate.to_integral_value()
        ):
            return candidate
    raise ValueError("No axis step")


def calculate_axis(
    kind: str,
    values: list,
    *,
    refs: list | tuple = (),
    bounds: list | tuple | None = None,
    integral: bool = False,
    flat_step: object = "0.1",
    padding_ratio: object | None = None,
    target_intervals: int | None = None,
) -> Axis | None:
    if target_intervals is not None and (
        type(target_intervals) is not int or not 2 <= target_intervals <= 12
    ):
        raise ValueError("Axis interval density must be an integer between 2 and 12")
    observed = [_decimal(value) for value in values if value is not None]
    if not observed:
        return None
    if kind in {"risk", "composition"}:
        if any(value < 0 or value > 100 for value in observed):
            raise ValueError("Physical bound violation")
        step = Decimal(25 if kind == "risk" else 20)
        return Axis(
            Decimal(0),
            Decimal(100),
            step,
            tuple(step * index for index in range(int(100 / step) + 1)),
        )
    if kind not in {"line", "bar", "scatter", "interval"}:
        raise ValueError("Unsupported axis kind")
    observed.extend(_decimal(value) for value in refs if value is not None)
    if kind == "bar":
        observed.append(Decimal(0))
    lo, hi = min(observed), max(observed)
    bottom, top = (
        (None, None)
        if bounds is None
        else tuple(_decimal(value) if value is not None else None for value in bounds)
    )
    if (
        (bottom is not None and top is not None and bottom >= top)
        or (bottom is not None and lo < bottom)
        or (top is not None and hi > top)
    ):
        raise ValueError("Physical bound violation")
    span = hi - lo
    raw = (
        span / (target_intervals or (5 if kind == "bar" else 4))
        if span
        else max(_decimal(flat_step), abs(hi) * Decimal("0.02"))
    )
    step = _step(raw, integral)
    if padding_ratio is None:
        lower = (lo / step).to_integral_value(rounding=ROUND_FLOOR) * step - step
        upper = (hi / step).to_integral_value(rounding=ROUND_CEILING) * step + step
    else:
        ratio = _decimal(padding_ratio)
        if not 0 <= ratio <= 1:
            raise ValueError("Axis padding ratio must be between zero and one")
        padding = span * ratio if span else step
        lower = ((lo - padding) / step).to_integral_value(rounding=ROUND_FLOOR) * step
        upper = ((hi + padding) / step).to_integral_value(rounding=ROUND_CEILING) * step
    if kind == "bar" and lo == 0:
        lower = Decimal(0)
    if kind == "bar" and hi == 0 and lo < 0:
        upper = Decimal(0)
    lower = max(lower, bottom) if bottom is not None else lower
    upper = min(upper, top) if top is not None else upper
    if lower >= upper:
        raise ValueError("Degenerate axis")
    first = int((lower / step).to_integral_value(rounding=ROUND_CEILING))
    last = int((upper / step).to_integral_value(rounding=ROUND_FLOOR))
    ticks = [step * index for index in range(first, last + 1)]
    if not ticks or ticks[0] != lower:
        ticks.insert(0, lower)
    if ticks[-1] != upper:
        ticks.append(upper)
    return Axis(lower, upper, step, tuple(ticks))


def axis_label(value: Decimal) -> str:
    return format(value.normalize(), "f") if value else "0"


def checked_axis(
    kind: str, values: list, *, refs: list | tuple = (), options: dict
) -> Axis | None:
    from app.core.exceptions import require

    try:
        options = dict(options)
        range_kind = options.pop("range_kind", "data")
        if range_kind == "percentage":
            if set(options) - {"bounds"} or options.get("bounds") not in (
                None,
                [0, 100],
            ):
                raise ValueError("Percentage ranges use their declared 0..100 whole")
            return calculate_axis("composition", [*values, *refs])
        if range_kind != "data":
            raise ValueError("Unknown axis meaning")
        return calculate_axis(kind, values, refs=refs, **options)
    except ValueError, ArithmeticError, TypeError:
        require(
            False,
            "INVALID_CONTENT",
            422,
            "차트 축 값이나 물리 범위가 유효하지 않습니다.",
        )
        raise AssertionError("require must raise")


def axis_tick_label(value: Decimal) -> str:
    text = axis_label(value)
    whole, dot, fraction = text.partition(".")
    sign = "-" if text.startswith("-") else ""
    return sign + f"{abs(int(whole)):,}" + (dot + fraction if dot else "")


def axis_tick_labels(ticks: list[float]) -> list[str]:
    values = [Decimal(str(value)) for value in ticks]
    with localcontext() as context:
        context.prec = max(
            50, max((value.adjusted() for value in values), default=0) + 30
        )
        for places in range(1, 25):
            quantum = Decimal(1).scaleb(-places)
            rounded = [
                value.quantize(quantum, rounding=ROUND_HALF_UP) for value in values
            ]
            labels = [axis_tick_label(value) for value in rounded]
            if len(set(labels)) == len(labels):
                return labels
    return [axis_tick_label(value) for value in values]
