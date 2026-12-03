"""Add owner-chosen nicknames without altering existing identities."""

import sqlalchemy as sa
from alembic import op

revision = "0015_user_nicknames"
down_revision = "0014_report_template_ownership"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {item["name"] for item in inspector.get_columns("users")}
    if "nickname" not in columns:
        op.add_column("users", sa.Column("nickname", sa.Text(), nullable=True))
    if "nickname_key" not in columns:
        op.add_column("users", sa.Column("nickname_key", sa.Text(), nullable=True))
    inspector = sa.inspect(bind)
    checks = {item["name"] for item in inspector.get_check_constraints("users")}
    if "ck_users_0" not in checks:
        op.create_check_constraint(
            "ck_users_0", "users", "(nickname IS NULL) = (nickname_key IS NULL)"
        )
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("users")}
    if "uq_users_active_nickname_key" not in indexes:
        op.create_index(
            "uq_users_active_nickname_key",
            "users",
            ["nickname_key"],
            unique=True,
            postgresql_where=sa.text(
                "status IN ('active', 'withdrawing') AND nickname_key IS NOT NULL"
            ),
        )


def downgrade() -> None:
    raise RuntimeError("닉네임 데이터 이관은 자동으로 되돌릴 수 없습니다.")
