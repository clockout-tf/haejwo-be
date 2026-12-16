"""Merge the support ticket and resume check migration heads."""

revision = "0043_merge_0042_heads"
down_revision = ("0042_resume_minimum_check", "0042_support_ticket_checks")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
