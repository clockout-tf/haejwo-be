"""고정 ERD의 관계형 스키마. 생성 도구와 원본은 저장소에 포함한다."""

import json
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

metadata = sa.MetaData()
SPEC = json.loads(Path(__file__).with_name("erd.json").read_text())
TYPES = {
    "uuid": sa.Uuid(as_uuid=False),
    "text": sa.Text(),
    "integer": sa.Integer(),
    "bigint": sa.BigInteger(),
    "boolean": sa.Boolean(),
    "timestamptz": sa.DateTime(timezone=True),
    "jsonb": sa.JSON(none_as_null=True).with_variant(
        JSONB(none_as_null=True), "postgresql"
    ),
}
for name, spec in SPEC.items():
    cols = []
    for key, field in spec["columns"].items():
        args = []
        if fk := field.get("fk"):
            args.append(
                sa.ForeignKey(
                    f"{fk[0]}.{fk[1]}", ondelete=fk[2], name=f"fk_{name}_{key}"
                )
            )
        cols.append(
            sa.Column(
                key,
                TYPES[field["type"]],
                *args,
                primary_key=field["pk"],
                nullable=field["nullable"] and not field["pk"],
                unique=field["unique"],
                **(
                    {"server_default": "unspecified"}
                    if name == "absence_periods" and key == "absence_type"
                    else {"server_default": "1"}
                    if name == "organizations" and key == "revision"
                    else {"server_default": sa.false()}
                    if name == "schedule_occurrences"
                    and key == "template_override_missing"
                    else {}
                ),
            )
        )
    sa.Table(name, metadata, *cols, *(sa.UniqueConstraint(*u) for u in spec["unique"]))
CHECKS = {
    "users": ["(nickname IS NULL) = (nickname_key IS NULL)"],
    "support_tickets": ["status IN ('open','answered')"],
    "support_messages": ["author_kind IN ('user','operator')"],
    "support_email_deliveries": [
        "status IN ('pending','sending','accepted','failed','unknown')"
    ],
    "report_template_assets": [
        "asset_role IN ('markdown','docx')",
        "(object_key IS NULL OR length(object_key) > 0) AND length(filename) > 0 "
        "AND length(media_type) > 0",
        "(asset_role = 'markdown' AND media_type = 'text/markdown') OR "
        "(asset_role = 'docx' AND media_type = "
        "'application/vnd.openxmlformats-officedocument.wordprocessingml.document')",
        "sha256 ~ '^[0-9a-f]{64}$'",
        "size_bytes > 0",
        "object_key IS NULL OR file_ref_id IS NULL",
    ],
    "service_operator_grants": ["revoked_at IS NULL OR revoked_at >= granted_at"],
    "organizations": [
        "revision >= 1",
        "(retired_at IS NULL AND purge_due_at IS NULL) OR "
        "(retired_at IS NOT NULL AND purge_due_at IS NOT NULL)",
    ],
    "team_purge_tasks": [
        "status IN ('pending','running','failed','succeeded')",
        "lease_epoch >= 0 AND attempt_count >= 0",
        "(status = 'running' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL) "
        "OR (status <> 'running' AND lease_owner IS NULL AND lease_until IS NULL)",
        "(status = 'succeeded' AND completed_at IS NOT NULL AND expires_at IS NOT NULL) "
        "OR (status <> 'succeeded' AND completed_at IS NULL AND expires_at IS NULL)",
    ],
    "service_operator_audit_events": [
        "actor_kind IN ('operator','deployment','unauthenticated','user')",
        "outcome IN ('succeeded','denied','failed')",
        "action IN ('teams_read','team_create','team_retire','membership_set',"
        "'usage_read','members_read','user_lookup','team_backup_export','grant','revoke','support_read','support_reply')",
        "target_kind IS NULL OR target_kind IN ('team','user','grant')",
        "(target_kind IS NULL AND target_id IS NULL) OR "
        "(target_kind IS NOT NULL AND target_id IS NOT NULL)",
    ],
    "credential_revocations": [
        "attempt_count BETWEEN 0 AND 3",
        "status IN ('pending','revoked','unconfirmed','not_supported')",
    ],
    "user_settings": [
        "alarm_interval_min BETWEEN 5 AND 120",
        "version_display IN ('numeric','text')",
    ],
    "absence_periods": [
        "start_at < end_at",
        "absence_type IN ('vacation','annual_leave','monthly_leave','half_day',"
        "'unspecified')",
    ],
    "workflow_runs": ["period_start < period_end"],
    "storage_usage": [
        "used_bytes >= 0 AND reserved_bytes >= 0 AND used_bytes + reserved_bytes "
        "<= 2147483648"
    ],
    "upload_reservations": [
        "purpose IN ('input','backup','pc_result')",
        "declared_bytes >= 0",
        "actual_bytes >= 0",
    ],
    "jobs": ["reconcile_count BETWEEN 0 AND 3", "attempt_count BETWEEN 0 AND 3"],
    "job_attempts": ["attempt_no BETWEEN 1 AND 3"],
    "audio_chunks": ["seq >= 0", "duration_ms > 0"],
    "workflow_notification_preferences": ["interval_min BETWEEN 5 AND 120"],
    "backup_preservation_choices": ["choice = 'pdf_only'"],
    "input_items": [
        "status <> 'valid' OR ((document_version_id IS NULL) <> "
        "(transcript_id IS NULL))"
    ],
}
for name, checks in CHECKS.items():
    for i, check in enumerate(checks):
        metadata.tables[name].append_constraint(
            sa.CheckConstraint(check, name=f"ck_{name}_{i}")
        )
