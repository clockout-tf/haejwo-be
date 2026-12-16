"""Allow company-owned workflows and runs without a user owner."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.platform.database.schema import metadata

revision = "0022_poc_company_work"
down_revision = "0021_poc_completion_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    for name in ("workflows", "workflow_runs"):
        column_names = [
            column["name"] for column in sa.inspect(connection).get_columns(name)
        ]
        columns = set(column_names)
        fields = {
            "owner_kind": (sa.Text(), None, None),
            "owner_company_id": (sa.Uuid(as_uuid=False), "companies", "RESTRICT"),
            "assignee_user_id": (sa.Uuid(as_uuid=False), "users", "SET NULL"),
        }
        if name == "workflows":
            fields["work_context"] = (JSONB(), None, None)
            fields["created_by"] = (sa.Uuid(as_uuid=False), "users", "SET NULL")
        else:
            fields["assignment_epoch"] = (sa.BigInteger(), None, None)
        for field, (kind, parent, action) in fields.items():
            if field in columns:
                continue
            op.add_column(name, sa.Column(field, kind, nullable=True))
            if parent:
                op.create_foreign_key(
                    f"fk_{name}_{field}", name, parent, [field], ["id"], ondelete=action
                )
                op.create_index(f"ix_{name}_{field}", name, [field])
        column_names = [
            column["name"] for column in sa.inspect(connection).get_columns(name)
        ]
        columns = set(column_names)
        table = metadata.tables[name]
        connection.execute(
            table.update()
            .where(table.c.owner_id.is_not(None), table.c.owner_kind.is_(None))
            .values(owner_kind="user")
        )

        cleared = sa.and_(
            *(
                table.c[column].is_(None)
                for column in table.c.keys()
                if column in columns
                and column not in {"id", "created_at", "expires_at", "access_state"}
            )
        )
        required_fields = (
            ("start_key",)
            if name == "workflows"
            else (
                "workflow_id",
                "kind",
                "status",
                "settings_snapshot",
                "period_start",
                "period_end",
                "state_version",
            )
        )
        required = sa.and_(
            *(table.c[column].is_not(None) for column in required_fields)
        )
        checks = {
            f"ck7_{name}_required": str(
                sa.or_(table.c.access_state != "active", required).compile(
                    dialect=connection.dialect,
                    compile_kwargs={"literal_binds": True},
                )
            ),
            f"ck7_{name}_minimum": str(
                sa.or_(table.c.access_state != "purged", cleared).compile(
                    dialect=connection.dialect,
                    compile_kwargs={"literal_binds": True},
                )
            ),
            f"ck_{name}_owner_scope": (
                "access_state <> 'active' OR "
                "((owner_id IS NOT NULL AND owner_company_id IS NULL AND "
                "(owner_kind IS NULL OR owner_kind = 'user')) OR "
                "(owner_id IS NULL AND owner_company_id IS NOT NULL "
                "AND owner_kind IS NOT NULL AND owner_kind = 'company'))"
            ),
        }
        present = {
            check["name"]
            for check in sa.inspect(connection).get_check_constraints(name)
        }
        for key in (
            f"ck7_{name}_required",
            f"ck7_{name}_minimum",
            f"ck_{name}_owner_scope",
        ):
            if key in present:
                op.drop_constraint(key, name, type_="check")
            op.create_check_constraint(key, name, checks[key])


def downgrade() -> None:
    raise RuntimeError("회사 업무를 생성하기 전 복제본으로 복원하세요.")
