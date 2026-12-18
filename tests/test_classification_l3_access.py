"""회사 관리자 역할과 L3 명시적 열람권을 구분한다."""

from datetime import timedelta

import pytest

from app.core.exceptions import AppError
from app.modules.auth import companies
from app.modules.classification import authorize_resource_access, initialize_policy
from app.platform.database.store import UnitOfWork
from app.platform.storage.company_grants import revoke_member, set_resource_grant

pytest_plugins = ("tests.test_classification_service",)


def test_L3_회사_관리자도_명시적_열람권이_없으면_본문을_읽지_못한다(
    classification_case,
):
    engine, users, _ = classification_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        company = companies.create(u, "가상 기밀 회사", users["author"], 1000000)
        u.add(
            "company_memberships",
            company_id=company["id"],
            user_id=users["reviewer"],
            active=True,
            is_admin=True,
            revision=1,
        )
        document = u.add(
            "documents",
            owner_id=None,
            owner_company_id=company["id"],
            created_by=users["author"],
            source_id=None,
            external_id=None,
            title="가상 기밀 문서",
            latest_version_id=None,
            tracked=False,
        )
        initialize_policy(u, "document", document["id"], "L3", users["author"])
        with pytest.raises(AppError):
            authorize_resource_access(
                u, users["reviewer"], "document", document["id"], "read"
            )
        set_resource_grant(
            u,
            {
                "owner_company_id": company["id"],
                "resource_kind": "document",
                "resource_id": document["id"],
                "user_id": users["reviewer"],
                "role": "reader",
            },
            active=True,
            expires_at=u.timestamp + timedelta(days=1),
        )
        assert authorize_resource_access(
            u, users["reviewer"], "document", document["id"], "read"
        )
        revoke_member(u, company["id"], users["reviewer"])
        with pytest.raises(AppError):
            authorize_resource_access(
                u, users["reviewer"], "document", document["id"], "read"
            )
