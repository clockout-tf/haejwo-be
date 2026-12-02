"""Command-key result references, with no response or credential persistence."""

from app.platform.database.store import UnitOfWork


def find_command(
    u: UnitOfWork, actor: str | None, scope: str, key: str, *, live: bool = True
) -> dict | None:
    """멱등 요청 기록을 유효 기간 포함 여부에 따라 조회한다."""
    return u.one("command_keys", user_id=actor, scope=scope, key=key, live=live)


def remove_expired_command(u: UnitOfWork, actor: str, scope: str, key: str) -> None:
    u.remove("command_keys", user_id=actor, scope=scope, key=key)


def record_command(
    u: UnitOfWork,
    actor: str,
    scope: str,
    key: str,
    request_digest: str,
    result_ref: str | None,
    result_status: int,
    result_context: dict | None,
) -> None:
    u.add(
        "command_keys",
        user_id=actor,
        scope=scope,
        key=key,
        request_digest=request_digest,
        result_ref=result_ref,
        result_status=result_status,
        result_context=result_context,
    )
