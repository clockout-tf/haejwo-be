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
        columns = {col["name"] for col in sa.inspect(connection).get_columns(name)}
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
        table = metadata.tables[name]
        connection.execute(
            table.update()
            .where(table.c.owner_id.is_not(None), table.c.owner_kind.is_(None))
            .values(owner_kind="user")
        )
        checks = {
            check.name: str(
                check.sqltext.compile(
                    dialect=connection.dialect, compile_kwargs={"literal_binds": True}
                )
            )
            for check in table.constraints
            if isinstance(check, sa.CheckConstraint)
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
