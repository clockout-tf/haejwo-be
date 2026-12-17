"""기밀 등급 변경의 소유자 확인·독립 검토 포트 회귀."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import asdict, replace
from datetime import timedelta
from threading import Event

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
from app.modules.classification import changes as classification_changes
from app.modules.classification.domain import authorize_policy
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


def _report_with_source(engine, users, source_document_id):
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        workflow = uow.add(
            "workflows",
            owner_id=users["author"],
            start_key="classification-change-test",
            occurrence_id=None,
            owner_kind="user",
            owner_company_id=None,
            work_context={"kind": "personal"},
            assignee_user_id=users["author"],
            created_by=users["author"],
        )
        version = uow.add(
            "document_versions",
            owner_id=users["author"],
            document_id=source_document_id,
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=None,
            extraction_version=None,
            extracted_text=None,
            extraction_metadata=None,
            source_modified_at=None,
            owner_kind="user",
            owner_company_id=None,
            source_copy_version_id=None,
            created_by=users["author"],
        )
        report = uow.add(
            "reports",
            workflow_id=workflow["id"],
            owner_id=users["author"],
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        revision = uow.add(
            "report_revisions",
            owner_id=users["author"],
            workflow_id=workflow["id"],
            report_id=report["id"],
            run_id=None,
            version_no=1,
            parent_revision_id=None,
            restored_from_id=None,
            title="분류 상속 테스트",
            body={},
            template_id=None,
            source_refs=[{"kind": "document", "version_id": version["id"]}],
            delivery_config={},
            model_meta=None,
            created_by=users["author"],
            owner_kind="user",
            owner_company_id=None,
            work_context=None,
            contributor_ids=[],
            completion_policy="owner_only",
        )
        uow.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
        initialize_policy(uow, "report", report["id"], "L1", users["author"])
    return report["id"]


def _transcript_with_recording(engine, users):
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        workflow = uow.add(
            "workflows",
            owner_id=users["author"],
            start_key="classification-transcript-test",
        )
        run = uow.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=users["author"],
            kind="initial",
            status="active",
            settings_snapshot={},
            period_start=uow.timestamp,
            period_end=uow.timestamp + timedelta(days=1),
            state_version=1,
        )
        recording = uow.add(
            "recordings",
            run_id=run["id"],
            owner_id=users["author"],
            mode="live",
            codec="wav",
            container="wav",
            status="done",
            duration_ms=1,
            missing_ranges=[],
        )
        transcript = uow.add(
            "transcripts",
            recording_id=recording["id"],
            status="completed",
            model_id="test-model",
            codec_info={},
        )
        initialize_policy(uow, "recording", recording["id"], "L1", users["author"])
        initialize_policy(uow, "transcript", transcript["id"], "L1", users["author"])
    return recording["id"], transcript["id"]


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
            expected_policy_version=2,
            status="pending",
            reason="다른 요청",
            decision_due_at=uow.timestamp + timedelta(hours=24),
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
            expected_policy_version=2,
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
            users["author"],
            other["id"],
            can_decide_request=can_decide,
        )

    visible_ids = {row["id"] for row in listed["items"]}
    assert visible_ids == {own["id"], other["id"]}
    assert expired_other["id"] not in visible_ids
    by_id = {row["id"]: row for row in listed["items"]}
    assert by_id[own["id"]]["can_decide"] is False
    assert by_id[other["id"]]["can_decide"] is True
    assert replayed["id"] == other["id"]
    assert replayed["can_decide"] is True


def test_rejection_preserves_stronger_current_inherited_policy(classification_case):
    engine, users, source_document_id = classification_case
    _init(engine, users["author"], source_document_id)
    report_id = _report_with_source(engine, users, source_document_id)
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        request = request_policy_change(
            uow, users["author"], "report", report_id, _body(1, "L3")
        )
        assert request["current_classification"] == "L1"

    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        save_policy(
            uow,
            PolicySnapshot(
                "document", source_document_id, "L2", "confirmed", policy_version=2
            ),
            users["author"],
        )
    with engine.begin() as connection:
        decided = decide_policy_request(
            UnitOfWork(connection),
            users["reviewer"],
            request["id"],
            {"decision": "reject", "reason": "반려", "expected_policy_version": 2},
            decision_authorizer=lambda _request: None,
        )
        uow = UnitOfWork(connection)
        policy = effective_policy(uow, "report", report_id)
        stored = uow.one(
            "classification_policies", resource_type="report", resource_id=report_id
        )
        rejected_audit = uow.one(
            "classification_audit_events",
            request_id=request["id"],
            event_type="rejected",
        )

    assert decided["status"] == "rejected"
    assert policy.classification == "L2"
    assert policy.owner_only_read is False
    assert stored["classification"] == "L2"
    assert rejected_audit["after_policy"]["classification"] == "L2"


def test_rejection_preserves_new_inherited_sole_viewer_restriction(classification_case):
    engine, users, source_document_id = classification_case
    _init(engine, users["author"], source_document_id)
    report_id = _report_with_source(engine, users, source_document_id)
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        request = request_policy_change(
            uow, users["author"], "report", report_id, _body(1, "L3")
        )

    with engine.begin() as connection:
        save_policy(
            UnitOfWork(connection),
            PolicySnapshot(
                "document",
                source_document_id,
                "L3",
                "confirmed",
                True,
                users["author"],
                2,
            ),
            users["author"],
        )
    with engine.begin() as connection:
        decide_policy_request(
            UnitOfWork(connection),
            users["reviewer"],
            request["id"],
            {"decision": "reject", "reason": "반려", "expected_policy_version": 2},
            decision_authorizer=lambda _request: None,
        )
        uow = UnitOfWork(connection)
        policy = effective_policy(uow, "report", report_id)
        stored = uow.one(
            "classification_policies", resource_type="report", resource_id=report_id
        )
        rejected_audit = uow.one(
            "classification_audit_events",
            request_id=request["id"],
            event_type="rejected",
        )

    assert policy.classification == "L3"
    assert policy.owner_only_read is True
    assert policy.sole_viewer_user_id == users["author"]
    assert stored["owner_only_read"] is True
    assert stored["sole_viewer_user_id"] == users["author"]
    assert rejected_audit["after_policy"]["owner_only_read"] is True
    assert rejected_audit["after_policy"]["sole_viewer_user_id"] == users["author"]


def test_rejection_conflicts_with_intervening_direct_policy_update(classification_case):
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
    with engine.begin() as connection:
        save_policy(
            UnitOfWork(connection),
            PolicySnapshot(
                "document", document_id, "L3", "confirmed", policy_version=3
            ),
            users["author"],
        )

    with engine.begin() as connection:
        with pytest.raises(AppError) as error:
            decide_policy_request(
                UnitOfWork(connection),
                users["reviewer"],
                request["id"],
                {"decision": "reject", "reason": "반려", "expected_policy_version": 2},
                decision_authorizer=lambda _request: None,
            )
    assert error.value.status == 409
    with engine.begin() as connection:
        policy = effective_policy(UnitOfWork(connection), "document", document_id)
    assert policy.policy_version == 3
    assert policy.classification == "L3"


def test_policy_conflict_keeps_request_visible_but_clears_can_decide(
    classification_case,
):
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

    def visible_requests():
        with engine.begin() as connection:
            return list_policy_requests(
                UnitOfWork(connection),
                users["reviewer"],
                {"limit": 100},
                can_decide_request=lambda _request: True,
            )

    current = visible_requests()
    current_request = next(
        item for item in current["items"] if item["id"] == request["id"]
    )
    assert current_request["can_decide"] is True

    with engine.begin() as connection:
        save_policy(
            UnitOfWork(connection),
            PolicySnapshot(
                "document", document_id, "L3", "confirmed", policy_version=3
            ),
            users["author"],
        )

    stale = visible_requests()
    stale_request = next(item for item in stale["items"] if item["id"] == request["id"])
    assert stale_request["can_decide"] is False
    with engine.begin() as connection:
        replayed = replay_request(
            UnitOfWork(connection),
            users["reviewer"],
            request["id"],
            can_decide_request=lambda _request: True,
        )
    assert replayed["can_decide"] is False

    with engine.begin() as connection:
        with pytest.raises(AppError) as error:
            decide_policy_request(
                UnitOfWork(connection),
                users["reviewer"],
                request["id"],
                {
                    "decision": "approve",
                    "reason": "현재 정책 충돌 확인",
                    "expected_policy_version": request["policy_version"],
                },
                decision_authorizer=lambda _request: None,
            )
    assert error.value.status == 409


def test_transcript_rejection_preserves_current_recording_restrictions(
    classification_case,
):
    engine, users, _ = classification_case
    recording_id, transcript_id = _transcript_with_recording(engine, users)
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        request = uow.add(
            "classification_requests",
            resource_type="transcript",
            resource_id=transcript_id,
            requested_by=users["author"],
            requested_classification="L3",
            requested_owner_only_read=False,
            requested_sole_viewer_user_id=None,
            previous_policy=asdict(
                PolicySnapshot("transcript", transcript_id, "L1", "confirmed")
            ),
            expected_policy_version=2,
            status="pending",
            reason="전사 등급 변경 요청",
            decision_due_at=uow.timestamp + timedelta(hours=24),
            decided_by=None,
            decision_reason=None,
            decided_at=None,
        )
        save_policy(
            uow,
            PolicySnapshot(
                "transcript", transcript_id, "L3", "confirmed", policy_version=2
            ),
            users["author"],
        )

    with engine.begin() as connection:
        save_policy(
            UnitOfWork(connection),
            PolicySnapshot(
                "recording", recording_id, "L3", "confirmed", True, users["author"], 2
            ),
            users["author"],
        )
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        result = decide_policy_request(
            uow,
            users["reviewer"],
            request["id"],
            {"decision": "reject", "reason": "반려", "expected_policy_version": 2},
            decision_authorizer=lambda _request: None,
        )
        policy = effective_policy(uow, "transcript", transcript_id)
        audit = uow.one(
            "classification_audit_events",
            request_id=request["id"],
            event_type="rejected",
        )

    assert result["status"] == "rejected"
    assert policy.classification == "L3"
    assert policy.owner_only_read is True
    assert policy.sole_viewer_user_id == users["author"]
    assert authorize_policy(policy, users["author"], "read") is True
    assert authorize_policy(policy, users["reviewer"], "read") is False
    assert audit["after_policy"]["owner_only_read"] is True
    assert audit["after_policy"]["sole_viewer_user_id"] == users["author"]


def test_concurrent_source_strengthening_is_serialized_before_rejection(
    classification_case, monkeypatch
):
    engine, users, source_document_id = classification_case
    _init(engine, users["author"], source_document_id)
    report_id = _report_with_source(engine, users, source_document_id)
    with engine.begin() as connection:
        request = request_policy_change(
            UnitOfWork(connection),
            users["author"],
            "report",
            report_id,
            _body(1, "L3"),
        )

    source_locked = Event()
    allow_source_commit = Event()
    rejection_reached_inputs = Event()
    original_lock_inputs = classification_changes.lock_policy_input_graph

    def observe_rejection_lock(uow, resource_type, resource_id):
        if resource_type == "report" and resource_id == report_id:
            rejection_reached_inputs.set()
        return original_lock_inputs(uow, resource_type, resource_id)

    monkeypatch.setattr(
        classification_changes, "lock_policy_input_graph", observe_rejection_lock
    )

    def strengthen_source():
        with engine.begin() as connection:
            uow = UnitOfWork(connection)
            request_policy_change(
                uow,
                users["author"],
                "document",
                source_document_id,
                _body(1, "L3", owner_only_read=True),
            )
            source_locked.set()
            assert allow_source_commit.wait(timeout=5)

    def reject_change():
        with engine.begin() as connection:
            return decide_policy_request(
                UnitOfWork(connection),
                users["reviewer"],
                request["id"],
                {
                    "decision": "reject",
                    "reason": "반려",
                    "expected_policy_version": 2,
                },
                decision_authorizer=lambda _request: None,
            )

    with ThreadPoolExecutor(max_workers=2) as workers:
        source_future = workers.submit(strengthen_source)
        assert source_locked.wait(timeout=5)
        rejection_future = workers.submit(reject_change)
        assert rejection_reached_inputs.wait(timeout=5)
        try:
            with pytest.raises(FutureTimeoutError):
                rejection_future.result(timeout=0.15)
        finally:
            allow_source_commit.set()
        source_future.result(timeout=5)
        result = rejection_future.result(timeout=5)

    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        policy = effective_policy(uow, "report", report_id)
        audit = uow.one(
            "classification_audit_events",
            request_id=request["id"],
            event_type="rejected",
        )

    assert result["status"] == "rejected"
    assert policy.classification == "L3"
    assert policy.owner_only_read is True
    assert policy.sole_viewer_user_id == users["author"]
    assert policy.reassessment_state == "pending"
    ready_policy = replace(policy, reassessment_state="ready")
    assert authorize_policy(ready_policy, users["author"], "read") is True
    assert authorize_policy(ready_policy, users["reviewer"], "read") is False
    assert audit["after_policy"]["owner_only_read"] is True
    assert audit["after_policy"]["sole_viewer_user_id"] == users["author"]
