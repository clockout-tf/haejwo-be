"""기밀 등급 변경의 소유자 확인·독립 검토 포트 회귀."""

from dataclasses import asdict

import pytest

from app.core.exceptions import AppError
from app.modules.classification import (
    PolicySnapshot,
    decide_policy_request,
    effective_policy,
    initialize_policy,
    list_policy_requests,
    preview_policy_change,
    replay_request,
    request_policy_change,
)
from app.modules.classification.service import save_policy
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_classification_service",)


def _body(expected_version, grade, **extra):
    return {
        "target_classification": grade,
        "expected_policy_version": expected_version,
        "reason": "변경 모드 포트 확인",
        **extra,
    }


def _init(engine, actor, document_id, grade="L1", sole_viewer=None):
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        if sole_viewer:
            save_policy(
                uow,
                PolicySnapshot(
                    "document", document_id, grade, "confirmed", True, sole_viewer
                ),
                actor,
            )
        else:
            initialize_policy(uow, "document", document_id, grade, actor)


def test_preview_owner_confirmation_has_no_independent_due_date(classification_case):
    engine, users, document_id = classification_case
    _init(engine, users["author"], document_id)
    with engine.begin() as connection:
        result = preview_policy_change(
            UnitOfWork(connection),
            users["author"],
            "document",
            document_id,
            _body(1, "L3"),
            access_loss_counter=lambda _before, _after: 0,
            change_mode="owner_confirmation",
        )

    assert result["change_mode"] == "owner_confirmation"
    assert result["decision_due_at"] is None


def test_preview_marks_owner_mode_unavailable_when_it_weakens_single_viewer(
    classification_case,
):
    engine, users, document_id = classification_case
    _init(engine, users["author"], document_id, "L3", users["author"])
    with engine.begin() as connection:
        result = preview_policy_change(
            UnitOfWork(connection),
            users["author"],
            "document",
            document_id,
            _body(1, "L3", owner_only_read=False, sole_viewer_user_id=None),
            access_loss_counter=lambda _before, _after: 0,
            change_mode="owner_confirmation",
        )

    assert result["change_mode"] == "unavailable"
    assert result["decision_due_at"] is None


def test_owner_confirmation_is_immediate_and_requires_explicit_flag(
    classification_case,
):
    engine, users, document_id = classification_case
    _init(engine, users["author"], document_id, "L3")
    with engine.begin() as connection:
        request = request_policy_change(
            UnitOfWork(connection),
            users["author"],
            "document",
            document_id,
            _body(1, "L1", owner_confirmation=True),
            change_mode_checker=lambda: "owner_confirmation",
        )
        policy = effective_policy(UnitOfWork(connection), "document", document_id)

    assert request["status"] == "owner_confirmed"
    assert request["decision_due_at"] is None
    assert policy.classification == "L1"

    with engine.begin() as connection:
        with pytest.raises(AppError) as error:
            request_policy_change(
                UnitOfWork(connection),
                users["author"],
                "document",
                document_id,
                _body(policy.policy_version, "L2"),
                change_mode_checker=lambda: "owner_confirmation",
            )
    assert error.value.status == 422


@pytest.mark.parametrize(
    ("mode", "body", "status"),
    [
        ("independent_review", {"owner_confirmation": True}, 403),
        ("unavailable", {}, 403),
    ],
)
def test_확인모드와_불가모드는_잘못된요청을_거부한다(
    classification_case, mode, body, status
):
    engine, users, document_id = classification_case
    _init(engine, users["author"], document_id)
    with engine.begin() as connection:
        with pytest.raises(AppError) as error:
            request_policy_change(
                UnitOfWork(connection),
                users["author"],
                "document",
                document_id,
                _body(1, "L1", **body),
                change_mode_checker=lambda: mode,
            )
    assert error.value.status == status


def test_decision_authorizer_port_replaces_default_manager_check(classification_case):
    engine, users, document_id = classification_case
    _init(engine, users["author"], document_id)
    with engine.begin() as connection:
        request = request_policy_change(
            UnitOfWork(connection),
            users["author"],
            "document",
            document_id,
            _body(1, "L3"),
        )
    seen = []

    def authorize(request_row):
        seen.append(request_row["id"])

    with engine.begin() as connection:
        decided = decide_policy_request(
            UnitOfWork(connection),
            users["reviewer"],
            request["id"],
            {
                "decision": "approve",
                "reason": "독립 승인",
                "expected_policy_version": 2,
            },
            decision_authorizer=authorize,
        )

    assert seen == [request["id"]]
    assert decided["status"] == "approved"


def test_list_and_replay_use_current_request_decision_callback(classification_case):
    engine, users, document_id = classification_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        initialize_policy(uow, "document", document_id, "L1", users["author"])
        own = request_policy_change(
            uow,
            users["author"],
            "document",
            document_id,
            _body(1, "L3"),
        )
        other = uow.add(
            "classification_requests",
            resource_type="document",
            resource_id=document_id,
            requested_by=users["reviewer"],
            requested_classification="L2",
            requested_owner_only_read=False,
            requested_sole_viewer_user_id=None,
            previous_policy=asdict(
                PolicySnapshot(
                    "document", document_id, "L3", "confirmed", policy_version=2
                )
            ),
            expected_policy_version=3,
            status="pending",
            reason="다른 요청",
            decision_due_at=uow.timestamp,
            decided_by=None,
            decision_reason=None,
            decided_at=None,
        )
        expired_other = uow.add(
            "classification_requests",
            resource_type="document",
            resource_id=document_id,
            requested_by=users["reviewer"],
            requested_classification="L2",
            requested_owner_only_read=False,
            requested_sole_viewer_user_id=None,
            previous_policy=asdict(
                PolicySnapshot(
                    "document", document_id, "L3", "confirmed", policy_version=2
                )
            ),
            expected_policy_version=3,
            status="rejected",
            reason="완료된 다른 요청",
            decision_due_at=uow.timestamp,
            decided_by=users["author"],
            decision_reason="반려",
            decided_at=uow.timestamp,
        )

    def can_decide(request_row):
        return request_row["id"] == other["id"]

    with engine.begin() as connection:
        listed = list_policy_requests(
            UnitOfWork(connection),
            users["author"],
            {"limit": 100},
            can_decide_request=can_decide,
        )
        replayed = replay_request(
            UnitOfWork(connection),
            users["reviewer"],
            other["id"],
            can_decide_request=can_decide,
        )

    visible_ids = {row["id"] for row in listed["items"]}
    assert visible_ids == {own["id"], other["id"]}
    assert expired_other["id"] not in visible_ids
    assert replayed["id"] == other["id"]
