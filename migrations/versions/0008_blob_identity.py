"""ERD physical blob identity; refuse ambiguous preexisting rows."""

import sqlalchemy as sa
from alembic import context, op

revision = "0008_blob_identity"
down_revision = "0007_value_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_context().dialect.name
    if dialect == "postgresql":
        # 0001 builds current metadata on fresh installs; upgrade old schemas
        # only if the exact two-column unique constraint is absent.
        op.execute(
            sa.text("""
        DO $$ BEGIN
          IF NOT EXISTS (
            SELECT 1 FROM pg_constraint c
            WHERE c.conrelid = 'file_blobs'::regclass AND c.contype = 'u'
              AND c.conkey = ARRAY[
                (SELECT attnum FROM pg_attribute WHERE attrelid=c.conrelid
                AND attname='sha256'),
                (SELECT attnum FROM pg_attribute WHERE attrelid=c.conrelid
                AND attname='size_bytes')
              ]::smallint[]
          ) THEN
            ALTER TABLE file_blobs ADD CONSTRAINT uq_file_blobs_digest_size
            UNIQUE (sha256,size_bytes);
          END IF;
        END $$
        """)
        )
    elif dialect == "sqlite" and not context.is_offline_mode():
        known = {
            tuple(c["column_names"])
            for c in sa.inspect(op.get_bind()).get_unique_constraints("file_blobs")
        }
        if ("sha256", "size_bytes") not in known:
            raise RuntimeError(
                "기존 SQLite 파일은 자동 재구축하지 않습니다. 신규 격리 DB를 사용하세요."
            )
    else:
        raise RuntimeError("Unsupported migration dialect")


def downgrade() -> None:
    raise RuntimeError("Blob identity constraint is forward-only.")
