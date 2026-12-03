"""닉네임은 조회에만 사용하며 배정과 권한은 기존 계정 ID로 유지한다."""

import re
import unicodedata
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError

from app.core.exceptions import AppError, require
from app.platform.database.store import UnitOfWork

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def normalize(value: str) -> tuple[str, str]:
    display = unicodedata.normalize("NFC", value.strip())
    require(
        re.fullmatch(r"[가-힣ㄱ-ㅎㅏ-ㅣA-Za-z0-9_-]{2,30}", display) is not None,
        "VALIDATION_ERROR",
        422,
        "닉네임은 한글, 영문, 숫자, 밑줄, 하이픈으로 2~30자를 입력하세요.",
    )
    return display, display.lower()


def get_nickname(u: UnitOfWork, actor: str, *_: object) -> dict:
    return {"nickname": u.get("users", actor)["nickname"]}


def set_nickname(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "Runtime"
) -> dict:
    display, key = normalize(body["nickname"])
    reserved = {
        unicodedata.normalize("NFC", word.strip()).lower()
        for word in app.config.nickname_reserved.split(",")
        if word.strip()
    }
    prohibited = [
        unicodedata.normalize("NFC", word.strip()).lower()
        for word in app.config.nickname_prohibited.split(",")
        if word.strip()
    ]
    require(
        key not in reserved and all(word not in key for word in prohibited),
        "VALIDATION_ERROR",
        422,
        "사용할 수 없는 닉네임입니다.",
    )
    try:
        u.change("users", {"id": actor}, nickname=display, nickname_key=key)
    except IntegrityError as error:
        if (
            getattr(getattr(error.orig, "diag", None), "constraint_name", None)
            != "uq_users_active_nickname"
        ):
            raise
        raise AppError("INVALID_STATE", 409, "이미 사용 중인 닉네임입니다.") from None
    return {"nickname": display}


def lookup_reviewer(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "Runtime"
) -> dict:
    _, key = normalize(query.get("nickname", ""))
    reviewer = u.one("users", nickname_key=key, status="active")
    require(
        reviewer is not None and reviewer["id"] != actor,
        "RESOURCE_NOT_FOUND",
        404,
        "검토자를 찾을 수 없습니다.",
    )
    return {"nickname": reviewer["nickname"], "user_id": reviewer["id"]}


OPERATIONS = {
    "getMyNickname": get_nickname,
    "updateMyNickname": set_nickname,
    "lookupReviewer": lookup_reviewer,
}
