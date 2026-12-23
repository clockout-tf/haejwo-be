from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import lru_cache
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.contracts import SCHEMAS, dto, page, validate_recipients
from app.core.exceptions import AppError, require
from app.core.template_payload import public_template_schema as public_template_schema
from app.modules.auth import (
    active_member_user_ids,
    active_user_by_id,
    admin,
    authorize_company,
    company_workflow_scopes,
    integration,
    owned_integration,
    require_reviewer,
)
from app.modules.settings.template_assets import (
    has_personal_template_originals,
    new_template_allowed,
    template_in_scope,
)
from app.modules.settings.template_assets import template_by_id as template_by_id
from app.platform.database.store import UnitOfWork

if TYPE_CHECKING:
    from app.bootstrap import Runtime

DEFAULTS = {
    "recipients": [],
    "input_source_ids": [],
    "output_source_ids": [],
    "input_modes": ["direct"],
}


def record_schedule_version(
    u: UnitOfWork, owner_id: str, schedule_id: str, version: int, config: dict
) -> None:
    if not any(
        r["change_summary"].get("schedule_version") == version
        for r in u.rows(
            "settings_change_records",
            user_id=owner_id,
            affected_id=schedule_id,
            kind="schedule_version",
        )
    ):
        u.add(
            "settings_change_records",
            user_id=owner_id,
            changed_by=owner_id,
            affected_id=schedule_id,
            kind="schedule_version",
            change_summary={"schedule_version": version, "config": config},
        )


def _change_settings(
    u: UnitOfWork, actor: str, current: dict, **values: object
) -> None:
    u.change(
        "user_settings",
        {"user_id": actor},
        settings_version=current["settings_version"] + 1,
        **values,
    )


def remember_deletion_scope(u: UnitOfWork, actor: str, scope: str) -> None:
    row = u.one("user_settings", user_id=actor)
    _change_settings(u, actor, row, deletion_default=scope)


def schedule_defaults_for_version(
    u: UnitOfWork, user_id: str, schedule_id: str, version: int
) -> dict | None:
    """예약 버전에 저장된 당시 입력 설정을 반환한다."""
    histories = u.rows(
        "settings_change_records",
        user_id=user_id,
        affected_id=schedule_id,
        kind="schedule_version",
    )
    match = next(
        (
            row
            for row in histories
            if row["change_summary"].get("schedule_version") == version
        ),
        None,
    )
    return match["change_summary"]["config"]["defaults"] if match else None


def disable_integration_channels(u: UnitOfWork, integration_id: str) -> None:
    for channel in u.rows("channel_destinations", integration_id=integration_id):
        u.change("channel_destinations", {"id": channel["id"]}, enabled=False)


def disconnect_source(u: UnitOfWork, source_id: str, actor: str) -> None:
    u.owner("sources", source_id, actor, "user_id")
    u.change("sources", {"id": source_id}, status="disconnected")


def owned_source(u: UnitOfWork, actor: str, source_id: str) -> dict:
    """사용자가 소유한 자료 출처를 반환한다."""
    return u.owner("sources", source_id, actor, "user_id")


def source_for_user(u: UnitOfWork, actor: str, source_id: str) -> dict | None:
    """사용자 소유 자료 출처를 선택적으로 조회한다."""
    return u.one("sources", id=source_id, user_id=actor)


def is_pc_source(u: UnitOfWork, source_id: str) -> bool:
    """대조 명령의 분기에 필요한 PC 출처 여부를 반환한다."""
    return u.one("sources", id=source_id, kind="pc") is not None


def device_for_user(u: UnitOfWork, actor: str, device_id: str) -> dict | None:
    """사용자 소유 PC 기기를 선택적으로 조회한다."""
    return u.one("devices", id=device_id, user_id=actor)


def user_source_ids(
    u: UnitOfWork, actor: str, integration_id: str | None = None
) -> list[str]:
    """사용자 자료 출처 ID를 반환하며 연동 기준으로 좁힐 수 있다."""
    filters = {"user_id": actor}
    if integration_id:
        filters["integration_id"] = integration_id
    return [row["id"] for row in u.rows("sources", **filters)]


def sources_for_user(
    u: UnitOfWork,
    actor: str,
    *,
    integration_id: str | None = None,
    status: str | None = None,
) -> list[dict]:
    """사용자 소유 출처 목록을 연동·상태 조건으로 조회한다."""
    filters = {"user_id": actor}
    if integration_id is not None:
        filters["integration_id"] = integration_id
    if status is not None:
        filters["status"] = status
    return u.rows("sources", **filters)


