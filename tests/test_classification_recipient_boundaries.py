"""L2 내부 출력과 수신 경계의 추가 제한을 확인한다."""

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
