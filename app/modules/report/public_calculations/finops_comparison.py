"""Additional source-backed service changes; historical calculations stay intact."""

from datetime import date, timedelta

import polars as pl

from .finops_precision import cost


def service_comparison(raw, month):
    previous = (date.fromisoformat(month + "-01") - timedelta(days=1)).strftime("%Y-%m")
    prior = raw.filter(pl.col("_month") == previous)
    current = raw.filter(pl.col("_month") == month)

    def groups(frame):
        label = pl.col("service").cast(pl.String).fill_null("").str.strip_chars()
        frame = frame.with_columns(
            pl.when(label == "")
            .then(pl.lit("미분류"))
            .otherwise(label)
            .alias("_service")
        )
        return dict(
            frame.group_by("_service").agg(pl.col("_cost_units").sum()).iter_rows()
        )

    before, after = groups(prior), groups(current)

    def amount(units):
        return cost(units)

    rows = []
    if prior.height:
        keys = sorted(
            before.keys() | after.keys(),
            key=lambda label: (-(after.get(label, 0) - before.get(label, 0)), label),
        )
        rows = [
            {
                "label": label,
                "previous": amount(before.get(label, 0)),
                "current": amount(after.get(label, 0)),
                "delta": amount(after.get(label, 0) - before.get(label, 0)),
            }
            for label in keys
        ]
    return {"available": bool(prior.height), "previous_period": previous, "rows": rows}