def absences_for_user(u: UnitOfWork, user_id: str) -> list[dict]:
    return u.rows("absence_periods", user_id=user_id)


def exclusion_changes_for_user(u: UnitOfWork, user_id: str) -> list[dict]:
    return u.rows("settings_change_records", user_id=user_id, kind="alert_exclusion")


def enabled_channel_destinations(u: UnitOfWork, user_id: str) -> list[dict]:
    return u.rows("channel_destinations", user_id=user_id, enabled=True)


def enabled_channel_destination(
    u: UnitOfWork, user_id: str, destination_id: str
) -> dict | None:
    return u.one(
        "channel_destinations",
        id=destination_id,
        user_id=user_id,
        enabled=True,
    )


def expire_absences(u: UnitOfWork) -> None:
    from datetime import timedelta

    for absence in u.rows("absence_periods", live=False):
        if absence["end_at"] + timedelta(days=90) <= u.timestamp:
            u.remove("absence_periods", id=absence["id"])


def initialize(u: UnitOfWork, actor: str) -> dict:
    return u.add(
        "user_settings",
        user_id=actor,
        settings_version=1,
        timezone="Asia/Seoul",
        defaults=DEFAULTS,
        alarm_interval_min=30,
        sound_enabled=True,
        all_alerts_excluded=False,
        deletion_default="ask",
        version_display="numeric",
        guide_progress={"step": 1, "completed": False, "skipped": False},
    )


def settings(u: UnitOfWork, actor: str) -> dict:
    return u.one("user_settings", user_id=actor) or initialize(u, actor)


