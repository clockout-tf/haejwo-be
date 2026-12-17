"""L2 내부 출력과 수신 경계의 추가 제한을 확인한다."""

from datetime import timedelta

import pytest

from app.core.exceptions import AppError
from app.modules.classification import (
    authorize_delivery_boundary,
    authorize_internal_output,
    initialize_policy,
)
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_classification_service",)


def test_L2_확정_자료는_내부_출력을_허용하고_외부수신자는_전체거부한다(
    classification_case,
):
    engine, users, document_id = classification_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize_policy(u, "document", document_id, "L2", users["author"])
        assert (
            authorize_internal_output(
                u, users["author"], "document", document_id
            ).classification
            == "L2"
        )
        assert authorize_delivery_boundary(
            u, users["author"], "document", document_id, [users["author"]]
        )
        for recipients in (
            [users["author"], users["outsider"]],
            [users["author"], None],
        ):
            with pytest.raises(AppError) as error:
                authorize_delivery_boundary(
                    u, users["author"], "document", document_id, recipients
                )
            assert error.value.info["code"] == "CLASSIFICATION_DENIED"


@pytest.mark.parametrize("grade", [None, "L3"])
def test_미확정과_L3는_서버_내부_PDF출력도_거부한다(classification_case, grade):
    engine, users, document_id = classification_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize_policy(u, "document", document_id, grade, users["author"])
        with pytest.raises(AppError):
            authorize_internal_output(u, users["author"], "document", document_id)


def test_독립팀_수신자는_활성소속과_기존자료권한을_모두_요구한다(
    classification_case,
):
    engine, users, document_id = classification_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "documents",
            {"id": document_id},
            work_context={"kind": "team", "org_id": users["org"]},
        )
        initialize_policy(u, "document", document_id, "L2", users["author"])
        grant = u.add(
            "resource_grants",
            resource_kind="document",
            resource_id=document_id,
            user_id=users["reviewer"],
            owner_company_id=None,
            role="read",
            scope={},
            valid_until=u.timestamp + timedelta(days=1),
            revoked_at=None,
        )

        def can_read(user_id):
            current = u.one("resource_grants", id=grant["id"])
            return (
                user_id == users["reviewer"]
                and current["revoked_at"] is None
                and current["valid_until"] > u.timestamp
            )

        result = authorize_delivery_boundary(
            u,
            users["author"],
            "document",
            document_id,
            [users["reviewer"]],
            recipient_can_read=can_read,
        )
        assert result.classification == "L2"

        with pytest.raises(AppError) as missing_acl:
            authorize_delivery_boundary(
                u,
                users["author"],
                "document",
                document_id,
                [users["reviewer"]],
            )
        assert missing_acl.value.info["code"] == "CLASSIFICATION_DENIED"

        u.change("resource_grants", {"id": grant["id"]}, revoked_at=u.timestamp)
        with pytest.raises(AppError) as revoked:
            authorize_delivery_boundary(
                u,
                users["author"],
                "document",
                document_id,
                [users["reviewer"]],
                recipient_can_read=can_read,
            )
        assert revoked.value.info["code"] == "CLASSIFICATION_DENIED"

        with pytest.raises(AppError) as nonmember:
            authorize_delivery_boundary(
                u,
                users["author"],
                "document",
                document_id,
                [users["outsider"]],
                recipient_can_read=lambda _user_id: True,
            )
        assert nonmember.value.info["code"] == "CLASSIFICATION_DENIED"

        u.add(
            "org_memberships",
            org_id=users["org"],
            user_id=users["outsider"],
            is_admin=False,
            active=True,
        )
        u.change("users", {"id": users["outsider"]}, status="inactive")
        with pytest.raises(AppError) as inactive:
            authorize_delivery_boundary(
                u,
                users["author"],
                "document",
                document_id,
                [users["outsider"]],
                recipient_can_read=lambda _user_id: True,
            )
        assert inactive.value.info["code"] == "CLASSIFICATION_DENIED"
