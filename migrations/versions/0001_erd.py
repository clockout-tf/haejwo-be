"""ERD v1.4 초기 스키마."""

from alembic import op

from app.platform.database.schema import metadata

revision = "0001_erd"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    metadata.drop_all(bind=op.get_bind())
