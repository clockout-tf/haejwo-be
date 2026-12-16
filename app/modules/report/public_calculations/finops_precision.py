"""Keep FinOps decimal values exact until the document binding formats them."""

from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal

from .fact_helpers import metric as standard_metric
from .fact_helpers import money as standard_money
from .fact_helpers import pct as standard_percentage
from .fact_helpers import table as standard_table

_EXACT = ContextVar("finops_exact_precision", default=False)


@contextmanager
def precision_mode(version):
    token = _EXACT.set(version == 2)
    try:
        yield
    finally:
        _EXACT.reset(token)


def is_exact():
    return _EXACT.get()


def cost(units, digits=2):
    if units is None:
        return None
    return (
        Decimal(units) / Decimal(10000)
        if is_exact()
        else standard_money(units, 10000, digits)
    )


def percentage(numerator, denominator):
    if not is_exact():
        return standard_percentage(numerator, denominator)
    return Decimal(numerator) * 100 / Decimal(denominator) if denominator else None


def metric(identifier, label, value, unit, formula, source):
    result = standard_metric(identifier, label, value, unit, formula, source)
    if is_exact():
        result["value"] = value
    return result


def table(identifier, title, columns, rows, source, note=""):
    result = standard_table(identifier, title, columns, rows, source, note)
    if is_exact():
        for target, original in zip(result["rows"], rows, strict=True):
            target.update(original)
    return result
