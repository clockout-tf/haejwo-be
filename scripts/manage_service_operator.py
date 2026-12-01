"""제한된 배포 절차로 서비스 관리자 권한을 부여하거나 회수한다."""

import argparse
import sys
from datetime import timedelta
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Config
from app.core.exceptions import AppError, require
from app.platform.database.store import UnitOfWork, create_engine, uid


def change_grant(action: str, user_id: str) -> None:
    """권한 변경과 최소 감사 기록을 하나의 데이터베이스 트랜잭션에 저장한다."""
    engine = create_engine(Config().database_url)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            user = u.one("users", id=user_id, lock=True, live=False)
            require(
                user is not None and user["status"] == "active",
                "RESOURCE_NOT_FOUND",
                404,
            )
            grant = u.one(
                "service_operator_grants", user_id=user_id, lock=True, live=False
            )
            if action == "grant":
                if grant is None:
                    u.add(
                        "service_operator_grants",
                        user_id=user_id,
                        granted_at=u.timestamp,
                        revoked_at=None,
                    )
                elif grant["revoked_at"] is not None:
                    u.change(
                        "service_operator_grants",
                        {"user_id": user_id},
                        granted_at=u.timestamp,
                        revoked_at=None,
                    )
            elif grant is not None and grant["revoked_at"] is None:
                u.change(
                    "service_operator_grants",
                    {"user_id": user_id},
                    revoked_at=u.timestamp,
                )
            u.add(
                "service_operator_audit_events",
                actor_id=None,
                actor_kind="deployment",
                action=action,
                target_kind="grant",
                target_id=user_id,
                request_id=uid(),
                outcome="succeeded",
                created_at=u.timestamp,
                expires_at=u.timestamp + timedelta(days=90),
            )
    finally:
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="제한된 서비스 관리자 권한 관리")
    parser.add_argument("action", choices=("grant", "revoke"))
    parser.add_argument("user_id", help="대상 가입자의 UUID")
    args = parser.parse_args()
    try:
        user_id = str(UUID(args.user_id))
        change_grant(args.action, user_id)
    except ValueError:
        parser.error("user_id는 UUID 형식이어야 합니다.")
    except AppError as exc:
        print(f"권한 변경 실패: {exc.info['code']}", file=sys.stderr)
        return 1
    except SQLAlchemyError, ValidationError, OSError:
        print("권한 변경 실패: 데이터베이스 작업 오류", file=sys.stderr)
        return 1
    print("서비스 관리자 권한 변경을 기록했습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
