"""Company asset summary for the visible, current report revision."""

from app.core.contracts import dto
from app.core.exceptions import AppError
from app.modules.report.service import report_access
from app.platform.database.store import UnitOfWork


def company_report_assets(
    u: UnitOfWork, actor: str, company_id: str, *, org_id: str | None
) -> list[dict]:
    assets = []
    for row in u.rows("reports", owner_company_id=company_id):
        context = row["work_context"]
        if org_id and context["org_id"] != org_id:
            continue
        try:
            report_access(u, row["id"], actor)
        except AppError as error:
            if error.status != 404:
                raise
            continue
        revision = u.one(
            "report_revisions",
            id=row["latest_revision_id"],
            report_id=row["id"],
            owner_company_id=company_id,
        )
        if not revision:
            continue
        assets.append(
            dto(
                "CompanyAsset",
                row,
                kind="report",
                title=revision["title"],
                org_id=context["org_id"],
                version_id=revision["id"],
                expires_at=min(row["expires_at"], revision["expires_at"]),
            )
        )
    return assets
