"""Add company-scoped designations for owner-managed PC input sources."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0048_company_pc_sources"
down_revision = "0047_concurrent_workflows"
branch_labels = None
depends_on = None

DESIGNATIONS = "company_pc_input_source_designations"
DEFAULTS = "company_pc_input_source_defaults"


def _already_created_from_current_metadata(
    bind: sa.Connection,
    table_name: str,
    *,
    columns: dict[str, tuple[sa.types.TypeEngine, bool]],
    checks: set[str],
    unique: set[frozenset[str]],
    indexes: set[tuple[str, tuple[str, ...]]],
    foreign_keys: set[tuple[str, str, str]],
) -> bool:
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return False

    actual_columns = {item["name"]: item for item in inspector.get_columns(table_name)}
    expected_columns = {
        name: (kind.compile(dialect=bind.dialect), nullable)
        for name, (kind, nullable) in columns.items()
    }
    if set(actual_columns) != set(expected_columns) or any(
        actual_columns[name]["type"].compile(dialect=bind.dialect) != kind
        or actual_columns[name]["nullable"] != nullable
        for name, (kind, nullable) in expected_columns.items()
    ):
        raise RuntimeError(f"{table_name} 컬럼이 현재 ERD와 다릅니다.")

    actual_checks = {
        item["name"] for item in inspector.get_check_constraints(table_name)
    }
    actual_unique = {
        frozenset(item["column_names"])
        for item in inspector.get_unique_constraints(table_name)
    }
    actual_indexes = {
        (item["name"], tuple(item["column_names"] or ()))
        for item in inspector.get_indexes(table_name)
    }
    actual_foreign_keys = {
        (
            item["name"],
            item["constrained_columns"][0],
            item.get("options", {}).get("ondelete", "NO ACTION"),
        )
        for item in inspector.get_foreign_keys(table_name)
    }
    if (
        actual_checks != checks
        or actual_unique != unique
        or actual_indexes != indexes
        or actual_foreign_keys != foreign_keys
    ):
        raise RuntimeError(f"{table_name} 제약 또는 인덱스가 현재 ERD와 다릅니다.")
    return True


def _designation_exists(bind: sa.Connection) -> bool:
    return _already_created_from_current_metadata(
        bind,
        DESIGNATIONS,
        columns={
            "id": (postgresql.UUID(as_uuid=False), False),
            "company_id": (postgresql.UUID(as_uuid=False), False),
            "source_id": (postgresql.UUID(as_uuid=False), False),
            "display_alias": (sa.Text(), False),
            "status": (sa.Text(), False),
            "designation_version": (sa.BigInteger(), False),
            "created_at": (sa.DateTime(timezone=True), False),
            "updated_at": (sa.DateTime(timezone=True), False),
            "revoked_at": (sa.DateTime(timezone=True), True),
        },
        checks={f"ck_{DESIGNATIONS}_{number}" for number in range(5)},
        unique={frozenset({"company_id", "source_id"})},
        indexes={
            (
                f"{DESIGNATIONS}_company_id_source_id_key",
                ("company_id", "source_id"),
            ),
            (f"ix_{DESIGNATIONS}_company_id", ("company_id",)),
            (f"ix_{DESIGNATIONS}_source_id", ("source_id",)),
        },
        foreign_keys={
            (f"fk_{DESIGNATIONS}_company_id", "company_id", "CASCADE"),
            (f"fk_{DESIGNATIONS}_source_id", "source_id", "CASCADE"),
        },
    )


def _defaults_exist(bind: sa.Connection) -> bool:
    return _already_created_from_current_metadata(
        bind,
        DEFAULTS,
        columns={
            "id": (postgresql.UUID(as_uuid=False), False),
            "designation_id": (postgresql.UUID(as_uuid=False), False),
            "classification_default": (sa.Text(), True),
            "policy_version": (sa.BigInteger(), False),
            "updated_by": (postgresql.UUID(as_uuid=False), True),
            "updated_at": (sa.DateTime(timezone=True), False),
        },
        checks={f"ck_{DEFAULTS}_{number}" for number in range(2)},
        unique={frozenset({"designation_id"})},
        indexes={
            (f"{DEFAULTS}_designation_id_key", ("designation_id",)),
            (f"ix_{DEFAULTS}_designation_id", ("designation_id",)),
            (f"ix_{DEFAULTS}_updated_by", ("updated_by",)),
        },
        foreign_keys={
            (f"fk_{DEFAULTS}_designation_id", "designation_id", "CASCADE"),
            (f"fk_{DEFAULTS}_updated_by", "updated_by", "SET NULL"),
        },
    )


def upgrade() -> None:
    bind = op.get_bind()
    if not _designation_exists(bind):
        op.create_table(
            DESIGNATIONS,
            sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
            sa.Column(
                "company_id",
                postgresql.UUID(as_uuid=False),
                sa.ForeignKey(
                    "companies.id",
                    name=f"fk_{DESIGNATIONS}_company_id",
                    ondelete="CASCADE",
                ),
                nullable=False,
            ),
            sa.Column(
                "source_id",
                postgresql.UUID(as_uuid=False),
                sa.ForeignKey(
                    "sources.id",
                    name=f"fk_{DESIGNATIONS}_source_id",
                    ondelete="CASCADE",
                ),
                nullable=False,
            ),
            sa.Column("display_alias", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("designation_version", sa.BigInteger(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True)),
            sa.UniqueConstraint(
                "company_id",
                "source_id",
                name=f"{DESIGNATIONS}_company_id_source_id_key",
            ),
            sa.CheckConstraint(
                "length(display_alias) BETWEEN 1 AND 80",
                name=f"ck_{DESIGNATIONS}_0",
            ),
            sa.CheckConstraint(
                "status IN ('active','revoked')",
                name=f"ck_{DESIGNATIONS}_1",
            ),
            sa.CheckConstraint(
                "designation_version >= 1",
                name=f"ck_{DESIGNATIONS}_2",
            ),
            sa.CheckConstraint(
                "(status = 'active' AND revoked_at IS NULL) OR "
                "(status = 'revoked' AND revoked_at IS NOT NULL)",
                name=f"ck_{DESIGNATIONS}_3",
            ),
            sa.CheckConstraint(
                "revoked_at IS NULL OR revoked_at >= created_at",
                name=f"ck_{DESIGNATIONS}_4",
            ),
        )
        op.create_index(f"ix_{DESIGNATIONS}_company_id", DESIGNATIONS, ["company_id"])
        op.create_index(f"ix_{DESIGNATIONS}_source_id", DESIGNATIONS, ["source_id"])

    if not _defaults_exist(bind):
        op.create_table(
            DEFAULTS,
            sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
            sa.Column(
                "designation_id",
                postgresql.UUID(as_uuid=False),
                sa.ForeignKey(
                    f"{DESIGNATIONS}.id",
                    name=f"fk_{DEFAULTS}_designation_id",
                    ondelete="CASCADE",
                ),
                nullable=False,
            ),
            sa.Column("classification_default", sa.Text()),
            sa.Column("policy_version", sa.BigInteger(), nullable=False),
            sa.Column(
                "updated_by",
                postgresql.UUID(as_uuid=False),
                sa.ForeignKey(
                    "users.id",
                    name=f"fk_{DEFAULTS}_updated_by",
                    ondelete="SET NULL",
                ),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "designation_id",
                name=f"{DEFAULTS}_designation_id_key",
            ),
            sa.CheckConstraint(
                "classification_default IS NULL OR classification_default IN ('L1','L2','L3')",
                name=f"ck_{DEFAULTS}_0",
            ),
            sa.CheckConstraint(
                "policy_version >= 2",
                name=f"ck_{DEFAULTS}_1",
            ),
        )
        op.create_index(f"ix_{DEFAULTS}_designation_id", DEFAULTS, ["designation_id"])
        op.create_index(f"ix_{DEFAULTS}_updated_by", DEFAULTS, ["updated_by"])


def downgrade() -> None:
    op.drop_table(DEFAULTS)
    op.drop_table(DESIGNATIONS)
