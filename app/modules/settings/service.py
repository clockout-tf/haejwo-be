from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.contracts import dto, page
from app.core.exceptions import AppError, require
from app.modules.auth import admin, integration, owned_integration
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
    except ZoneInfoNotFoundError:
        raise AppError("VALIDATION_ERROR", 422, "IANA 시간대를 확인하세요.") from None


def time_value(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def template_if_enabled(u: UnitOfWork, template_id: str, owner_id: str) -> dict | None:
    """사용자가 선택할 수 있는 활성 공용 또는 본인 양식을 반환한다."""
    template = u.one("report_templates", id=template_id, enabled=True)
    if template and template["owner_id"] in {None, owner_id}:
        return template
    return None


def template_by_id(u: UnitOfWork, template_id: str, owner_id: str) -> dict:
    """사용자가 접근할 수 있는 보고서 양식 원본 행을 조회한다."""
    template = u.one("report_templates", id=template_id)
    require(
        template is not None and template["owner_id"] in {None, owner_id},
        "RESOURCE_NOT_FOUND",
        404,
    )
    return template


def _template_response(row: dict) -> dict:
    public_schema = row["schema"].copy()
    public_schema.pop("x-docx-mapping", None)
    return dto(
        "Template",
        row,
        schema=public_schema,
        title=public_schema.get("title", row["template_key"]),
    )


def enabled_templates(u: UnitOfWork, owner_id: str) -> list[dict]:
    rows = [
        *u.rows("report_templates", enabled=True, owner_id=None),
        *u.rows("report_templates", enabled=True, owner_id=owner_id),
    ]
    return [_template_response(row) for row in rows]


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
        template_id = defaults.get("template_id")
        require(
            not template_id or template_if_enabled(u, template_id, a) is not None,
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


def register_template(
    u: UnitOfWork, template_key: str, version: int, schema: dict
) -> dict:
    """Register an operator-approved definition, without modifying prior versions."""
    import re

    from app.platform.storage.files import lock_object

    def text(value, maximum):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum

    require(
        isinstance(template_key, str)
        and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", template_key))
        and type(version) is int
        and 1 <= version <= 2147483647,
        "VALIDATION_ERROR",
        422,
    )
    require(
        isinstance(schema, dict)
        and set(schema) == {"title", "sections"}
        and text(schema["title"], 200)
        and isinstance(schema["sections"], list)
        and 1 <= len(schema["sections"]) <= 100,
        "VALIDATION_ERROR",
        422,
    )
    section_ids = []
    for section in schema["sections"]:
        if isinstance(section, str):
            identifier = section
        else:
            require(
                isinstance(section, dict)
                and set(section) == {"id", "title"}
                and text(section["title"], 200),
                "VALIDATION_ERROR",
                422,
            )
            identifier = section["id"]
        require(
            text(identifier, 128) and identifier not in section_ids,
            "VALIDATION_ERROR",
            422,
        )
        section_ids.append(identifier)
    lock_object(u, "template:" + template_key)
    versions = u.rows(
        "report_templates", template_key=template_key, owner_id=None, lock=True
    )
    existing = next((row for row in versions if row["version"] == version), None)
    if existing:
        require(existing["schema"] == schema, "IDEMPOTENCY_CONFLICT", 409)
        return _template_response(existing)
    require(
        not versions or version > max(row["version"] for row in versions),
        "INVALID_STATE",
        409,
    )
    row = u.add(
        "report_templates",
        template_key=template_key,
        owner_id=None,
        version=version,
        schema=schema,
        enabled=True,
    )
    return _template_response(row)


def get_template(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row = template_by_id(u, p["template_id"], a)
    require(row["enabled"], "RESOURCE_NOT_FOUND", 404)
    return _template_response(row)


def list_sources(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    visible_sources = [
        dto("Source", source)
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
    return dto("Source", u.add("sources", user_id=a, status="active", **b))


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
    if complete:
        import httpx2

        raw = app.telemetry.call(
            "redis",
            "channel_state_consume",
            redis_client(app).getdel,
            "channel-oauth:" + body["state"],
        )
        require(
            raw
            and json.loads(raw) == {"user_id": actor, "provider": "slack"}
            and provider == "slack",
            "OAUTH_STATE_INVALID",
            400,
        )
        response = app.telemetry.call(
            "provider",
            "slack_oauth_exchange",
            httpx2.post,
            "https://slack.com/api/oauth.v2.access",
            data={
                "client_id": app.config.slack_client_id,
                "client_secret": app.config.slack_client_secret,
                "code": body["code"],
                "redirect_uri": app.config.origin + "/mypage",
            },
            timeout=20,
        )
        require(response.status_code == 200, "SOURCE_ACCESS_FAILED", 422)
        tokens = response.json()
        require(
            tokens.get("ok") and tokens.get("access_token"), "SOURCE_ACCESS_FAILED", 422
        )
        credential = tokens["access_token"]
    if credential:
        account, protected = app.adapters.verify_channel(provider, credential)
        return {"account": account, "protected": protected}
    # Slack OAuth is supported when configured; Discord uses a bot credential.
    if (
        provider != "slack"
        or not app.config.slack_client_id
        or not app.config.slack_client_secret
    ):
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
        json.dumps({"user_id": actor, "provider": "slack"}),
        ex=600,
        nx=True,
    )
    query = urlencode(
        {
            "client_id": app.config.slack_client_id,
            "scope": "chat:write,groups:read,im:read,mpim:read",
            "redirect_uri": app.config.origin + "/mypage",
            "state": state,
        }
    )
    return {
        "status": "authorization_required",
        "authorization_url": "https://slack.com/oauth/v2/authorize?" + query,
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

    id = save_channel_integration(
        u, a, b["provider"], verified["account"], verified["protected"]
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
            integration_id=it["id"],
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