def tz(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError, ValueError:
        raise AppError("VALIDATION_ERROR", 422, "IANA 시간대를 확인하세요.") from None


def time_value(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def template_if_enabled(
    u: UnitOfWork,
    template_id: str,
    owner_id: str,
    *,
    company_id: str | None = None,
    enforce_catalog: bool = True,
    require_latest_public_version: bool = False,
) -> dict | None:
    """사용자가 선택할 수 있는 활성 공용 또는 본인 양식을 반환한다."""
    template = u.one("report_templates", id=template_id, enabled=True)
    if (
        template
        and template_in_scope(template, owner_id, company_id)
        and new_template_allowed(template, enforce_catalog=enforce_catalog)
        and (
            not require_latest_public_version
            or template["owner_id"] is not None
            or template["owner_company_id"] is not None
            or _is_latest_public_template_version(u, template)
        )
        and (
            (template["owner_id"] is None and template["owner_company_id"] is None)
            or has_personal_template_originals(u, template)
        )
    ):
        return template
    return None


def _is_latest_public_template_version(u: UnitOfWork, template: dict) -> bool:
    versions = u.rows(
        "report_templates",
        template_key=template["template_key"],
        owner_id=None,
        owner_company_id=None,
    )
    return bool(versions) and template["version"] == max(
        row["version"] for row in versions
    )


def _template_response(row: dict) -> dict:
    public_schema = public_template_schema(row["schema"])
    if public_schema.get("definition_format") == "flow_v2":
        from app.core.contracts import digest

        calculation_plan = public_schema.get("calculation_plan")
        input_roles = (
            calculation_plan.get("input_roles")
            if isinstance(calculation_plan, dict)
            else None
        ) or public_schema.get("input_roles", [])
        if not isinstance(input_roles, list):
            input_roles = []
        calculation_mode = (
            calculation_plan.get("mode") if isinstance(calculation_plan, dict) else None
        )
        if (
            calculation_mode
            not in SCHEMAS["Template"]["properties"]["calculation_mode"]["enum"]
        ):
            calculation_mode = None

        definition_digest = digest(public_schema)
        editor_definition = {
            key: public_schema[key]
            for key in ("authored_schema", "fields", "document_spec", "scope_schema")
        }
        return dto(
            "Template",
            row,
            definition_format="flow_v2",
            calculation_mode=calculation_mode,
            catalog_visibility=public_schema["catalog_visibility"],
            owner=public_schema["owner"],
            title=public_schema["title"],
            schema={},
            input_roles=input_roles,
            definition_digest=definition_digest,
            editor_definition={
                **editor_definition,
                "definition_digest": definition_digest,
            },
        )
    return dto(
        "Template",
        {key: row[key] for key in ("id", "template_key", "version")},
        schema=public_schema,
        title=public_schema.get("title", row["template_key"]),
        input_roles=public_schema.get("input_roles", []),
    )


@lru_cache(maxsize=64)
def _public_template_json(
    template_id: str, template_key: str, version: int, schema_json: str
) -> str:
    # 원본 내용도 키에 포함해 같은 버전의 수정과 호출자 간 객체 공유를 방지한다.
    response = _template_response(
        {
            "id": template_id,
            "template_key": template_key,
            "version": version,
            "schema": json.loads(schema_json),
        }
    )
    return json.dumps(response, ensure_ascii=False)


def public_template_responses(rows: list[dict], *, enforce_catalog: bool) -> list[dict]:
    return [
        json.loads(
            _public_template_json(
                row["id"], row["template_key"], row["version"], row["schema_json"]
            )
        )
        for row in rows
        if new_template_allowed(row, enforce_catalog=enforce_catalog)
    ]


def enabled_templates(
    u: UnitOfWork,
    owner_id: str,
    *,
    include_company: bool = False,
    enforce_catalog: bool = True,
) -> list[dict]:
    public = public_template_responses(
        u.latest_enabled_public_templates(), enforce_catalog=enforce_catalog
    )
    rows = u.rows("report_templates", enabled=True, owner_id=owner_id)
    if include_company:
        for company_id in company_workflow_scopes(u, owner_id):
            rows.extend(
                u.rows("report_templates", enabled=True, owner_company_id=company_id)
            )
    return public + [
        _template_response(row)
        for row in rows
        if has_personal_template_originals(u, row)
    ]


def get_settings(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return dto("Settings", settings(u, a))


def update_settings(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    old = u.one("user_settings", user_id=a, lock=True)
    require(
        old["settings_version"] == b["expected_settings_version"],
        "SETTINGS_VERSION_CONFLICT",
    )
    values = {k: v for k, v in b.items() if k != "expected_settings_version"}
    if "timezone" in values:
        tz(values["timezone"])
    if defaults := values.get("defaults"):
        if reviewer := defaults.get("reviewer_id"):
            require_reviewer(
                u, a, reviewer, (defaults.get("work_context") or {}).get("company_id")
            )
        validate_recipients(
            defaults.get("recipients", []), app.config.max_report_recipients
        )
        template_id = defaults.get("template_id")
        require(
            not template_id
            or template_if_enabled(
                u,
                template_id,
                a,
                enforce_catalog=True,
            )
            is not None,
            "RESOURCE_NOT_FOUND",
            404,
        )
    _change_settings(u, a, old, **values)
    return get_settings(u, a, b, p, q, app)


def save_guide(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    u.change("user_settings", {"user_id": a}, guide_progress=b)
    return b


def list_absences(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return page([dto("Absence", r) for r in u.rows("absence_periods", user_id=a)], q)


def admin_list_team_members(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    admin(u, a, p["org_id"])
    members = []
    for user_id in sorted(active_member_user_ids(u, p["org_id"])):
        user = active_user_by_id(u, user_id)
        if user is None:
            continue
        preferences = u.one("user_settings", user_id=user_id)
        members.append(
            {
                "user_id": user_id,
                "email": user["email"],
                "display_name": user["display_name"],
                "all_alerts_excluded": bool(
                    preferences and preferences["all_alerts_excluded"]
                ),
            }
        )
    return page(members, q, key="user_id")


def admin_list_team_absences(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    user_id = p["user_id"]
    admin(u, a, p["org_id"], user_id)
    require(active_user_by_id(u, user_id) is not None, "RESOURCE_NOT_FOUND", 404)
    return page([dto("Absence", row) for row in absences_for_user(u, user_id)], q)


def absence_values(b: dict, previous_type: str = "unspecified") -> dict:
    tz(b["timezone"])
    start, end = time_value(b["start_at"]), time_value(b["end_at"])
    require(
        start.tzinfo is not None and end.tzinfo is not None, "VALIDATION_ERROR", 422
    )
    require(start < end, "VALIDATION_ERROR", 422)
    return {
        "start_at": start.astimezone(timezone.utc),
        "end_at": end.astimezone(timezone.utc),
        "timezone": b["timezone"],
        "absence_type": b.get("absence_type", previous_type),
    }


def absence_history(
    u: UnitOfWork, actor: str, target: str, row: dict, kind: str
) -> None:
    from fastapi.encoders import jsonable_encoder

    u.add(
        "settings_change_records",
        user_id=target,
        changed_by=actor,
        affected_id=row["id"],
        kind=kind,
        change_summary=jsonable_encoder(
            {k: row[k] for k in ("start_at", "end_at", "timezone", "absence_type")}
        ),
    )
    u.bump(target)


def create_absence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row = u.add("absence_periods", user_id=a, changed_by=a, **absence_values(b))
    absence_history(u, a, a, row, "absence_create")
    return dto("Absence", row)


def update_absence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    target = p.get("user_id", a)
    if "org_id" in p:
        admin(u, a, p["org_id"], target)
    row = u.owner("absence_periods", p["absence_id"], target, "user_id")
    u.change(
        "absence_periods",
        {"id": row["id"]},
        changed_by=a,
        **absence_values(b, row["absence_type"]),
    )
    current = u.get("absence_periods", row["id"])
    absence_history(u, a, target, current, "absence_update")
    return dto("Absence", current)


def delete_absence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row = u.owner("absence_periods", p["absence_id"], a, "user_id")
    u.remove("absence_periods", id=p["absence_id"])
    absence_history(u, a, a, row, "absence_remove")
    return {}


def get_template(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row = u.get("report_templates", p["template_id"])
    company_id = row["owner_company_id"]
    if company_id:
        authorize_company(u, company_id, a)
    row = template_if_enabled(
        u, p["template_id"], a, company_id=company_id, enforce_catalog=True
    )
    require(row is not None, "RESOURCE_NOT_FOUND", 404)
    return _template_response(row)


def list_sources(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    from app.modules.classification import visible_source_defaults

    visible_sources = [
        dto(
            "Source",
            source,
            classification_defaults=visible_source_defaults(u, a, source["id"]),
        )
        for source in sources_for_user(u, a)
        if source["kind"] != "drive" or source["status"] != "disconnected"
    ]
    return page(visible_sources, q)


def source_integration(u: UnitOfWork, actor: str, body: dict) -> dict:
    row = integration(
        u, actor, "drive_read" if body["purpose"] == "input" else "drive_write"
    )
    require(body.get("integration_id") == row["id"], "RESOURCE_NOT_FOUND", 404)
    return row


def register_source(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: dict | None = None,
) -> dict:
    from app.modules.classification import visible_source_defaults

    if b["kind"] == "drive":
        row = source_integration(u, a, b)
        # A provider refresh can rotate ciphertext without changing the grant.
        # Never accept a result for another account, scope, or disconnected grant.
        require(
            verified
            and all(
                row[k] == verified[k]
                for k in ("id", "user_id", "provider", "account_ref", "granted_scopes")
            ),
            "OAUTH_SCOPE_REQUIRED",
            403,
        )
    else:
        require(bool(b.get("device_id")), "VALIDATION_ERROR", 422)
        u.owner("devices", b["device_id"], a, "user_id")
    source = u.add("sources", user_id=a, status="active", **b)
    return dto(
        "Source",
        source,
        classification_defaults=visible_source_defaults(u, a, source["id"]),
    )


def heartbeat(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    row = u.one("devices", id=b["device_id"])
    if row:
        require(
            row["user_id"] == a and row["revoked_at"] is None, "RESOURCE_NOT_FOUND", 404
        )
        u.change("devices", {"id": row["id"]}, last_seen_at=u.timestamp)
    else:
        u.add("devices", id=b["device_id"], user_id=a, last_seen_at=u.timestamp)
    return dto("Device", u.get("devices", b["device_id"]))


def excluded(u: UnitOfWork, actor: str) -> bool:
    return current_exclusion_reason(u, actor) is not None


def current_exclusion_reason(u: UnitOfWork, actor: str) -> str | None:
    from app.platform.database.store import utc

    if settings(u, actor)["all_alerts_excluded"]:
        return "alert_policy"
    if any(
        utc(r["start_at"]) <= u.timestamp < utc(r["end_at"])
        for r in u.rows("absence_periods", user_id=actor)
    ):
        return "absence"
    return None


def admin_exclude(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    admin(u, a, p["org_id"], b["user_id"])
    target = b["user_id"]
    settings(u, target)
    row = u.one("user_settings", user_id=target, lock=True)
    previously_excluded = row["all_alerts_excluded"]
    _change_settings(u, target, row, all_alerts_excluded=b["excluded"])
    u.add(
        "settings_change_records",
        user_id=target,
        changed_by=a,
        kind="alert_exclusion",
        change_summary={"excluded": b["excluded"]},
        reason=b["reason"],
    )
    u.bump(target)
    return {"_alert_exclusion_released": previously_excluded and not b["excluded"]}


OPERATIONS = {
    "getSettings": get_settings,
    "updateSettings": update_settings,
    "saveGuideProgress": save_guide,
    "listAbsences": list_absences,
    "adminListTeamMembers": admin_list_team_members,
    "adminListTeamAbsences": admin_list_team_absences,
    "getTemplate": get_template,
    "listSources": list_sources,
    "registerSource": register_source,
    "heartbeatDevice": heartbeat,
}


def list_channels(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return page(
        [
            dto("Channel", r, status="active" if r["enabled"] else "disconnected")
            for r in u.rows("channel_destinations", user_id=a)
        ],
        q,
    )


def disconnect_channel(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    c = u.owner("channel_destinations", p["channel_id"], a, "user_id")
    u.change("channel_destinations", {"id": c["id"]}, enabled=False)
    return {}


def verify_connection(
    actor: str, body: dict, app: Runtime, *, complete: bool = False
) -> dict:
    """Provider exchange and credential protection; no business DB transaction."""
    import json

    from app.modules.auth import oauth_redis_client as redis_client

    provider = body["provider"]
    credential = body.get("credential")
    require(provider in {"slack", "discord"}, "VALIDATION_ERROR", 422)
    if complete:
        raw = app.telemetry.call(
            "redis",
            "channel_state_consume",
            redis_client(app).getdel,
            "channel-oauth:" + body["state"],
        )
        require(
            raw and json.loads(raw) == {"user_id": actor, "provider": provider},
            "OAUTH_STATE_INVALID",
            400,
        )
        return app.adapters.authorize_dm(provider, body["code"])
    if credential:
        account, protected = app.adapters.verify_channel(provider, credential)
        return {"account": account, "protected": protected}
    slack = provider == "slack"
    config = app.config
    client_id = config.slack_client_id if slack else config.discord_client_id
    secret = config.slack_client_secret if slack else config.discord_client_secret
    if not client_id or not secret or (not slack and not config.discord_bot_token):
        return {
            "status": "verification_failed",
            "authorization_url": None,
            "integration_id": None,
        }
    import secrets
    from urllib.parse import urlencode

    state = secrets.token_urlsafe(32)
    app.telemetry.call(
        "redis",
        "channel_state_store",
        redis_client(app).set,
        "channel-oauth:" + state,
        json.dumps({"user_id": actor, "provider": provider}),
        ex=600,
        nx=True,
    )
    query = urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "scope": "chat:write,im:read,im:write" if slack else "identify",
            "redirect_uri": app.config.origin + "/mypage",
            "state": state,
        }
    )
    return {
        "status": "authorization_required",
        "authorization_url": (
            "https://slack.com/oauth/v2/authorize?"
            if slack
            else "https://discord.com/oauth2/authorize?"
        )
        + query,
        "integration_id": None,
    }


def finish_connection(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: dict | None = None,
) -> dict:
    require(verified is not None, "INVALID_STATE", 409)
    if "status" in verified:
        return verified
    from app.modules.auth import save_channel_integration

    target = verified.get("target_ref")
    if target:
        # Stop delivery to a previous personal DM when switching identities.
        u.get("users", a, lock=True)
        for previous in u.rows(
            "integrations", user_id=a, provider=b["provider"], status="active"
        ):
            if (previous.get("encrypted_credentials") or {}).get(
                "dm_target"
            ) or previous["account_ref"] == verified["account"]:
                disable_integration_channels(u, previous["id"])
    id = save_channel_integration(
        u, a, b["provider"], verified["account"], verified["protected"]
    )
    if target:
        save_destination(
            u,
            a,
            {"provider": b["provider"], "integration_id": id, "target_ref": target},
        )
    return {"status": "connected", "authorization_url": None, "integration_id": id}


def channel_integration(u: UnitOfWork, actor: str, body: dict) -> dict:
    row = owned_integration(u, actor, body["integration_id"])
    require(
        row["provider"] == body["provider"] and row["status"] == "active",
        "SOURCE_ACCESS_FAILED",
        422,
    )
    return row


def connect_channel(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: dict | None = None,
) -> dict:
    it = channel_integration(u, a, b)
    from app.modules.auth import same_credential

    require(verified and same_credential(it, verified), "SOURCE_ACCESS_FAILED", 422)
    return save_destination(u, a, b)


def save_destination(u: UnitOfWork, a: str, b: dict) -> dict:
    row = u.one(
        "channel_destinations",
        user_id=a,
        provider=b["provider"],
        target_ref=b["target_ref"],
    )
    if row:
        u.change(
            "channel_destinations",
            {"id": row["id"]},
            enabled=True,
            integration_id=b["integration_id"],
        )
        row = u.get("channel_destinations", row["id"])
    else:
        row = u.add("channel_destinations", user_id=a, enabled=True, **b)
    return dto("Channel", row, status="active")


OPERATIONS.update(
    {
        "listChannels": list_channels,
        "disconnectChannel": disconnect_channel,
        "connectChannel": connect_channel,
        "startChannelConnection": finish_connection,
        "completeChannelConnection": finish_connection,
    }
)
