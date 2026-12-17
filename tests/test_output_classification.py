from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.classification import (
    PolicySnapshot,
    authorize_policy,
    initialize_policy,
)
from app.modules.delivery import service as delivery_service
from app.modules.delivery import storage_jobs
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_classification_service",)


@pytest.mark.parametrize(
    ("classification", "confirmation_state"),
    [("L3", "confirmed"), ("L2", "unconfirmed")],
)
def test_메일_송신_준비에서_분류_거부면_외부_어댑터를_호출하지_않는다(
    monkeypatch, classification, confirmation_state
):
    import app.modules.classification as classification_module

    calls = []
    snapshot = {
        "report_id": "report-1",
        "message_id": "message-1",
        "recipients": [{"id": "recipient-1", "email": "internal@example.test"}],
    }
    monkeypatch.setattr(delivery_service, "send_snapshot", lambda *_: snapshot)
    monkeypatch.setattr(
        delivery_service, "active_user_by_email", lambda *_: {"id": "user-1"}
    )

    def deny_delivery_boundary(*args, **kwargs):
        calls.append((args[2], args[3], "export", args[4]))
        policy = PolicySnapshot(
            "report", "report-1", classification, confirmation_state
        )
        if not authorize_policy(policy, args[1], "export"):
            raise AppError("CLASSIFICATION_DENIED", 403)
        pytest.fail("민감 보고서의 외부 송신을 허용했습니다")

    monkeypatch.setattr(
        classification_module,
        "authorize_delivery_boundary",
        deny_delivery_boundary,
        raising=False,
    )
    monkeypatch.setattr(
        delivery_service,
        "reserve_send_capacity",
        lambda *_: pytest.fail("분류 거부 전에 송신 용량을 예약했습니다"),
    )
    adapter_calls = []
    app = SimpleNamespace(
        adapters=SimpleNamespace(send=lambda *_: adapter_calls.append(1))
    )

    with pytest.raises(AppError):
        delivery_service.prepare_send(
            object(),
            {"actor_user_id": "user-1"},
            app,
            snapshot=snapshot,
            mime=b"prepared message",
        )

    assert calls == [("report", "report-1", "export", ["user-1"])]
    assert adapter_calls == []


@pytest.mark.parametrize(
    ("classification", "confirmation_state"),
    [("L3", "confirmed"), ("L2", "unconfirmed")],
)
def test_외부_저장_준비에서_분류_거부면_외부_저장을_호출하지_않는다(
    monkeypatch, classification, confirmation_state
):
    import app.modules.classification as classification_module

    calls = []
    monkeypatch.setattr(
        storage_jobs,
        "setup",
        lambda *_: (
            {"id": "task-1"},
            {"id": "revision-1", "report_id": "report-1"},
            {"id": "source-1", "integration_id": "integration-1"},
        ),
    )
    monkeypatch.setattr(
        storage_jobs, "owned_file_ref", lambda *_: {"media_type": "application/pdf"}
    )
    monkeypatch.setattr(
        storage_jobs,
        "integration",
        lambda *_: {"id": "integration-1"},
    )

    def deny_export(*args):
        calls.append((args[2], args[3], args[4]))
        policy = PolicySnapshot(
            "report", "report-1", classification, confirmation_state
        )
        if not authorize_policy(policy, args[1], args[4]):
            raise AppError("CLASSIFICATION_DENIED", 403)
        pytest.fail("민감 보고서의 외부 저장을 허용했습니다")

    monkeypatch.setattr(
        classification_module, "authorize_resource_access", deny_export, raising=False
    )
    adapter_calls = []
    unit_of_work = SimpleNamespace(
        get=lambda *_args, **_kwargs: {
            "id": "item-1",
            "storage_task_id": "task-1",
            "status": "pending",
            "file_ref_id": "file-1",
        }
    )
    app = SimpleNamespace(
        adapters=SimpleNamespace(write_backup_file=lambda *_: adapter_calls.append(1))
    )

    with pytest.raises(AppError):
        storage_jobs.prepare_item(
            unit_of_work,
            {"actor_user_id": "user-1", "owner_id": "user-1"},
            app,
            "item-1",
            lambda *_: None,
        )

    assert calls == [("report", "report-1", "export")]
    assert adapter_calls == []


