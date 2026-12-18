"""Persist child ownership from immutable parent relations in PostgreSQL."""

from typing import NamedTuple

from sqlalchemy.engine import Connection


class Parent(NamedTuple):
    table: str
    link: str
    copied_scope: bool = False
    personal_fallback: str = ""


PARENTS = {
    "report_outputs": Parent("report_revisions", "revision_id"),
    "report_checks": Parent("report_revisions", "revision_id"),
    "review_assignments": Parent("workflows", "workflow_id"),
    "review_requests": Parent("report_revisions", "revision_id"),
    "review_request_outputs": Parent("review_requests", "review_request_id", True),
    "approvals": Parent("report_revisions", "revision_id"),
    "approval_files": Parent("approvals", "approval_id", True),
    "delivery_messages": Parent("approvals", "approval_id", True),
    "delivery_recipients": Parent("delivery_messages", "message_id", True),
    "receipts": Parent("delivery_recipients", "recipient_id", True),
    "storage_tasks": Parent("approvals", "approval_id", True),
    "storage_items": Parent("storage_tasks", "storage_task_id", True),
    "evidence_tasks": Parent("approvals", "approval_id", True),
    "evidence_submissions": Parent("evidence_tasks", "task_id", True),
    "evidence_decisions": Parent("evidence_tasks", "task_id", True),
    "requests": Parent("workflows", "workflow_id", personal_fallback="target_user_id"),
    "notification_deliveries": Parent("requests", "request_id", True),
    "confirmation_records": Parent("requests", "request_id", True, "user_id"),
    "confirmation_corrections": Parent("confirmation_records", "confirmation_id", True),
    "schedule_occurrences": Parent("schedules", "schedule_id"),
}

# These tables were added after migration 0036 captured its owned-child list.
# Keep them separate so replaying that historical migration cannot inspect a
# table that did not exist yet.
LATE_PARENTS = {
    "report_warning_acknowledgements": Parent(
        "review_requests", "review_request_id", copied_scope=True
    ),
}
OWNED_CHILDREN = PARENTS | LATE_PARENTS

OWNERSHIP_COLUMNS = ("ownership_kind", "ownership_user_id", "ownership_company_id")
OWNERSHIP_CHECK = """
CASE
    WHEN access_state = 'purged' OR ownership_kind IS NULL THEN
        ownership_kind IS NULL AND ownership_user_id IS NULL AND ownership_company_id IS NULL
    WHEN ownership_kind = 'user' THEN ownership_user_id IS NOT NULL AND ownership_company_id IS NULL
    WHEN ownership_kind = 'company' THEN ownership_user_id IS NULL AND ownership_company_id IS NOT NULL
    ELSE FALSE
END
"""

_FUNCTION = """
CREATE OR REPLACE FUNCTION inherit_haejwo_owner() RETURNS trigger LANGUAGE plpgsql AS $scope$
DECLARE
    parent_id uuid;
    user_id uuid;
    company_id uuid;
    scope_kind text;
BEGIN
    IF NEW.access_state = 'purged' THEN
        NEW.ownership_kind := NULL;
        NEW.ownership_user_id := NULL;
        NEW.ownership_company_id := NULL;
        RETURN NEW;
    END IF;

    parent_id := (to_jsonb(NEW)->>TG_ARGV[1])::uuid;
    IF parent_id IS NOT NULL THEN
        EXECUTE format('SELECT %I, %I FROM %I.%I WHERE id = $1',
            TG_ARGV[2], TG_ARGV[3], TG_TABLE_SCHEMA, TG_ARGV[0])
        INTO user_id, company_id USING parent_id;
    ELSIF TG_ARGV[4] <> '' THEN
        user_id := (to_jsonb(NEW)->>TG_ARGV[4])::uuid;
    END IF;
    scope_kind := CASE WHEN company_id IS NOT NULL THEN 'company'
                       WHEN user_id IS NOT NULL THEN 'user' END;

    IF TG_OP = 'UPDATE' AND OLD.ownership_kind IS NOT NULL THEN
        IF ROW(NEW.ownership_kind, NEW.ownership_user_id, NEW.ownership_company_id)
           IS DISTINCT FROM ROW(OLD.ownership_kind, OLD.ownership_user_id, OLD.ownership_company_id)
           OR (scope_kind IS NOT NULL AND ROW(scope_kind, user_id, company_id)
               IS DISTINCT FROM ROW(OLD.ownership_kind, OLD.ownership_user_id, OLD.ownership_company_id)) THEN
            RAISE EXCEPTION 'Ownership does not match its recorded scope' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;

    IF (NEW.ownership_kind IS NOT NULL AND NEW.ownership_kind IS DISTINCT FROM scope_kind)
       OR (NEW.ownership_user_id IS NOT NULL AND NEW.ownership_user_id IS DISTINCT FROM user_id)
       OR (NEW.ownership_company_id IS NOT NULL AND NEW.ownership_company_id IS DISTINCT FROM company_id) THEN
        RAISE EXCEPTION 'Ownership does not match its parent' USING ERRCODE = '23514';
    END IF;
    NEW.ownership_kind := scope_kind;
    NEW.ownership_user_id := user_id;
    NEW.ownership_company_id := company_id;
    RETURN NEW;
END;
$scope$;
"""


def install_ownership_triggers(connection: Connection, tables: set[str]) -> None:
    if connection.dialect.name != "postgresql" or not tables & OWNED_CHILDREN.keys():
        return
    sql = [_FUNCTION]
    for table, parent in OWNED_CHILDREN.items():
        if table not in tables:
            continue
        columns = (
            ("ownership_user_id", "ownership_company_id")
            if parent.copied_scope
            else ("owner_id", "owner_company_id")
        )
        arguments = ",".join(
            f"'{value}'"
            for value in (parent.table, parent.link, *columns, parent.personal_fallback)
        )
        updated = ", ".join(
            (
                "access_state",
                parent.link,
                *OWNERSHIP_COLUMNS,
                *((parent.personal_fallback,) if parent.personal_fallback else ()),
            )
        )
        sql.append(f"""
            CREATE OR REPLACE TRIGGER inherit_ownership
            BEFORE INSERT OR UPDATE OF {updated} ON {table} FOR EACH ROW
            EXECUTE FUNCTION inherit_haejwo_owner({arguments});
        """)
    connection.exec_driver_sql(
        "\n".join(sql), execution_options={"no_parameters": True}
    )
