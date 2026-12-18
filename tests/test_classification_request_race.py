"""같은 자원의 동일 기대 버전 정책 요청 경합 회귀."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.core.exceptions import AppError
from app.modules.classification import initialize_policy, request_policy_change
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_classification_service",)


def test_동일_기대버전_정책요청_경합은_한번만_정책과_감사를_기록한다(
    classification_case,
):
    engine, identities, document_id = classification_case
    author_id = identities["author"]
    with engine.begin() as connection:
        initialize_policy(
            UnitOfWork(connection), "document", document_id, "L1", author_id
        )

    start_requests = Barrier(2)

    def request_change(classification: str):
        start_requests.wait(timeout=5)
        try:
            with engine.begin() as connection:
                return request_policy_change(
                    UnitOfWork(connection),
                    author_id,
                    "document",
                    document_id,
                    {
                        "target_classification": classification,
                        "expected_policy_version": 1,
                        "reason": "동일 버전 요청 경합",
                    },
                )
        except AppError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(request_change, ("L2", "L3")))

    successes = [result for result in results if isinstance(result, dict)]
    conflicts = [result for result in results if isinstance(result, AppError)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].status == 409
    assert conflicts[0].info["code"] == "CLASSIFICATION_CONFLICT"

    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        policy = uow.one(
            "classification_policies",
            resource_type="document",
            resource_id=document_id,
        )
        audits = uow.rows(
            "classification_audit_events",
            resource_type="document",
            resource_id=document_id,
            event_type="requested",
        )

    assert policy["policy_version"] == 2
    assert policy["classification"] == successes[0]["requested_classification"]
    assert len(audits) == 1
    assert audits[0]["policy_version"] == 2
    assert audits[0]["after_policy"]["policy_version"] == policy["policy_version"]
    assert audits[0]["after_policy"]["classification"] == policy["classification"]