def test_보고서_PDF_DOCX_준비는_내부_출력_정책을_렌더링전에_검사한다(monkeypatch):
    import app.modules.classification as classification_module
    from app.modules.report.service import output_snapshot

    calls = []
    unit_of_work = SimpleNamespace(
        get=lambda table, resource_id: {
            "id": "revision-1",
            "report_id": "report-1",
        }
    )

    def deny_internal_output(u, actor_id, resource_type, resource_id):
        calls.append((u, actor_id, resource_type, resource_id))
        raise AppError("CLASSIFICATION_DENIED", 403)

    monkeypatch.setattr(
        classification_module,
        "authorize_internal_output",
        deny_internal_output,
        raising=False,
    )

    with pytest.raises(AppError):
        output_snapshot(
            unit_of_work,
            {"target_id": "revision-1", "actor_user_id": "reviewer-1"},
            10,
        )

    assert calls == [(unit_of_work, "reviewer-1", "report", "report-1")]


def test_승인_고정은_내부_출력_정책을_승인파일_생성전에_검사한다(monkeypatch):
    import app.modules.classification as classification_module
    from app.modules.review import service as review_service

    unit_of_work = object()
    report = {"id": "report-1"}
    monkeypatch.setattr(
        review_service,
        "approval_context",
        lambda *_args, **_kwargs: ({}, {}, report, []),
    )
    calls = []

    def deny_internal_output(u, actor_id, resource_type, resource_id):
        calls.append((u, actor_id, resource_type, resource_id))
        raise AppError("CLASSIFICATION_DENIED", 403)

    monkeypatch.setattr(
        classification_module,
        "authorize_internal_output",
        deny_internal_output,
        raising=False,
    )

    with pytest.raises(AppError):
        review_service.freeze_approval(
            unit_of_work, "reviewer-1", {}, {}, {}, SimpleNamespace()
        )

    assert calls == [(unit_of_work, "reviewer-1", "report", "report-1")]


def test_L2_내부와_외부_수신자가_섞이면_전체_메일_송신을_차단한다(
    classification_case, monkeypatch
):
    engine, users, _ = classification_case
    workflow_id, report_id = str(uuid4()), str(uuid4())
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add("workflows", id=workflow_id, owner_id=users["author"], start_key="test")
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=users["author"],
            known_max_version=0,
            state_version=1,
        )
        initialize_policy(u, "report", report_id, "L2", users["author"])
        recipients = [
            {"id": "recipient-internal", "email": "author@example.test"},
            {"id": "recipient-external", "email": "reviewer@example.test"},
        ]
        snapshot = {
            "report_id": report_id,
            "message_id": "message-1",
            "integration": {"id": "integration-1"},
            "recipients": recipients,
        }
        monkeypatch.setattr(delivery_service, "send_snapshot", lambda *_: snapshot)
        monkeypatch.setattr(
            delivery_service,
            "reserve_send_capacity",
            lambda *_: pytest.fail("수신 경계 확인 전에 송신을 예약했습니다"),
        )
        monkeypatch.setattr(
            delivery_service,
            "render_send",
            lambda *_: pytest.fail("수신 경계 확인 전에 메일을 렌더링했습니다"),
        )

        with pytest.raises(AppError) as error:
            delivery_service.prepare_send(
                u,
                {"actor_user_id": users["author"]},
                SimpleNamespace(),
                snapshot=snapshot,
                mime=b"approved email bytes",
            )

    assert error.value.info["code"] == "CLASSIFICATION_DENIED"


def test_L2_내부수신자만_있으면_actor_id가_비어도_메일준비를_허용한다(
    classification_case, monkeypatch
):
    engine, users, _ = classification_case
    workflow_id, report_id = str(uuid4()), str(uuid4())
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add("workflows", id=workflow_id, owner_id=users["author"], start_key="test")
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=users["author"],
            known_max_version=0,
            state_version=1,
        )
        initialize_policy(u, "report", report_id, "L2", users["author"])
        recipients = [{"id": "recipient-internal", "email": "author@example.test"}]
        snapshot = {
            "report_id": report_id,
            "message_id": "message-1",
            "integration": {"id": "integration-1"},
            "recipients": recipients,
        }
        updated = []
        monkeypatch.setattr(delivery_service, "send_snapshot", lambda *_: snapshot)
        monkeypatch.setattr(
            delivery_service,
            "reserve_send_capacity",
            lambda _u, integration, _message_id: integration,
        )
        monkeypatch.setattr(
            u,
            "change",
            lambda *args, **kwargs: updated.append((args, kwargs)),
        )

        integration, mime, members = delivery_service.prepare_send(
            u,
            {"owner_id": users["author"], "actor_user_id": None},
            SimpleNamespace(),
            snapshot=snapshot,
            mime=b"approved email bytes",
        )

    assert integration == snapshot["integration"]
    assert mime == b"approved email bytes"
    assert members == {"recipient-internal": users["author"]}
    assert len(updated) == 1
