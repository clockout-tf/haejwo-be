"""Native Polars calculations and small fact-building helpers."""

import math
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

import polars as pl

from .serialization import plain


def require_table(tables, name, columns):
    if name not in tables:
        raise ValueError(
            f"{name} 파일이 필요합니다. 동일한 열 구조의 CSV/JSON/JSONL/Parquet를 선택하세요."
        )
    frame = tables[name]
    missing = sorted(set(columns) - set(frame.columns))
    if missing:
        raise ValueError(f"{name}에 필수 열이 없습니다: {', '.join(missing)}")
    if frame.is_empty():
        raise ValueError(f"{name}에 데이터 행이 없습니다.")
    return frame.clone()


def require_unique(frame, key, name):
    values = frame[key]
    if values.null_count() or (values.cast(pl.String).str.strip_chars() == "").any():
        raise ValueError(f"{name}.{key}에 빈 식별자가 있습니다.")
    if values.is_duplicated().any():
        raise ValueError(f"{name}.{key}가 중복됩니다. 중복 행을 확인하세요.")


def numeric(frame, columns, nonnegative=False):
    """Check the finite numeric input before domain rules execute."""
    try:
        result = frame.with_columns(
            [
                pl.col(key).cast(
                    pl.Int64 if frame.schema[key].is_integer() else pl.Float64,
                    strict=True,
                )
                for key in columns
            ]
        )
    except pl.exceptions.PolarsError:
        raise ValueError(
            f"{', '.join(columns)} 열의 숫자가 아닌 값을 확인하세요."
        ) from None
    invalid = [
        pl.col(key).is_null()
        | ~pl.col(key).is_finite()
        | ((pl.col(key) < 0) if nonnegative else pl.lit(False))
        for key in columns
    ]
    if result.select(pl.any_horizontal(invalid).any()).item():
        raise ValueError(
            f"{', '.join(columns)} 열에 비어 있거나 유한하지 않은 숫자 또는 허용하지 않는 음수 값이 있습니다."
        )
    return result


def group_frames(frame, keys, *, drop_null=True):
    """Stable ordered groups for report sections that need whole-group context.

    Bulk group statistics should use group_by().agg() directly, not this iterator.
    """
    columns = [keys] if isinstance(keys, str) else list(keys)
    selected = frame.drop_nulls(columns) if drop_null else frame
    for key, group in selected.sort(
        columns, nulls_last=True, maintain_order=True
    ).group_by(columns, maintain_order=True):
        yield key[0] if isinstance(keys, str) else key, group


def grouped_sum(frame, key, value):
    return dict(
        frame.drop_nulls(key)
        .group_by(key)
        .agg(pl.col(value).sum())
        .sort(key)
        .iter_rows()
    )


def grouped_count(frame, key):
    return dict(frame.drop_nulls(key).group_by(key).len().sort(key).iter_rows())


def unique_count(series):
    return series.drop_nulls().n_unique()


def is_missing(value):
    return value is None or (isinstance(value, float) and not math.isfinite(value))


def finite(value, digits=4):
    if is_missing(value):
        return None
    value = float(value)
    return round(value, digits) if math.isfinite(value) else None


def pct(numerator, denominator, digits=2):
    return finite(100 * numerator / denominator, digits) if denominator else None


def change(current, previous, digits=2):
    return (
        pct(current - previous, previous, digits) if previous not in (None, 0) else None
    )


def money(value, divisor=1, digits=2):
    if value is None:
        return None
    quantum = Decimal(1).scaleb(-digits)
    return float(
        (Decimal(str(value)) / Decimal(divisor)).quantize(
            quantum, rounding=ROUND_HALF_EVEN
        )
    )


def metric(identifier, label, value, unit, formula, source):
    return {
        "id": identifier,
        "label": label,
        "value": plain(value),
        "unit": unit,
        "formula": formula,
        "source": source,
    }


def table(identifier, title, columns, rows, source, note=""):
    return {
        "id": identifier,
        "title": title,
        "columns": [{"key": key, "label": label} for key, label in columns],
        "rows": [
            plain({"id": f"{identifier}-r{i + 1}", **row}) for i, row in enumerate(rows)
        ],
        "source": source,
        "note": note,
    }


def chart(identifier, title, table_id, label_key, value_key, unit, kind="bar"):
    return {
        "id": identifier,
        "title": title,
        "kind": kind,
        "table_id": table_id,
        "label_key": label_key,
        "value_key": value_key,
        "unit": unit,
    }


