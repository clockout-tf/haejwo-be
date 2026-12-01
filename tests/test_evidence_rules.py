"""후속 업무 증빙 규칙을 격리된 PostgreSQL에서 검증한다."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.exceptions import AppError
from app.modules.evidence import service as evidence
from app.modules.reminder import service as reminder
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.use_cases.delivery_flow import confirm as confirm_delivery
from app.use_cases.delivery_flow import judge as judge_evidence
from app.use_cases.delivery_flow import submit as submit_evidence


@pytest.fixture
def evidence_case(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    case = {name: str(uuid4()) for name in ("owner", "assignee", "outsider")}
    case.update({name: str(uuid4()) for name in ("workflow", "report", "revision")})
    case.update(
        {name: str(uuid4()) for name in ("review", "approval", "message", "task")}
    )
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        for role in ("owner", "assignee", "outsider"):
            u.add(
                "users",
                id=case[role],
                google_sub=f"evidence-{role}-{uuid4()}",
                email=f"{role}-{uuid4()}@example.test",
                display_name=role,
                status="active",
                state_version=1,
            )
        workflow = u.add(
            "workflows",
            id=case["workflow"],
            owner_id=case["owner"],
            start_key=str(uuid4()),
        )
        run = u.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=case["owner"],
            kind="initial",
            status="completed",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp.replace(year=u.timestamp.year + 1),
            state_version=1,
        )
        report = u.add(
            "reports",
            id=case["report"],
            workflow_id=workflow["id"],
            owner_id=case["owner"],
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            id=case["revision"],
            owner_id=case["owner"],
            workflow_id=workflow["id"],
            report_id=report["id"],
            run_id=run["id"],
            version_no=1,
            title="검증 보고서",
            body={"sections": [], "followups": []},
            source_refs=[],
            delivery_config={"recipients": []},
        )
        review = u.add(
            "review_requests",
            id=case["review"],
            revision_id=revision["id"],
            workflow_id=workflow["id"],
            reviewer_id=case["outsider"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            decided_at=u.timestamp,
            config_digest="test-digest",
        )
        approval = u.add(
            "approvals",
            id=case["approval"],
            review_request_id=review["id"],
            revision_id=revision["id"],
            reviewer_id=case["outsider"],
            approved_at=u.timestamp,
            snapshot={
                "body": {"followups": []},
                "delivery_config": {"recipients": []},
            },
            snapshot_sha256="test-sha256",
        )
        message = u.add(
            "delivery_messages",
            id=case["message"],
            approval_id=approval["id"],
            audience_key="full",
            message_key="full",
            status="accepted",
            provider_message_id="provider-message-1",
        )
        recipient = u.add(
            "delivery_recipients",
            message_id=message["id"],
            email="target@example.test",
            address_kind="to",
            audience_key="full",
            user_id_at_delivery=case["assignee"],
            delivery_roles={"recipient_role": "recipient", "required_recipient": True},
        )
        u.add(
            "evidence_tasks",
            id=case["task"],
            approval_id=approval["id"],
            action_key="followup-1",
            assignee_id=case["assignee"],
            judge_id=case["outsider"],
            conditions={
                "rule_key": "delivery",
                "allow_links": True,
                "required_information": [
                    {"key": "result_url", "required": True, "type": "url"}
                ],
                "rule_parameters": {
                    "require_link": True,
                    "require_description": True,
                },
            },
            status="waiting",
            revision_id=revision["id"],
            activated_by_message_id=message["id"],
            activated_at=u.timestamp,
        )
        case["recipient"] = recipient["id"]
    yield engine, case
    engine.dispose()


def test_담당자는승인버전에맞는필수정보를제출해야증빙을충족한다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        result, completed = evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": ["https://example.test/result"],
                "description": "결과를 전달했습니다.",
                "values": {"result_url": "https://example.test/result"},
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        assert result["task_id"] == case["task"]
        assert completed == [case["task"]]
        assert u.get("evidence_tasks", case["task"])["status"] == "satisfied"
        decision = u.one("evidence_decisions", task_id=case["task"])
        assert decision["mode"] == "rule"
        assert decision["outcome"] == "satisfied"


def test_증빙검토자는담당자대신증빙을제출할수없다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            evidence.submit(
                u,
                case["outsider"],
                {
                    "approval_id": case["approval"],
                    "links": [],
                    "description": None,
                    "values": {},
                },
                {"task_id": case["task"]},
                {},
                None,
            )
        assert error.value.status == 403
        assert not u.rows("evidence_submissions", task_id=case["task"])


def test_필수정보가빠진담당자제출은충족되지않는다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": ["https://example.test/result"],
                "description": "결과를 전달했습니다.",
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        assert u.get("evidence_tasks", case["task"])["status"] == "unsatisfied"
        decision = u.one("evidence_decisions", task_id=case["task"])
        assert decision["outcome"] == "unsatisfied"


def test_외부링크만으로Gmail송신증빙을충족하지않는다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "rule_key": "gmail_send",
                "rule_parameters": {"recipient_email": "target@example.test"},
            },
        )
        u.change(
            "delivery_messages",
            {"id": case["message"]},
            status="unknown",
            provider_message_id=None,
        )
        assert evidence.evaluate_system(u, case["approval"]) == []
        assert u.get("evidence_tasks", case["task"])["status"] == "waiting"


def test_지정대상에게접수된Gmail발송기록으로증빙을충족한다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "rule_key": "gmail_send",
                "rule_parameters": {"recipient_email": "target@example.test"},
            },
        )

        assert evidence.evaluate_system(u, case["approval"]) == [case["task"]]
        decision = u.one("evidence_decisions", task_id=case["task"])
        assert decision["message_id"] == case["message"]
        assert decision["outcome"] == "satisfied"


def test_송신증빙에명시된참조자에게접수된메일은증빙을충족한다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "rule_key": "gmail_send",
                "rule_parameters": {"recipient_email": "target@example.test"},
            },
        )
        u.change(
            "delivery_recipients",
            {"id": case["recipient"]},
            address_kind="cc",
            delivery_roles={"recipient_role": "reference", "required_recipient": False},
        )
        assert evidence.evaluate_system(u, case["approval"]) == [case["task"]]
        decision = u.one("evidence_decisions", task_id=case["task"])
        assert decision["message_id"] == case["message"]
        assert decision["outcome"] == "satisfied"


def test_다른승인버전의Gmail접수는증빙을충족하지않는다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "rule_key": "gmail_send",
                "rule_parameters": {"recipient_email": "target@example.test"},
            },
        )
        u.change("delivery_messages", {"id": case["message"]}, status="pending")
        other_revision = u.add(
            "report_revisions",
            owner_id=case["owner"],
            workflow_id=case["workflow"],
            report_id=case["report"],
            version_no=2,
            parent_revision_id=case["revision"],
            title="다른 승인 버전",
            body={"sections": [], "followups": []},
            source_refs=[],
            delivery_config={"recipients": []},
        )
        other_review = u.add(
            "review_requests",
            revision_id=other_revision["id"],
            workflow_id=case["workflow"],
            reviewer_id=case["outsider"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            decided_at=u.timestamp,
            config_digest="other-digest",
        )
        other_approval = u.add(
            "approvals",
            review_request_id=other_review["id"],
            revision_id=other_revision["id"],
            reviewer_id=case["outsider"],
            approved_at=u.timestamp,
            snapshot={"body": {"followups": []}},
            snapshot_sha256="other-sha256",
        )
        other_message = u.add(
            "delivery_messages",
            approval_id=other_approval["id"],
            audience_key="full",
            message_key="full",
            status="accepted",
            provider_message_id="other-provider-message",
        )
        u.add(
            "delivery_recipients",
            message_id=other_message["id"],
            email="target@example.test",
            address_kind="to",
            audience_key="full",
            delivery_roles={"recipient_role": "recipient", "required_recipient": True},
        )

        assert evidence.evaluate_system(u, case["approval"]) == []
        assert u.get("evidence_tasks", case["task"])["status"] == "waiting"


def test_지정수신자의해당전달건명시확인만증빙을충족한다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "rule_key": "receipt_confirmation",
                "rule_parameters": {
                    "recipient_email": "target@example.test",
                    "recipient_user_id": case["assignee"],
                },
            },
        )
        receipt = u.add(
            "receipts",
            recipient_id=case["recipient"],
            confirmed_at=u.timestamp,
        )
        assert evidence.evaluate_system(u, case["approval"]) == [case["task"]]
        decision = u.one("evidence_decisions", task_id=case["task"])
        assert decision["receipt_id"] == receipt["id"]


def test_일반열람은수신확인증빙을충족하지않는다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "rule_key": "receipt_confirmation",
                "rule_parameters": {
                    "recipient_email": "target@example.test",
                    "recipient_user_id": case["assignee"],
                },
            },
        )
        u.add("receipts", recipient_id=case["recipient"], viewed_at=u.timestamp)
        assert evidence.evaluate_system(u, case["approval"]) == []
        assert u.get("evidence_tasks", case["task"])["status"] == "waiting"


def test_수신증빙에명시된참조자의확인은증빙을충족한다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "rule_key": "receipt_confirmation",
                "rule_parameters": {
                    "recipient_email": "target@example.test",
                    "recipient_user_id": case["assignee"],
                },
            },
        )
        u.change(
            "delivery_recipients",
            {"id": case["recipient"]},
            address_kind="cc",
            delivery_roles={"recipient_role": "reference", "required_recipient": False},
        )
        receipt = u.add(
            "receipts",
            recipient_id=case["recipient"],
            confirmed_at=u.timestamp,
        )

        assert evidence.evaluate_system(u, case["approval"]) == [case["task"]]
        decision = u.one("evidence_decisions", task_id=case["task"])
        assert decision["receipt_id"] == receipt["id"]
        assert decision["outcome"] == "satisfied"


def test_수동증빙은담당자제출후배정된독립검토자가판정한다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                "description": "업무 결과 내용 확인",
                "required_information": [],
                "allow_links": False,
                "rule_key": "manual",
                "rule_parameters": {},
            },
        )

        submission, _ = evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": "작업 결과를 제출합니다.",
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )
        assert u.get("evidence_tasks", case["task"])["status"] == "in_review"

        decision, completed = evidence.judge(
            u,
            case["outsider"],
            {
                "submission_id": submission["id"],
                "outcome": "satisfied",
                "reason": "제출된 작업 결과를 확인했습니다.",
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        assert completed == [case["task"]]
        assert decision["mode"] == "human"
        assert decision["decided_by"] == case["outsider"]
        assert u.get("evidence_tasks", case["task"])["status"] == "satisfied"


def test_담당자는자기제출물을_독립판정할수없다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                "description": "업무 결과 내용 확인",
                "required_information": [],
                "allow_links": False,
                "rule_key": "manual",
                "rule_parameters": {},
            },
        )
        submission, _ = evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": "작업 결과를 제출합니다.",
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )
        with pytest.raises(AppError) as error:
            evidence.judge(
                u,
                case["assignee"],
                {
                    "submission_id": submission["id"],
                    "outcome": "satisfied",
                    "reason": "자기 판정 시도",
                },
                {"task_id": case["task"]},
                {},
                None,
            )

        assert error.value.info["code"] == "SELF_EVIDENCE_JUDGMENT"
        assert error.value.status == 403
        assert u.get("evidence_tasks", case["task"])["status"] == "in_review"
        assert u.rows("evidence_decisions", task_id=case["task"]) == []


def test_미충족_규칙증빙은독립검토자가충족으로바꿀수없다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        submission, _ = evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": None,
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        with pytest.raises(AppError) as error:
            judge_evidence(
                u,
                case["outsider"],
                {
                    "submission_id": submission["id"],
                    "outcome": "satisfied",
                    "reason": "조건 부족 자료를 임의 승인",
                },
                {"task_id": case["task"]},
                {},
                None,
            )

        assert error.value.info["code"] == "INVALID_STATE"
        assert error.value.status == 409
        assert u.get("evidence_tasks", case["task"])["status"] == "unsatisfied"
        decisions = u.rows("evidence_decisions", task_id=case["task"])
        assert len(decisions) == 1
        assert decisions[0]["outcome"] == "unsatisfied"


@pytest.mark.parametrize(
    "new_approval_version",
    [False, True],
    ids=["같은승인버전의다른업무", "같은업무의다른승인버전"],
)
def test_다른업무또는다른승인버전의제출물을현재업무판정에재사용할수없다(
    evidence_case, new_approval_version
):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        conditions = {
            "description": "내용 판단",
            "required_information": [],
            "allow_links": False,
            "rule_key": "manual",
            "rule_parameters": {},
        }
        if new_approval_version:
            original_revision = u.get("report_revisions", case["revision"])
            other_revision = u.add(
                "report_revisions",
                owner_id=case["owner"],
                workflow_id=case["workflow"],
                report_id=case["report"],
                run_id=original_revision["run_id"],
                version_no=2,
                title="검증 보고서 v2",
                body={"sections": [], "followups": []},
                source_refs=[],
                delivery_config={"recipients": []},
            )
            other_review = u.add(
                "review_requests",
                revision_id=other_revision["id"],
                workflow_id=case["workflow"],
                reviewer_id=case["outsider"],
                status="approved",
                assigned_at=u.timestamp,
                requested_at=u.timestamp,
                decided_at=u.timestamp,
                config_digest="test-digest-v2",
            )
            other_approval = u.add(
                "approvals",
                review_request_id=other_review["id"],
                revision_id=other_revision["id"],
                reviewer_id=case["outsider"],
                approved_at=u.timestamp,
                snapshot={
                    "body": {"followups": []},
                    "delivery_config": {"recipients": []},
                },
                snapshot_sha256="test-sha256-v2",
            )
            other_message = u.add(
                "delivery_messages",
                approval_id=other_approval["id"],
                audience_key="full",
                message_key="full",
                status="accepted",
                provider_message_id="provider-message-v2",
            )
            other_approval_id = other_approval["id"]
            other_revision_id = other_revision["id"]
            other_message_id = other_message["id"]
            other_action_key = "followup-1"
        else:
            other_approval_id = case["approval"]
            other_revision_id = case["revision"]
            other_message_id = case["message"]
            other_action_key = "followup-2"
        other_task = u.add(
            "evidence_tasks",
            approval_id=other_approval_id,
            action_key=other_action_key,
            assignee_id=case["assignee"],
            judge_id=case["outsider"],
            conditions=conditions,
            status="waiting",
            revision_id=other_revision_id,
            activated_by_message_id=other_message_id,
            activated_at=u.timestamp,
        )
        u.change("evidence_tasks", {"id": case["task"]}, conditions=conditions)
        submission, _ = evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": other_approval_id,
                "links": [],
                "description": "다른 후속 업무 결과",
                "values": {},
            },
            {"task_id": other_task["id"]},
            {},
            None,
        )
        evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": "현재 후속 업무 자료",
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        with pytest.raises(AppError) as error:
            evidence.judge(
                u,
                case["outsider"],
                {
                    "submission_id": submission["id"],
                    "outcome": "satisfied",
                    "reason": "다른 승인 버전의 제출물로 판정 시도",
                },
                {"task_id": case["task"]},
                {},
                None,
            )

        assert error.value.info["code"] == "RESOURCE_NOT_FOUND"
        assert u.get("evidence_tasks", case["task"])["status"] == "in_review"
        assert u.rows("evidence_decisions", task_id=case["task"]) == []


def test_수동증빙_충족시요청종료와예약알림취소가함께반영된다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                "description": "내용 판단",
                "required_information": [],
                "allow_links": False,
                "rule_key": "manual",
                "rule_parameters": {},
            },
        )
        request = reminder.create_request(
            u, case["assignee"], case["workflow"], "evidence", case["task"]
        )
        notification = u.add(
            "notification_deliveries",
            request_id=request["id"],
            channel="in_app",
            notification_key=f"evidence-test:{uuid4()}",
            status="pending",
            planned_at=u.timestamp,
        )
        submission, _ = evidence.submit(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": "검토 대상 자료",
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        judge_evidence(
            u,
            case["outsider"],
            {
                "submission_id": submission["id"],
                "outcome": "satisfied",
                "reason": "자료를 검토해 조건 충족 확인",
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        assert u.get("evidence_tasks", case["task"])["status"] == "satisfied"
        assert u.get("requests", request["id"])["status"] == "completed"
        assert (
            u.get("notification_deliveries", notification["id"])["status"]
            == "cancelled"
        )


def test_미충족_이전제출물은보완제출뒤독립판정에재사용할수없다(evidence_case):
    engine, case = evidence_case
    conditions = {
        "description": "담당자가 제출한 확인 자료 검토",
        "required_information": [
            {"key": "completion_ref", "required": True, "type": "string"}
        ],
        "allow_links": False,
        "rule_key": "manual",
        "rule_parameters": {},
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("evidence_tasks", {"id": case["task"]}, conditions=conditions)
        failed = submit_evidence(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": "확인 자료 제출",
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )
        failed_id = failed["id"]
        assert u.get("evidence_tasks", case["task"])["status"] == "unsatisfied"

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        valid = submit_evidence(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": "보완된 확인 자료 제출",
                "values": {"completion_ref": "업무 결과를 확인했습니다"},
            },
            {"task_id": case["task"]},
            {},
            None,
        )
        assert u.get("evidence_tasks", case["task"])["status"] == "in_review"

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            judge_evidence(
                u,
                case["outsider"],
                {
                    "submission_id": failed_id,
                    "outcome": "satisfied",
                    "reason": "미충족 이전 제출물 판정 시도",
                },
                {"task_id": case["task"]},
                {},
                None,
            )

        assert error.value.info["code"] == "INVALID_STATE"
        assert error.value.status == 409
        assert u.get("evidence_tasks", case["task"])["status"] == "in_review"
        decisions = u.rows("evidence_decisions", task_id=case["task"])
        assert len(decisions) == 1
        assert decisions[0]["submission_id"] == failed_id
        assert decisions[0]["outcome"] == "unsatisfied"

        judge_evidence(
            u,
            case["outsider"],
            {
                "submission_id": valid["id"],
                "outcome": "satisfied",
                "reason": "보완 자료 검토 완료",
            },
            {"task_id": case["task"]},
            {},
            None,
        )
        assert u.get("evidence_tasks", case["task"])["status"] == "satisfied"


def test_담당자제출의승인ID가현재업무와다르면거부한다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            submit_evidence(
                u,
                case["assignee"],
                {
                    "approval_id": str(uuid4()),
                    "links": [],
                    "description": "다른 승인 ID 사용 시도",
                    "values": {},
                },
                {"task_id": case["task"]},
                {},
                None,
            )

        assert error.value.info["code"] == "INVALID_STATE"
        assert error.value.status == 409
        assert u.rows("evidence_submissions", task_id=case["task"]) == []
        assert u.get("evidence_tasks", case["task"])["status"] == "waiting"


def _pending_notification(u, case, kind, subject):
    request = reminder.create_request(
        u, case["assignee"], case["workflow"], kind, subject
    )
    notification = u.add(
        "notification_deliveries",
        request_id=request["id"],
        channel="in_app",
        notification_key=f"evidence-flow-test:{uuid4()}",
        status="pending",
        planned_at=u.timestamp,
    )
    return request, notification


def test_Gmail증빙충족시요청완료와예약알림취소가반영된다(evidence_case):
    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "required_information": [],
                "rule_key": "gmail_send",
                "rule_parameters": {"recipient_email": "target@example.test"},
            },
        )
        request, notification = _pending_notification(u, case, "evidence", case["task"])

        submit_evidence(
            u,
            case["assignee"],
            {
                "approval_id": case["approval"],
                "links": [],
                "description": None,
                "values": {},
            },
            {"task_id": case["task"]},
            {},
            None,
        )

        assert u.get("evidence_tasks", case["task"])["status"] == "satisfied"
        assert u.get("requests", request["id"])["status"] == "completed"
        assert (
            u.get("notification_deliveries", notification["id"])["status"]
            == "cancelled"
        )


def test_수신확인증빙충족시요청완료와예약알림취소가반영된다(evidence_case):
    from app.platform.storage.files import grant

    engine, case = evidence_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                **u.get("evidence_tasks", case["task"])["conditions"],
                "required_information": [],
                "rule_key": "receipt_confirmation",
                "rule_parameters": {
                    "recipient_email": "target@example.test",
                    "recipient_user_id": case["assignee"],
                },
            },
        )
        request, notification = _pending_notification(u, case, "evidence", case["task"])
        second_request, second_notification = _pending_notification(
            u, case, "receipt", case["recipient"]
        )
        blob = u.add(
            "file_blobs",
            sha256="a" * 64,
            size_bytes=1,
            object_key=f"test/{uuid4()}.pdf",
            state="available",
        )
        ref = u.add(
            "file_refs",
            blob_id=blob["id"],
            owner_id=case["owner"],
            kind="report_output",
            resource_id=case["revision"],
            filename="approved.pdf",
            media_type="application/pdf",
            access_state="active",
        )
        u.add(
            "approval_files",
            approval_id=case["approval"],
            file_ref_id=ref["id"],
            audience_key="full",
            role="pdf",
            frozen_sha256=blob["sha256"],
            frozen_size=blob["size_bytes"],
        )
        grant(u, ref, case["assignee"], f"recipient:{case['recipient']}")
        u.add("receipts", recipient_id=case["recipient"])

        confirm_delivery(
            u,
            case["assignee"],
            {},
            {"recipient_id": case["recipient"]},
            {},
            None,
        )

        assert u.get("evidence_tasks", case["task"])["status"] == "satisfied"
        for completed_request, cancelled_notification in (
            (request, notification),
            (second_request, second_notification),
        ):
            assert u.get("requests", completed_request["id"])["status"] == "completed"
            assert (
                u.get("notification_deliveries", cancelled_notification["id"])["status"]
                == "cancelled"
            )
