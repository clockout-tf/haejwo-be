"""Keep Google names separate from user-selected, normalized nicknames."""

import sqlalchemy as sa
from alembic import op

revision = "0015_reviewer_nickname"
down_revision = "0014_report_template_ownership"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("users")}
    for name in ("nickname", "nickname_key"):
        if name not in columns:
            op.add_column("users", sa.Column(name, sa.Text(), nullable=True))
    if "uq_users_active_nickname" not in {
        index["name"] for index in inspector.get_indexes("users")
    }:
        op.create_index(
            "uq_users_active_nickname",
            "users",
            ["nickname_key"],
            unique=True,
            postgresql_where=sa.text("status = 'active' AND nickname_key IS NOT NULL"),
        )
    if "ck_users_nickname_pair" not in {
        check["name"] for check in inspector.get_check_constraints("users")
    }:
        op.create_check_constraint(
            "ck_users_nickname_pair",
            "users",
            "(nickname IS NULL) = (nickname_key IS NULL)",
        )


def downgrade() -> None:
    raise RuntimeError("사용자가 등록한 닉네임을 자동 삭제하지 않습니다.")
