"""Add document classification policy, requests, defaults and audit."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0043_classification_policy"
down_revision = "0043_merge_0042_heads"
branch_labels = None
depends_on = None

_FRESH_SCHEMA_COLUMNS = {
    "classification_policies": {
        "id",
        "resource_type",
        "resource_id",
        "classification",
        "confirmation_state",
        "owner_only_read",
        "sole_viewer_user_id",
        "policy_version",
        "updated_by",
        "updated_at",
        "reassessment_state",
    },
    "classification_source_defaults": {
        "id",
        "source_id",
        "scope_type",
        "scope_id",
        "classification_default",
        "policy_version",
        "updated_by",
        "updated_at",
    },
    "classification_requests": {
        "id",
        "resource_type",
        "resource_id",
        "requested_by",
        "requested_classification",
        "requested_owner_only_read",
        "requested_sole_viewer_user_id",
        "previous_policy",
        "expected_policy_version",
        "status",
        "reason",
        "decision_due_at",
        "decided_by",
        "decision_reason",
        "created_at",
        "decided_at",
    },
    "classification_audit_events": {
        "id",
        "resource_type",
        "resource_id",
        "actor_user_id",
        "request_id",
        "event_type",
        "policy_version",
        "before_policy",
        "after_policy",
        "reason",
        "created_at",
        "expires_at",
    },
}
_FRESH_SCHEMA_CHECKS = {
    "classification_policies": {
        f"ck_classification_policies_{index}" for index in range(5)
    },
    "classification_source_defaults": {
        f"ck_classification_source_defaults_{index}" for index in range(3)
    },
    "classification_requests": {
        f"ck_classification_requests_{index}" for index in range(2)
    },
    "classification_audit_events": {
        "ck_classification_audit_events_0",
        "ck_classification_audit_events_1",
    },
}
_FRESH_SCHEMA_UNIQUES = {
    "classification_policies": {"resource_type", "resource_id"},
    "classification_source_defaults": {"source_id", "scope_type", "scope_id"},
}
_FRESH_SCHEMA_INDEXES = {
    "classification_policies": {
        "ix_classification_policies_sole_viewer_user_id",
        "ix_classification_policies_updated_by",
    },
    "classification_source_defaults": {"ix_classification_source_defaults_updated_by"},
    "classification_requests": {
        "ix7_classification_requests_0",
        "ix_classification_requests_requested_by",
        "ix_classification_requests_requested_sole_viewer_user_id",
        "ix_classification_requests_decided_by",
    },
    "classification_audit_events": {
        "ix7_classification_audit_events_0",
        "ix_classification_audit_events_actor_user_id",
        "ix_classification_audit_events_request_id",
    },
}


def _has_complete_fresh_schema(bind) -> bool:
    """0001가 현재 metadata로 이미 만든 정책 테이블을 검증한다."""
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    existing = tables.intersection(_FRESH_SCHEMA_COLUMNS)
    if not existing:
        return False
    if existing != set(_FRESH_SCHEMA_COLUMNS):
        raise RuntimeError(
            "classification schema가 일부만 존재해 0043을 적용할 수 없습니다."
        )

    for table, expected_columns in _FRESH_SCHEMA_COLUMNS.items():
        actual_columns = {column["name"] for column in inspector.get_columns(table)}
        checks = {item["name"] for item in inspector.get_check_constraints(table)}
        unique_columns = {
            frozenset(item["column_names"])
            for item in inspector.get_unique_constraints(table)
        }
        actual_indexes = {item["name"] for item in inspector.get_indexes(table)}
        expected_unique = _FRESH_SCHEMA_UNIQUES.get(table, set())
        expected_unique = {frozenset(expected_unique)} if expected_unique else set()
        if (
            actual_columns != expected_columns
            or not _FRESH_SCHEMA_CHECKS[table].issubset(checks)
            or not expected_unique.issubset(unique_columns)
            or (
                actual_indexes != _FRESH_SCHEMA_INDEXES[table]
                if table == "classification_audit_events"
                else not _FRESH_SCHEMA_INDEXES[table].issubset(actual_indexes)
            )
        ):
            raise RuntimeError(
                f"기존 {table} 구조가 classification 0043 계약과 다릅니다."
            )

    trigger = bind.execute(
        sa.text("""SELECT EXISTS (
            SELECT 1 FROM pg_trigger AS trigger
            JOIN pg_class AS relation ON relation.oid = trigger.tgrelid
            JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            WHERE trigger.tgname = 'trg_classification_audit_events_append_only'
              AND NOT trigger.tgisinternal
              AND namespace.nspname = current_schema()
        )""")
    ).scalar_one()
    if not trigger:
        raise RuntimeError("기존 classification 감사 보존 trigger가 없습니다.")
    return True


def upgrade() -> None:
    if _has_complete_fresh_schema(op.get_bind()):
        return
    op.create_table(
        "classification_policies",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("resource_type", sa.Text(), nullable=False),
        sa.Column("resource_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("classification", sa.Text(), nullable=False),
        sa.Column("confirmation_state", sa.Text(), nullable=False),
        sa.Column("owner_only_read", sa.Boolean(), nullable=False),
        sa.Column(
            "sole_viewer_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name="fk_classification_policies_sole_viewer_user_id",
                ondelete="SET NULL",
            ),
        ),
        sa.Column("policy_version", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name="fk_classification_policies_updated_by",
                ondelete="SET NULL",
            ),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reassessment_state", sa.Text(), nullable=False),
        sa.UniqueConstraint(
            "resource_type",
            "resource_id",
            name="classification_policies_resource_type_resource_id_key",
        ),
        sa.CheckConstraint(
            "classification IN ('L1','L2','L3')", name="ck_classification_policies_0"
        ),
        sa.CheckConstraint(
            "confirmation_state IN ('confirmed','unconfirmed')",
            name="ck_classification_policies_1",
        ),
        sa.CheckConstraint("policy_version >= 1", name="ck_classification_policies_2"),
        sa.CheckConstraint(
            "reassessment_state IN ('ready','pending','failed')",
            name="ck_classification_policies_3",
        ),
        sa.CheckConstraint(
            "(owner_only_read AND classification = 'L3' AND sole_viewer_user_id IS NOT NULL) OR (NOT owner_only_read AND sole_viewer_user_id IS NULL)",
            name="ck_classification_policies_4",
        ),
    )
    op.create_table(
        "classification_source_defaults",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("source_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("scope_type", sa.Text(), nullable=False),
        sa.Column("scope_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("classification_default", sa.Text()),
        sa.Column("policy_version", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name="fk_classification_source_defaults_updated_by",
                ondelete="SET NULL",
            ),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "source_id",
            "scope_type",
            "scope_id",
            name="classification_source_default_source_id_scope_type_scope_id_key",
        ),
        sa.CheckConstraint(
            "scope_type IN ('personal','company','organization')",
            name="ck_classification_source_defaults_0",
        ),
        sa.CheckConstraint(
            "classification_default IS NULL OR classification_default IN ('L1','L2','L3')",
            name="ck_classification_source_defaults_1",
        ),
        sa.CheckConstraint(
            "policy_version >= 1", name="ck_classification_source_defaults_2"
        ),
    )
    op.create_table(
        "classification_requests",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("resource_type", sa.Text(), nullable=False),
        sa.Column("resource_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column(
            "requested_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name="fk_classification_requests_requested_by",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("requested_classification", sa.Text(), nullable=False),
        sa.Column("requested_owner_only_read", sa.Boolean(), nullable=False),
        sa.Column(
            "requested_sole_viewer_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name="fk_classification_requests_requested_sole_viewer_user_id",
                ondelete="SET NULL",
            ),
        ),
        sa.Column("previous_policy", postgresql.JSONB(), nullable=False),
        sa.Column("expected_policy_version", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("decision_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "decided_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name="fk_classification_requests_decided_by",
                ondelete="SET NULL",
            ),
        ),
        sa.Column("decision_reason", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "requested_classification IN ('L1','L2','L3')",
            name="ck_classification_requests_0",
        ),
        sa.CheckConstraint(
            "status IN ('pending','approved','rejected','expired')",
            name="ck_classification_requests_1",
        ),
    )
    op.create_index(
        "ix7_classification_requests_0",
        "classification_requests",
        ["status", "decision_due_at"],
    )
    op.create_index(
        "ix_classification_requests_requested_by",
        "classification_requests",
        ["requested_by"],
    )
    op.create_index(
        "ix_classification_requests_requested_sole_viewer_user_id",
        "classification_requests",
        ["requested_sole_viewer_user_id"],
    )
    op.create_index(
        "ix_classification_requests_decided_by",
        "classification_requests",
        ["decided_by"],
    )
    op.create_table(
        "classification_audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("resource_type", sa.Text(), nullable=False),
        sa.Column("resource_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "users.id",
                name="fk_classification_audit_events_actor_user_id",
                ondelete="SET NULL",
            ),
        ),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey(
                "classification_requests.id",
                name="fk_classification_audit_events_request_id",
                ondelete="SET NULL",
            ),
        ),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("policy_version", sa.BigInteger(), nullable=False),
        sa.Column("before_policy", postgresql.JSONB()),
        sa.Column("after_policy", postgresql.JSONB(), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "policy_version >= 1", name="ck_classification_audit_events_0"
        ),
        sa.CheckConstraint(
            "expires_at >= created_at + interval '180 days'",
            name="ck_classification_audit_events_1",
        ),
    )
    op.create_index(
        "ix7_classification_audit_events_0",
        "classification_audit_events",
        ["expires_at"],
    )
    op.create_index(
        "ix_classification_audit_events_actor_user_id",
        "classification_audit_events",
        ["actor_user_id"],
    )
    op.create_index(
        "ix_classification_audit_events_request_id",
        "classification_audit_events",
        ["request_id"],
    )
    op.create_index(
        "ix_classification_policies_sole_viewer_user_id",
        "classification_policies",
        ["sole_viewer_user_id"],
    )
    op.create_index(
        "ix_classification_policies_updated_by",
        "classification_policies",
        ["updated_by"],
    )
    op.create_index(
        "ix_classification_source_defaults_updated_by",
        "classification_source_defaults",
        ["updated_by"],
    )
    op.execute("""CREATE FUNCTION protect_classification_audit_events() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          IF TG_OP = 'UPDATE' THEN
            IF pg_trigger_depth() > 1
              AND (OLD.actor_user_id IS NOT NULL AND NEW.actor_user_id IS NULL
                OR OLD.request_id IS NOT NULL AND NEW.request_id IS NULL)
              AND (to_jsonb(NEW) - ARRAY['actor_user_id', 'request_id'])
                = (to_jsonb(OLD) - ARRAY['actor_user_id', 'request_id']) THEN
              RETURN NEW;
            END IF;
            RAISE EXCEPTION 'classification audit events are append-only';
          END IF;
          IF OLD.expires_at > clock_timestamp() THEN
            RAISE EXCEPTION 'classification audit event retention has not expired';
          END IF;
          RETURN OLD;
        END $$""")
    op.execute("""CREATE TRIGGER trg_classification_audit_events_append_only
        BEFORE UPDATE OR DELETE ON classification_audit_events
        FOR EACH ROW EXECUTE FUNCTION protect_classification_audit_events()""")


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER trg_classification_audit_events_append_only ON classification_audit_events"
    )
    op.execute("DROP FUNCTION protect_classification_audit_events()")
    op.drop_index(
        "ix7_classification_audit_events_0", table_name="classification_audit_events"
    )
    op.drop_index(
        "ix_classification_audit_events_actor_user_id",
        table_name="classification_audit_events",
    )
    op.drop_index(
        "ix_classification_audit_events_request_id",
        table_name="classification_audit_events",
    )
    op.drop_index(
        "ix_classification_policies_sole_viewer_user_id",
        table_name="classification_policies",
    )
    op.drop_index(
        "ix_classification_policies_updated_by", table_name="classification_policies"
    )
    op.drop_index(
        "ix_classification_source_defaults_updated_by",
        table_name="classification_source_defaults",
    )
    op.drop_index(
        "ix_classification_requests_requested_by", table_name="classification_requests"
    )
    op.drop_index(
        "ix_classification_requests_requested_sole_viewer_user_id",
        table_name="classification_requests",
    )
    op.drop_index(
        "ix_classification_requests_decided_by", table_name="classification_requests"
    )
    op.drop_table("classification_audit_events")
    op.drop_index("ix7_classification_requests_0", table_name="classification_requests")
    op.drop_table("classification_requests")
    op.drop_table("classification_source_defaults")
    op.drop_table("classification_policies")
