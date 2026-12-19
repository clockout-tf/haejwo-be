"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "settings",
    frozenset(
        {
            "absence_periods",
            "channel_destinations",
            "company_pc_input_source_designations",
            "devices",
            "report_templates",
            "template_registration_drafts",
            "report_template_assets",
            "settings_change_records",
            "sources",
            "user_settings",
        }
    ),
)
