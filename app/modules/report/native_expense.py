"""Calculate and pin the approved Korean won expense table."""

import re
from datetime import datetime

from app.core.contracts import digest
from app.core.exceptions import require
from app.modules.document import ExtractedDocument, from_blocks
from app.modules.report.calculations import (
    CalculatedFacts,
    PreparedInput,
    Row,
    normalize_input,
)
from app.platform.storage.files import sha

MODULE = ("native-expense", 1)
ROLE = "native_expense_receipts"
AMOUNTS = ("supply_krw", "vat_krw", "total_krw")
COLUMNS = ("expense_date", "vendor", "item", "account", "description", *AMOUNTS)
MAX_WON = (1 << 53) - 1
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def plan() -> dict:
    column_types = {
        "expense_date": "date",
        "supply_krw": "integer",
        "vat_krw": "integer",
    }
    return {
        "mode": "domain",
        "module_key": MODULE[0],
        "rule_version": MODULE[1],
        "input_roles": [
            {
                "id": ROLE,
                "formats": ["json", "csv"],
                "columns": [
                    {
                        "name": name,
                        "type": column_types.get(name, "string"),
                        "nullable": name in {"account", "description"},
                        "unit": "KRW" if name in AMOUNTS else "none",
                    }
                    for name in ("receipt_id", *COLUMNS[:-1])
                ],
                "key_columns": ["receipt_id"],
                "time_column": "expense_date",
                "timezone": "Asia/Seoul",
                "duplicate_policy": "reject",
                "required": True,
            }
        ],
        "outputs": ["expense_items"],
        "parameters": {},
        "tests": [],
    }


def _receipts(source: PreparedInput, role: dict) -> tuple[Row, ...]:
    rows = normalize_input(source, role)
    require(0 < len(rows) < 1000, "INVALID_CONTENT", 422)
    for row in rows:
        key = row["receipt_id"]
        require(
            isinstance(key, str) and KEY.fullmatch(key) and key != "total",
            "INVALID_CONTENT",
            422,
        )
        require(
            all(
                isinstance(row[name], str) and row[name].strip()
                for name in ("vendor", "item")
            )
            and all(
                row[name] is None
                or isinstance(row[name], str)
                and len(row[name]) <= 1000
                for name in ("vendor", "item", "account", "description")
            )
            and all(
                type(row[name]) is int and abs(row[name]) <= MAX_WON
                for name in AMOUNTS[:2]
            ),
            "INVALID_CONTENT",
            422,
            "증빙별 거래처·항목과 정수 원 단위 공급가액·부가세를 확인하세요.",
        )
    return rows


def extract(source: PreparedInput, role: dict) -> ExtractedDocument:
    return from_blocks(
        [
            {
                "kind": "paragraph",
                "locator": f"record:{row['receipt_id']}",
                "text": f"{row['expense_date']} {row['vendor']} {row['item']} {row['description'] or ''}",
            }
            for row in _receipts(source, role)
        ]
    )


def compute(
    definition: dict, sources: list[PreparedInput], start: datetime, end: datetime
) -> CalculatedFacts:
    require(len(sources) == 1 and sources[0].role_id == ROLE, "INVALID_CONTENT", 422)
    source = sources[0]
    role = definition["calculation_plan"]["input_roles"][0]
    raw = _receipts(source, role)
    rows = {
        row["receipt_id"]: {
            **{name: str(row[name] or "") for name in COLUMNS[:-3]},
            **{name: row[name] for name in AMOUNTS[:2]},
            "total_krw": row["supply_krw"] + row["vat_krw"],
        }
        for row in raw
    }
    totals = {name: sum(row[name] for row in rows.values()) for name in AMOUNTS}
    require(
        all(abs(row["total_krw"]) <= MAX_WON for row in rows.values())
        and all(abs(amount) <= MAX_WON for amount in totals.values()),
        "INVALID_CONTENT",
        422,
    )
    rows["total"] = {
        **dict.fromkeys(COLUMNS[:-3], ""),
        "expense_date": "총 지출금액",
        **totals,
    }
    proof = {
        "kind": "calculation",
        "rule_key": MODULE[0],
        "rule_version": MODULE[1],
        "input_version_ids": [source.version_id],
        "input_digest": sha(source.content),
        "scope": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "timezone": role["timezone"],
        },
        "selection_digest": digest(list(rows)[:-1]),
        "counts": {"receipts": len(raw)},
        "numerator": None,
        "denominator": None,
        "normalizer_version": "poc-structured-v1",
        "selection_manifest_ref_id": None,
    }
    evidence = "e_" + digest(proof)
    result = CalculatedFacts(
        {
            "expense_items": {
                "order": list(rows),
                "rows": {
                    row_id: {
                        name: {
                            "value": value,
                            "unit": "KRW" if name in AMOUNTS else "none",
                            "status": "available",
                            "verification": "raw_computed"
                            if name in AMOUNTS
                            else "source_quoted",
                            "evidence_ids": [evidence],
                        }
                        for name, value in row.items()
                    }
                    for row_id, row in rows.items()
                },
            }
        },
        {evidence: proof},
    )

    if {"expense_details", "expense_total"} <= set(
        definition["calculation_plan"]["outputs"]
    ):
        original = result.facts["expense_items"]
        result.facts["expense_details"] = {
            "order": original["order"][:-1],
            "rows": {key: original["rows"][key] for key in original["order"][:-1]},
        }
        result.facts["expense_total"] = {
            "order": ["total"],
            "rows": {"total": original["rows"]["total"]},
        }
    return result
