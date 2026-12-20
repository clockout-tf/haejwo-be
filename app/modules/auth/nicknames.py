"""회원이 선택한 고유 닉네임과 정확한 검토자 검색."""

import re
import unicodedata
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from app.core.exceptions import require
from app.modules.auth.reviewer_scope import find_reviewers
from app.platform.database.store import UnitOfWork

if TYPE_CHECKING:
    from app.bootstrap import Runtime


_VALID_NICKNAME = re.compile(r"[A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣ_-]{2,30}\Z")


def normalize_nickname(value: str) -> tuple[str, str]:
    """표시 이름을 보존하고 중복 비교 키를 만든다."""
    nickname = unicodedata.normalize("NFC", value.strip())
    require(
        bool(_VALID_NICKNAME.fullmatch(nickname)),
        "VALIDATION_ERROR",
        422,
        "닉네임 형식을 확인하세요.",
    )
    return nickname, nickname.lower()


def _normalized_words(value: str) -> set[str]:
    return {
        unicodedata.normalize("NFC", word.strip()).lower()
        for word in value.split(",")
        if word.strip()
    }


def get_my_nickname(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "Runtime"
) -> dict[str, str | None]:
    return {"nickname": u.get("users", actor)["nickname"]}


def update_my_nickname(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "Runtime"
) -> dict[str, str]:
    nickname, key = normalize_nickname(body["nickname"])
    reserved = {"system", "admin"} | _normalized_words(
        app.config.nickname_reserved_words
    )
    prohibited = {"씨발"} | _normalized_words(app.config.nickname_blocked_fragments)
    require(
        key not in reserved and not any(word in key for word in prohibited),
        "VALIDATION_ERROR",
        422,
        "사용할 수 없는 닉네임입니다.",
    )
    existing = u.one("users", nickname_key=key, live=False)
    require(
        existing is None or existing["id"] == actor,
        "INVALID_STATE",
        409,
        "이미 사용 중인 닉네임입니다.",
    )
    u.change("users", {"id": actor}, nickname=nickname, nickname_key=key)
    return {"nickname": nickname}


def lookup_reviewer(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict[str, Any],
    app: "Runtime",
) -> dict[str, str]:
    key = authorize_reviewer_lookup(u, actor, query["nickname"])
    matches = find_reviewers(u, actor, key, exact=True)
    require(bool(matches), "RESOURCE_NOT_FOUND", 404)
    return matches[0]


def authorize_reviewer_lookup(u: UnitOfWork, actor: str, nickname: str) -> str:
    """검토자 검색 권한과 입력 형식을 확인하고 비교 키를 반환한다."""
    require(
        u.get("users", actor)["nickname"] is not None,
        "INVALID_STATE",
        409,
        "닉네임을 먼저 설정하세요.",
    )
    return normalize_nickname(nickname)[1]


OPERATIONS = {
    "getMyNickname": get_my_nickname,
    "updateMyNickname": update_my_nickname,
    "lookupReviewer": lookup_reviewer,
}


def recipient_nicknames(
    u: UnitOfWork,
    emails: set[str],
    *,
    company_id: str | None,
    participant_ids: set[str],
    fallback_display_name: bool = False,
) -> list[dict[str, str]]:
    """허용된 참여자와 실제 전달 주소의 교집합만 한 번에 조회한다."""
    if not emails:
        return []
    users = u.table("users").c
    if company_id:
        members = u.table("company_memberships").c
        eligible = sa.select(members.user_id).where(
            members.company_id == company_id, members.active.is_(True)
        )
        scope = users.id.in_(eligible)
    else:
        scope = users.id.in_(participant_ids)
    label = (
        sa.func.coalesce(users.nickname, users.display_name)
        if fallback_display_name
        else users.nickname
    )
    query = (
        sa.select(users.email, label)
        .where(
            scope,
            users.status == "active",
            users.email.in_(emails),
            label.is_not(None),
        )
        .order_by(users.email)
    )
    return [
        {"email": email, "nickname": nickname}
        for email, nickname in u.connection.execute(query)
    ]
