"""Persist primary owner metadata, scheduled context and editor fences."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.scope_metadata import (
    PRIMARY_SCOPE_CHECKS,
    schedule_fields,
    template_fields,
)

revision = "0037_poc_primary_scope"
down_revision = "0036_poc_inherited_ownership"
branch_labels = None
depends_on = None

FIELDS = {
    "report_templates": (
        "owner_kind",
        "definition_format",
        "catalog_visibility",
        "definition_digest",
        "source_template_id",
        "source_definition_digest",
    ),
    "schedules": ("work_context", "completion_policy", "scope_values"),
    "edit_sessions": ("assignment_epoch", "authz_revision"),
    "backup_checks": ("owner_kind", "owner_company_id"),
    "backup_preservation_choices": ("owner_kind", "owner_company_id"),
    "deletion_tasks": ("owner_kind", "owner_company_id"),
}
_BACKUP_RECORDS = ("backup_checks", "backup_preservation_choices")


def _add_fields(connection, metadata: sa.MetaData, name: str) -> dict:
    columns = {item["name"]: item for item in sa.inspect(connection).get_columns(name)}
    for key in FIELDS[name]:
        if key in columns:
            continue
        column = metadata.tables[name].c[key]
        op.add_column(name, sa.Column(key, column.type, nullable=True))
        for fk in column.foreign_keys:
            op.create_foreign_key(
                fk.name,
                name,
                fk.column.table.name,
                [key],
                [fk.column.name],
                ondelete=fk.ondelete,
            )
            op.create_index(f"ix_{name}_{key}", name, [key])
    return columns


def _backfill_template_and_schedule(connection, metadata: sa.MetaData) -> None:
    templates = metadata.tables["report_templates"]
    for row in connection.execute(
        sa.select(
            templates.c.id,
            templates.c.owner_id,
            templates.c.owner_company_id,
            templates.c.schema,
        )
    ).mappings():
        kind = (
            "company"
            if row["owner_company_id"]
            else "user"
            if row["owner_id"]
            else "public"
        )
        connection.execute(
            templates.update()
            .where(templates.c.id == row["id"])
            .values(
                owner_kind=kind,
                **template_fields(row["schema"]),
            )
        )
    connection.exec_driver_sql("""
        UPDATE report_templates target SET source_template_id = source.id
        FROM template_registration_drafts draft
        JOIN report_templates source ON source.id = draft.previous_template_id
        WHERE draft.active_template_id = target.id AND target.source_template_id IS NULL
          AND source.owner_id IS NOT DISTINCT FROM target.owner_id
          AND source.owner_company_id IS NOT DISTINCT FROM target.owner_company_id
    """)
    schedules = metadata.tables["schedules"]
    for row in connection.execute(
        sa.select(
            schedules.c.id,
            schedules.c.owner_company_id,
            schedules.c.settings_ref,
        )
    ).mappings():
        connection.execute(
            schedules.update()
            .where(schedules.c.id == row["id"])
            .values(
                **schedule_fields(row["settings_ref"], row["owner_company_id"]),
            )
        )


def upgrade() -> None:
    from app.platform.database.schema import metadata

    connection = op.get_bind()
    previous_columns = {
        name: _add_fields(connection, metadata, name) for name in FIELDS
    }
    _backfill_template_and_schedule(connection, metadata)
    for name in (*_BACKUP_RECORDS, "deletion_tasks"):
        connection.exec_driver_sql(f"""
            UPDATE {name} SET owner_kind = 'user'
            WHERE owner_kind IS NULL AND owner_id IS NOT NULL AND access_state <> 'purged'
        """)
        if (
            name in _BACKUP_RECORDS
            and not previous_columns[name]["owner_id"]["nullable"]
        ):
            op.alter_column(name, "owner_id", nullable=True)
    connection.exec_driver_sql("""
        UPDATE edit_sessions edit SET assignment_epoch = run.assignment_epoch, authz_revision = company.authz_revision
        FROM workflow_runs run
        JOIN companies company ON company.id = run.owner_company_id AND company.status = 'active'
        JOIN company_memberships member ON member.company_id = company.id
            AND member.user_id = run.assignee_user_id AND member.active
        JOIN reports report ON report.workflow_id = run.workflow_id AND report.owner_company_id = company.id
        WHERE edit.report_id = report.id AND edit.run_id = run.id AND edit.user_id = run.assignee_user_id
          AND edit.base_revision_id = report.latest_revision_id AND edit.assignment_epoch IS NULL
          AND edit.status IN ('editing','awaiting_choice','waiting_slot') AND edit.expires_at > CURRENT_TIMESTAMP
    """)
    op.drop_constraint("ck7_deletion_tasks_required", "deletion_tasks", type_="check")
    op.create_check_constraint(
        "ck7_deletion_tasks_required",
        "deletion_tasks",
        "access_state <> 'active' OR (reason IS NOT NULL AND scope IS NOT NULL AND status IS NOT NULL)",
    )
    inspector = sa.inspect(connection)
    for name, names in FIELDS.items():
        for key in names:
            column = metadata.tables[name].c[key]
            if key not in previous_columns[name] and not column.nullable:
                op.alter_column(
                    name,
                    key,
                    nullable=False,
                    server_default=column.server_default.arg
                    if column.server_default
                    else None,
                )
        check = f"ck_{name}_scope_metadata"
        if check not in {
            item["name"] for item in inspector.get_check_constraints(name)
        }:
            op.create_check_constraint(check, name, PRIMARY_SCOPE_CHECKS[name])


def downgrade() -> None:
    raise RuntimeError("회사 소유 메타데이터 적용 전 저장한 복제본으로 복원하세요.")