# ERD v1.4: nullable warning_kind needs explicit NULL checks (SQL CHECK
# accepts UNKNOWN). Purged minimum rows retain no request kind or warning.
ADDITIONAL_CHECKS = {
    "requests": {
        "warning_kind": "access_state = 'purged' OR ((kind = 'deletion_warning' "
        "AND warning_kind IS NOT NULL AND warning_kind IN ('pdf','recovery')) "
        "OR (kind <> 'deletion_warning' AND warning_kind IS NULL))",
    },
    "evidence_decisions": {
        "mode_outcome": "mode IN ('rule','human') AND outcome IN "
        "('satisfied','unsatisfied','unverified','in_review')",
    },
    "input_items": {
        "identity": "source_kind IS NOT NULL AND "
        "source_kind IN ('direct','drive','pc','recording') AND "
        "status IS NOT NULL AND status IN "
        "('selected','acquiring','valid','failed','excluded') AND "
        "((status = 'excluded' AND excluded_at IS NOT NULL) OR "
        "(status <> 'excluded' AND excluded_at IS NULL)) AND "
        "(status = 'excluded' OR excluded_by IS NULL) AND "
        "(source_kind NOT IN ('drive','pc') OR "
        "(external_id IS NOT NULL AND external_id <> '')) AND "
        "(source_kind <> 'direct' OR "
        "(client_filename IS NOT NULL AND client_filename <> ''))"
    },
}
for name, checks in ADDITIONAL_CHECKS.items():
    for label, condition in checks.items():
        metadata.tables[name].append_constraint(
            sa.CheckConstraint(condition, name=f"ck_gate_a_{name}_{label}")
        )

# ERD v1.4: unknown usage must retain a reservation, and a live input
# reservation needs both parent references. Terminal history permits SET NULL.
VALUE_CHECKS = {
    "job_attempts": {
        **{
            field: f"{field} >= 0"
            for field in (
                "input_token_estimate",
                "output_token_limit",
                "actual_input_tokens",
                "actual_output_tokens",
                "reserved_cost_microusd",
                "actual_cost_microusd",
            )
        },
        "usage_state": "usage_state IN ('reserved','confirmed','unknown',"
        "'not_started')",
        "reservation": "usage_state NOT IN ('reserved','unknown','confirmed') OR "
        "(input_token_estimate IS NOT NULL AND output_token_limit IS NOT NULL "
        "AND reserved_cost_microusd IS NOT NULL AND pricing_snapshot IS NOT NULL)",
        "confirmed": "usage_state <> 'confirmed' OR (actual_input_tokens IS NOT NULL "
        "AND actual_output_tokens IS NOT NULL AND actual_cost_microusd IS NOT NULL)",
    },
    "upload_reservations": {
        "status": "status IN ('reserved','staged','committed','released','expired')",
        "input_refs": "purpose <> 'input' OR status NOT IN ('reserved','staged') "
        "OR (run_id IS NOT NULL AND input_id IS NOT NULL)",
        "staged": "status <> 'staged' OR (actual_bytes IS NOT NULL AND "
        "sha256 IS NOT NULL AND staged_object_key IS NOT NULL)",
    },
}
for name, checks in VALUE_CHECKS.items():
    for label, condition in checks.items():
        metadata.tables[name].append_constraint(
            sa.CheckConstraint(condition, name=f"ck8_{name}_{label}")
        )

for name, table in metadata.tables.items():
    if "expires_at" in table.c:
        sa.Index(f"ix_{name}_expires_at", table.c.expires_at)
    first_primary_column = next(iter(table.primary_key.columns), None)
    for col in table.c:
        if col.foreign_keys and col is not first_primary_column:
            sa.Index(f"ix_{name}_{col.name}", col)

report_templates = metadata.tables["report_templates"]
template_assets = metadata.tables["report_template_assets"]
sa.Index(
    "uq_report_template_assets_object_key",
    template_assets.c.object_key,
    unique=True,
    postgresql_where=template_assets.c.object_key.is_not(None),
)
users = metadata.tables["users"]
sa.Index(
    "uq_users_active_nickname_key",
    users.c.nickname_key,
    unique=True,
    postgresql_where=sa.and_(
        users.c.status.in_(["active", "withdrawing"]), users.c.nickname_key.is_not(None)
    ),
    sqlite_where=sa.and_(
        users.c.status.in_(["active", "withdrawing"]), users.c.nickname_key.is_not(None)
    ),
)
sa.Index(
    "uq_report_templates_public_version",
    report_templates.c.template_key,
    report_templates.c.version,
    unique=True,
    postgresql_where=report_templates.c.owner_id.is_(None),
    sqlite_where=report_templates.c.owner_id.is_(None),
)
sa.Index(
    "uq_report_templates_owner_version",
    report_templates.c.owner_id,
    report_templates.c.template_key,
    report_templates.c.version,
    unique=True,
    postgresql_where=report_templates.c.owner_id.is_not(None),
    sqlite_where=report_templates.c.owner_id.is_not(None),
)

