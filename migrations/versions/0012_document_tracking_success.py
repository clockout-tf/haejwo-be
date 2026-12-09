"""Record the most recent confirmed source tracking check."""

import sqlalchemy as sa
from alembic import op

revision = "0012_document_tracking_success"
down_revision = "0011_team_withdrawal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("documents")}
    if "last_successful_check_at" not in columns:
        op.add_column(
            "documents",
            sa.Column("last_successful_check_at", sa.DateTime(timezone=True)),
        )
    # A successful attempt alone cannot prove which document was inspected.
    # Keep only a final-epoch attempt whose result points back to a version of
    # the same still source-bound document.
    bind.execute(
        sa.text(
            """
            UPDATE documents AS d
               SET last_successful_check_at = verified.checked_at
              FROM (
                    SELECT j.target_id AS document_id, max(a.finished_at) AS checked_at
                      FROM jobs AS j
                      JOIN job_attempts AS a ON a.job_id = j.id
                      JOIN documents AS current_document
                        ON current_document.id = j.target_id
                       AND current_document.source_id IS NOT NULL
                       AND current_document.external_id IS NOT NULL
                      JOIN sources AS current_source
                        ON current_source.id = current_document.source_id
                       AND current_source.kind = 'drive'
                       AND current_source.purpose = 'input'
                      JOIN document_versions AS result_version
                        ON result_version.id = j.result_ref
                       AND result_version.document_id = current_document.id
                     WHERE j.kind = 'track_document'
                       AND j.status = 'succeeded'
                       AND a.lease_epoch = j.lease_epoch
                       AND a.outcome = 'succeeded'
                       AND a.finished_at IS NOT NULL
                     GROUP BY j.target_id
                   ) AS verified
             WHERE d.id = verified.document_id
               AND d.last_successful_check_at IS NULL
            """
        )
    )


def downgrade() -> None:
    raise RuntimeError(
        "문서 추적 성공 시각 마이그레이션은 자동으로 되돌릴 수 없습니다."
    )
