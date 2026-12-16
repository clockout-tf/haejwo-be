"""Server-owned metadata used by the approved DOCX-to-flow versions."""

from datetime import datetime
from zoneinfo import ZoneInfo

from app.core.contracts import digest
from app.modules.report.calculations import CalculatedFacts

RENDERER_KEY = "approved-native-flow"


def document_facts(
    definition: dict,
    *,
    actor_name: str,
    created_at: datetime,
    report_start: datetime,
    report_end: datetime,
    zone: ZoneInfo,
) -> CalculatedFacts:
    def local_date(instant: datetime) -> str:
        return instant.astimezone(zone).date().isoformat()

    facts, provenance = {}, {}
    values = {
        "author": (actor_name, "none"),
        "created_date": (local_date(created_at), "date"),
        "report_period": (
            f"{local_date(report_start)} ~ {local_date(report_end)}",
            "none",
        ),
    }
    for field, (value, unit) in values.items():
        if field not in definition["facts_schema"]["properties"]:
            continue
        proof = {"kind": "system", "field": field, "snapshot_sha256": digest(value)}
        evidence = "e_" + digest(proof)
        provenance[evidence] = proof
        facts[field] = {
            "value": value,
            "unit": unit,
            "status": "available",
            "verification": "system_verified",
            "evidence_ids": [evidence],
        }
    # Source grids contain fixed row identities; their values bind to existing
    # metadata or authored fields. They are never supplied by the writer.
    for field, schema in definition["facts_schema"]["properties"].items():
        properties = schema.get("properties", {})
        row_ids = properties.get("order", {}).get("const")
        if row_ids is not None and "rows" in properties:
            facts[field] = {
                "order": list(row_ids),
                "rows": {row: {} for row in row_ids},
            }
    return CalculatedFacts(facts, provenance)