# ERD v1.4 §10: 최소 관계 행과 정상 행의 필수 컬럼을 구분한다.
MINIMUM_FIELDS = {"id", "created_at", "expires_at", "access_state"}
ACTIVE_REQUIRED = {
    "support_tickets": "owner_id type status updated_at",
    "workflows": "owner_id start_key",
    "workflow_runs": (
        "workflow_id owner_id kind status settings_snapshot period_start "
        "period_end state_version"
    ),
    "jobs": (
        "owner_id kind target_id effect_key status attempt_count recovery_round "
        "lease_epoch input_ref reconcile_count"
    ),
    "documents": "owner_id title tracked",
    "recordings": (
        "run_id owner_id mode codec container status duration_ms missing_ranges"
    ),
    "reports": "workflow_id owner_id known_max_version state_version",
    "report_revisions": (
        "owner_id workflow_id report_id version_no title body source_refs "
        "delivery_config"
    ),
    "report_outputs": (
        "revision_id audience_key config_digest output_format author_name"
    ),
    "review_requests": (
        "revision_id workflow_id status assigned_at requested_at config_digest"
    ),
    "approvals": "review_request_id revision_id approved_at snapshot snapshot_sha256",
    "delivery_messages": "approval_id audience_key message_key status",
    "delivery_recipients": "message_id email address_kind audience_key delivery_roles",
    "storage_tasks": "approval_id status destination_key",
    "evidence_tasks": (
        "approval_id action_key conditions status revision_id "
        "activated_by_message_id activated_at"
    ),
    "requests": "target_user_id kind subject_id request_key status",
    "confirmation_records": "request_id user_id classification",
    "deletion_tasks": "owner_id reason scope status",
}
for name, required in ACTIVE_REQUIRED.items():
    table = metadata.tables[name]
    cleared = sa.and_(
        *(column.is_(None) for column in table.c if column.name not in MINIMUM_FIELDS)
    )
    present = sa.and_(*(table.c[column].is_not(None) for column in required.split()))
    table.append_constraint(
        sa.CheckConstraint(
            sa.or_(table.c.access_state != "purged", cleared),
            name=f"ck7_{name}_minimum",
        )
    )
    table.append_constraint(
        sa.CheckConstraint(
            sa.or_(table.c.access_state != "active", present),
            name=f"ck7_{name}_required",
        )
    )

COMPOSITE_INDEXES = {
    "team_purge_tasks": (
        ("status", "purge_due_at"),
        ("status", "lease_until"),
        ("expires_at",),
    ),
    "service_operator_audit_events": (
        ("created_at", "id"),
        ("expires_at",),
        ("actor_id", "created_at"),
        ("target_kind", "target_id"),
    ),
    "credential_revocations": (
        ("principal_digest", "status"),
        ("status", "next_attempt_at"),
        ("deletion_id",),
    ),
    "jobs": (
        ("status", "next_dispatch_at", "next_attempt_at"),
        ("status", "lease_until"),
        ("status", "next_reconcile_at"),
    ),
    "job_attempts": (("job_id", "recovery_round", "attempt_no"),),
    "sessions": (("user_id", "expires_at", "last_activity_at"),),
    "schedule_occurrences": (("status", "scheduled_at", "registration_order"),),
    "review_requests": (("reviewer_id", "status"),),
    "requests": (("target_user_id", "status", "next_notify_at"),),
    "file_refs": (("blob_id", "access_state", "expires_at"),),
    "report_revisions": (("report_id", "version_no"),),
}
for name, table in metadata.tables.items():
    indexes = list(COMPOSITE_INDEXES.get(name, ()))
    if {"expires_at", "access_state"} <= set(table.c.keys()):
        indexes.append(("expires_at", "access_state"))
    for number, columns in enumerate(indexes):
        sa.Index(f"ix7_{name}_{number}", *(table.c[col] for col in columns))

for name, column, states in (
    ("edit_sessions", "report_id", ("editing", "awaiting_choice", "waiting_slot")),
    ("review_requests", "workflow_id", ("pending",)),
):
    table = metadata.tables[name]
    condition = table.c.status.in_(states)
    if "access_state" in table.c:
        condition = sa.and_(condition, table.c.access_state == "active")
    sa.Index(
        f"uq7_{name}_open",
        table.c[column],
        unique=True,
        postgresql_where=condition,
        sqlite_where=condition,
    )
