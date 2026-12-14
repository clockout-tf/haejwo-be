"""Read the independently checkable metrics recorded for each public form."""

from decimal import ROUND_HALF_UP, Decimal


def _field(facts, field):
    return facts[field]["value"]


def _values(facts, fields):
    return {key: _field(facts, key) for key in fields}


def _rows(facts, table):
    rows = facts[table]
    return [rows["rows"][identity] for identity in rows["order"]]


def _decimal(value):
    return format(Decimal(str(value)).normalize(), "f") if value is not None else None


def observed_source_variant(key, facts):
    if key == "D03-01":
        fields = _values(facts, ("transactions", "customers", "observed_months"))
        fields["annual"] = [
            [
                _field(row, "year"),
                _field(row, "transactions"),
                _decimal(_field(row, "net")),
            ]
            for row in _rows(facts, "annual_kpis")
        ]
        return fields, len(fields["annual"]) > 1
    if key == "D03-02":
        metrics = {
            _field(row, "label"): [
                _decimal(_field(row, field))
                for field in ("current", "previous", "month_change", "year_change")
            ]
            for row in _rows(facts, "monthly_kpis")
            if _field(row, "label") in {"거래 건수", "관측 고객 수", "순현금흐름"}
        }
        return {"monthly": metrics}, metrics["거래 건수"][1] is not None
    if key == "D04-01":
        ids = [_field(row, "source_id") for row in _rows(facts, "source_documents")]
        return {
            "document_count": _field(facts, "document_count"),
            "document_ids": ids,
        }, len(ids) > 1
    if key == "D04-04":
        companies = sorted(
            [_field(row, field) for field in ("company", "count", "source_id")]
            for row in _rows(facts, "company_evidence")
        )
        return {
            "selected_docs": _field(facts, "selected_docs"),
            "companies": companies,
        }, len(companies) > 1
    if key == "D04-05":
        watchlist = sorted(
            [_field(row, field) for field in ("company", "theme")]
            for row in _rows(facts, "watchlist")
        )
        risks = sorted(
            [_field(row, field) for field in ("company", "theme", "days", "source_id")]
            for row in _rows(facts, "risk_items")
        )
        return {"watchlist": watchlist, "risks": risks}, len(risks) > 1
    if key in {"D05-02", "D05-03"}:
        result = _values(
            facts,
            (
                "active_groups",
                "sessions",
                "no_completion_groups",
                "priority_groups",
                "inspection_groups",
            ),
        )
        result["inspection"] = [
            [_field(row, field) for field in ("label", "users", "count", "complete")]
            for row in _rows(facts, "inspection_rows")
        ]
        return result, result["inspection_groups"] > 0
    if key == "D05-04":
        result = _values(facts, ("pairs", "support", "learners", "pre_completion"))
        result["states"] = {
            _field(row, "label"): _field(row, "count")
            for row in _rows(facts, "risk_states")
        }
        return result, result["support"] > 0
    if key == "D05-05":
        result = _values(facts, ("clean", "noisy", "days", "gaps"))
        result["daily"] = [
            [_field(row, field) for field in ("label", "noisy", "count")]
            for row in _rows(facts, "daily_counts")
        ]
        return result, result["gaps"] > 0
    if key == "D06-01":
        days = [
            [_field(row, field) for field in ("label", "count")]
            for row in _rows(facts, "chart_3_0_points")
        ]
        visits = sorted(
            [_field(row, field) for field in ("short", "devices", "count")]
            for row in _rows(facts, "p09-table0")
        )
        return {"entrance_days": days, "zone_visits": visits}, len(days) > 1
    if key == "D07-01":
        fields = _values(facts, ("requests", "abnormal_count"))
        return fields, bool(fields["abnormal_count"])
    if key == "D08-02":
        fields = _values(
            facts, ("evaluation_runs", "evaluation_errors", "read_throughput")
        )
        # Registration examples retain their two-decimal observation contract.
        # This summary never modifies the full-precision facts or rule inputs.
        if fields["read_throughput"] is not None:
            fields["read_throughput"] = _decimal(
                Decimal(str(fields["read_throughput"])).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            )
        return fields, fields["read_throughput"] is not None
    if key == "D08-03":
        fields = _values(
            facts,
            (
                "evaluated",
                "assessed",
                "candidates",
                "true_positives",
                "error_denominator",
                "precision",
                "recall",
            ),
        )
        return fields, bool(fields["error_denominator"])
    if key == "D09-02":
        fields = _values(facts, ("retained", "prior_population"))
        return fields, fields["prior_population"] is not None
    if key == "D10-01":
        fields = _values(facts, ("p01_line006", "p01_line009"))
        return fields, bool(fields["p01_line009"])
    if key == "D10-02":
        fields = _values(facts, ("count", "anomalies", "risk"))
        return fields, bool(fields["anomalies"])
    if key == "D10-04":
        delta = next(
            row["delta"]["value"]
            for row in _rows(facts, "period_comparison")
            if row["label"]["value"] == "전체 접근 로그"
        )
        fields = _values(facts, ("count", "anomalies"))
        fields.update(
            calendar_days=len(facts["daily_scores"]["order"]), count_delta=delta
        )
        return fields, delta is not None
    if key == "D11-01":
        fields = _values(
            facts, ("total", "month_change", "observed_days", "calendar_days")
        )
        return fields, fields["month_change"] is not None
    if key == "D11-02":
        fields = _values(facts, ("candidates", "evaluated"))
        fields["investigation_count"] = len(facts["investigations"]["order"])
        return fields, bool(fields["candidates"])
    if key == "D13-01":
        fields = _values(
            facts,
            (
                "requests",
                "total_tokens",
                "input_tokens",
                "output_tokens",
                "concentration_share",
                "overall_level",
            ),
        )
        return fields, bool(fields["input_tokens"])
    return None
