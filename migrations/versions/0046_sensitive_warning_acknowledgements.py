"""Store revision-scoped sensitive warning acknowledgements."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.platform.database.ownership import OWNERSHIP_CHECK, install_ownership_triggers

revision = "0046_warning_ack"
down_revision = "0045_support_ticket_parity"
branch_labels = None
depends_on = None

TABLE = "report_warning_acknowledgements"
COLUMNS = {
    "id",
    "review_request_id",
    "revision_id",
    "reviewer_id",
    "warning_set_digest",
    "warning_summary",
    "rule_version",
    "acknowledged_at",
    "created_at",
    "expires_at",
    "access_state",
    "ownership_kind",
    "ownership_user_id",
    "ownership_company_id",
}
UNIQUE_SCOPE = (
    "review_request_id",
    "revision_id",
    "reviewer_id",
    "warning_set_digest",
)
CHECKS = {
    "ck_report_warning_acknowledgements_0": (
        "access_state IN ('active','inaccessible','purge_pending','purged')"
    ),
    "ck_report_warning_acknowledgements_1": (
        "warning_set_digest IS NULL OR length(warning_set_digest) = 64"
    ),
    "ck_report_warning_acknowledgements_2": (
        "acknowledged_at IS NULL OR acknowledged_at >= created_at"
    ),
    "ck7_report_warning_acknowledgements_minimum": (
        "access_state <> 'purged' OR review_request_id IS NULL "
        "AND revision_id IS NULL AND reviewer_id IS NULL "
        "AND warning_set_digest IS NULL AND warning_summary IS NULL "
        "AND rule_version IS NULL AND acknowledged_at IS NULL"
    ),
    "ck7_report_warning_acknowledgements_required": (
        "access_state <> 'active' OR review_request_id IS NOT NULL "
        "AND revision_id IS NOT NULL AND reviewer_id IS NOT NULL "
        "AND warning_set_digest IS NOT NULL AND warning_summary IS NOT NULL "
        "AND rule_version IS NOT NULL AND acknowledged_at IS NOT NULL"
    ),
    "ck_report_warning_acknowledgements_inherited_owner": OWNERSHIP_CHECK,
}
INDEXES = {
    "ix_report_warning_acknowledgements_expires_at": ("expires_at",),
    "ix_report_warning_acknowledgements_review_request_id": ("review_request_id",),
    "ix_report_warning_acknowledgements_revision_id": ("revision_id",),
    "ix_report_warning_acknowledgements_reviewer_id": ("reviewer_id",),
    "ix_report_warning_acknowledgements_ownership_user_id": ("ownership_user_id",),
    "ix_report_warning_acknowledgements_ownership_company_id": (
        "ownership_company_id",
    ),
    "ix7_report_warning_acknowledgements_0": ("expires_at", "access_state"),
}


def _already_created_from_current_metadata(bind) -> bool:
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE):
        return False
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    checks = {check["name"] for check in inspector.get_check_constraints(TABLE)}
    uniques = {
        frozenset(item["column_names"])
        for item in inspector.get_unique_constraints(TABLE)
    }
    indexes = {item["name"] for item in inspector.get_indexes(TABLE)}
    expected_indexes = set(INDEXES)
    foreign_keys = {item["name"] for item in inspector.get_foreign_keys(TABLE)}
    expected_foreign_keys = {
        f"fk_{TABLE}_{column}"
        for column in (
            "review_request_id",
            "revision_id",
            "reviewer_id",
            "ownership_user_id",
            "ownership_company_id",
        )
    }
    if (
        columns != COLUMNS
        or not set(CHECKS) <= checks
        or frozenset(UNIQUE_SCOPE) not in uniques
        or not expected_indexes <= indexes
        or not expected_foreign_keys <= foreign_keys
    ):
        raise RuntimeError("민감 WARN 확인 테이블이 현재 스키마와 다릅니다.")
    trigger = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE t.tgname = 'inherit_ownership' AND NOT t.tgisinternal "
            "AND c.relname = :table AND n.nspname = current_schema())"
        ),
        {"table": TABLE},
    ).scalar_one()
    if not trigger:
        raise RuntimeError("민감 WARN 확인의 소유권 trigger가 없습니다.")
    return True


def upgrade() -> None:
    bind = op.get_bind()
    if _already_created_from_current_metadata(bind):
        return

    op.create_table(
        TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column(
            "review_request_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "review_requests.id",
                name=f"fk_{TABLE}_review_request_id",
                ondelete="RESTRICT",
            ),
        ),
        sa.Column(
            "revision_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "report_revisions.id",
                name=f"fk_{TABLE}_revision_id",
                ondelete="RESTRICT",
            ),
        ),
        sa.Column(
            "reviewer_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id", name=f"fk_{TABLE}_reviewer_id", ondelete="SET NULL"
            ),
        ),
        sa.Column("warning_set_digest", sa.Text()),
        sa.Column("warning_summary", postgresql.JSONB()),
        sa.Column("rule_version", sa.Text()),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("access_state", sa.Text(), nullable=False),
        sa.Column("ownership_kind", sa.Text(), nullable=True),
        sa.Column(
            "ownership_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name=f"fk_{TABLE}_ownership_user_id",
                ondelete="RESTRICT",
            ),
        ),
        sa.Column(
            "ownership_company_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "companies.id",
                name=f"fk_{TABLE}_ownership_company_id",
                ondelete="RESTRICT",
            ),
        ),
        sa.UniqueConstraint(*UNIQUE_SCOPE),
        *(
            sa.CheckConstraint(expression, name=name)
            for name, expression in CHECKS.items()
        ),
    )
    for name, columns in INDEXES.items():
        op.create_index(name, TABLE, list(columns))
    install_ownership_triggers(bind, {TABLE})


def downgrade() -> None:
    raise RuntimeError(
        "민감 WARN 확인 이력은 마이그레이션 rollback으로 삭제할 수 없습니다."
    )
