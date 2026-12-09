"""Index workflow references in per-user notification preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0019_workflow_preference_index"
down_revision = "0018_pending_template_choice"
branch_labels = None
depends_on = None


def upgrade() -> None:
    indexes = {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_indexes(
            "workflow_notification_preferences"
        )
    }
    if "ix_workflow_notification_preferences_workflow_id" not in indexes:
        op.create_index(
            "ix_workflow_notification_preferences_workflow_id",
            "workflow_notification_preferences",
            ["workflow_id"],
        )


def downgrade() -> None:
    op.drop_index(
        "ix_workflow_notification_preferences_workflow_id",
        table_name="workflow_notification_preferences",
    )