def section(identifier, title, body="", metrics=None, tables=None, charts=None):
    return {
        "id": identifier,
        "title": title,
        "body": body,
        "metrics": metrics or [],
        "tables": tables or [],
        "charts": charts or [],
    }


def parse_datetimes(values: pl.Series, timezone: str | None = None) -> pl.Series:
    """Use explicit native formats; offset input is converted, not relabelled.

    The former UTC parser interpreted timezone-free values as UTC when a target
    zone was specified. Preserve that convention for existing domain contracts.
    """
    dtype = values.dtype
    if isinstance(dtype, pl.Datetime):
        if timezone:
            return (
                values.dt.convert_time_zone(timezone)
                if dtype.time_zone
                else values.dt.replace_time_zone("UTC").dt.convert_time_zone(timezone)
            )
        if dtype.time_zone:
            return (
                values.dt.convert_time_zone("Asia/Seoul")
                .dt.replace_time_zone(None)
                .cast(pl.Datetime("us"))
            )
        return values.cast(pl.Datetime("us"))
    if dtype == pl.Date:
        result = values.cast(pl.Datetime("us"))
        return (
            result.dt.replace_time_zone("UTC").dt.convert_time_zone(timezone)
            if timezone
            else result
        )
    text = pl.col(values.name).cast(pl.String).str.replace("T", " ")
    naive = pl.coalesce(
        [
            text.str.strptime(pl.Datetime("us"), "%Y-%m-%d %H:%M:%S%.f", strict=False),
            text.str.strptime(pl.Datetime("us"), "%Y-%m-%d %H:%M:%S", strict=False),
            text.str.strptime(pl.Date, "%Y-%m-%d", strict=False).cast(
                pl.Datetime("us")
            ),
        ]
    )
    if timezone:
        offset = pl.coalesce(
            [
                text.str.strptime(
                    pl.Datetime("us", "UTC"), "%Y-%m-%d %H:%M:%S%.f%#z", strict=False
                ),
                text.str.strptime(
                    pl.Datetime("us", "UTC"), "%Y-%m-%d %H:%M:%S%#z", strict=False
                ),
            ]
        )
        expr = pl.coalesce(
            [offset, naive.dt.replace_time_zone("UTC")]
        ).dt.convert_time_zone(timezone)
    else:
        expr = naive
    return values.to_frame().select(expr.alias(values.name)).to_series()


def date_column(frame, key, timezone=None):
    values = parse_datetimes(frame[key], timezone)
    if values.null_count():
        raise ValueError(f"{key} 열의 날짜를 해석할 수 없습니다.")
    return frame.with_columns(
        values.alias("_time"),
        values.dt.strftime("%Y-%m-%d").alias("_day"),
        values.dt.strftime("%Y-%m").alias("_month"),
    )


def month_shift(period, delta=0):
    dt = datetime.strptime(str(period), "%Y-%m")
    y, m = divmod(dt.year * 12 + dt.month - 1 + delta, 12)
    return f"{y:04d}-{m + 1:02d}"


def month_bounds(period):
    start = datetime.strptime(str(period), "%Y-%m")
    return start, datetime.strptime(month_shift(period, 1), "%Y-%m")


def quarter_shift(period, delta=0):
    year, quarter = period.split("-Q")
    y, q = divmod(int(year) * 4 + int(quarter) - 1 + delta, 4)
    return f"{y:04d}-Q{q + 1}"


def calendar_days(start, end):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def select_period(frame, period, allow_all=True):
    if period in (None, "", "all"):
        if allow_all:
            return frame.clone()
        period = frame["_month"].min()
    period = str(period)
    if len(period) == 7 and period[4] == "-" and period[5:7].isdigit():
        selected = frame.filter(pl.col("_month") == period)
    elif len(period) == 10:
        selected = frame.filter(pl.col("_day") == period)
    elif len(period) == 7 and period[4:6] == "-Q" and period[-1] in "1234":
        selected = frame.filter(
            (pl.col("_time").dt.year() == int(period[:4]))
            & (pl.col("_time").dt.quarter() == int(period[-1]))
        )
    else:
        raise ValueError(
            "기간은 YYYY-MM, YYYY-MM-DD, YYYY-Q1 또는 all 형식으로 선택하세요."
        )
    if selected.is_empty():
        raise ValueError(
            f"{period}에 관측된 데이터가 없습니다. 다른 기간을 선택하세요."
        )
    return selected
