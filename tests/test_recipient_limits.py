from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import Config
from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError
from app.modules.report import service as report_service
from app.modules.report import validate_recipients
from app.modules.review.service import check_config
from app.modules.settings import service as settings_service


def _recipients(count: int) -> list[dict[str, object]]:
    return [
        {
            "email": f"person-{index}@example.test",
            "address_kind": "to",
            "visible_section_ids": ["summary"],
            "attachment_ref_ids": [],
            "recipient_role": "recipient",
            "required_recipient": True,
            "visible_followup_keys": [],
            "visible_assignee_keys": [],
            "visible_deadline_keys": [],
            "visible_source_ref_keys": [],
            "visible_recipient_emails": [],
        }
        for index in range(count)
    ]


def test_수신자_50명은_허용하고_51명은_거절한다():
    validate_recipients(_recipients(50), limit=50)
    with pytest.raises(AppError) as error:
        validate_recipients(_recipients(51), limit=50)
    assert error.value.info["code"] == "VALIDATION_ERROR"
    assert error.value.status == 422


def test_계약의_완전한_수신자객체는_50명을허용하고_51명을거절한다():
    schema = SCHEMAS["DeliveryConfig"]["properties"]["recipients"]
    validate(schema, _recipients(50))
    with pytest.raises(AppError) as error:
        validate(schema, _recipients(51))
    assert error.value.info["code"] == "VALIDATION_ERROR"


def test_Config_수신자_상한은_1에서_50으로_제한한다():
    assert Config(_env_file=None, max_report_recipients=50).max_report_recipients == 50
    with pytest.raises(ValidationError):
        Config(_env_file=None, max_report_recipients=51)


def test_검토_요청과승인_공통설정검증은_51명에서_거절한다():
    app = SimpleNamespace(config=Config(_env_file=None))
    revision = {
        "delivery_config": {
            "recipients": _recipients(51),
            "attachment_ref_ids": [],
        }
    }
    with pytest.raises(AppError) as error:
        check_config(None, revision, app)
    assert error.value.info["code"] == "VALIDATION_ERROR"


def test_초과수신자는_PDF_Job을_등록하지_않는다(monkeypatch):
    revision = {
        "id": "revision-id",
        "report_id": "report-id",
        "workflow_id": "workflow-id",
        "run_id": "run-id",
        "delivery_config": {"recipients": _recipients(51)},
    }
    unit_of_work = SimpleNamespace(
        get=lambda table, _identifier: {"latest_revision_id": "revision-id"}
    )
    app = SimpleNamespace(config=Config(_env_file=None))
    registered = []
    monkeypatch.setattr(
        report_service, "revision_access", lambda *args, **kwargs: revision
    )
    monkeypatch.setattr(
        report_service,
        "register_job",
        lambda *args, **kwargs: registered.append((args, kwargs)),
    )

    with pytest.raises(AppError) as error:
        report_service.prepare_outputs(
            unit_of_work,
            "owner-id",
            {"expected_revision_id": "revision-id"},
            {"revision_id": "revision-id"},
            {},
            app,
        )
    assert error.value.info["code"] == "VALIDATION_ERROR"
    assert registered == []


def test_정기보고_초과수신자는_최초검수성공을유지하고_자동출력을등록하지않는다(
    monkeypatch,
):
    run = {
        "id": "run-id",
        "status": "checking",
        "workflow_id": "workflow-id",
        "owner_id": "owner-id",
        "settings_snapshot": {"reviewer_id": "reviewer-id"},
    }
    revision = {
        "id": "revision-id",
        "body": {"sections": [], "followups": []},
        "source_refs": [],
        "delivery_config": {"recipients": _recipients(51)},
    }
    check_rows = []
    registered = []
    monkeypatch.setattr(report_service, "run_by_id", lambda *_args: run)
    monkeypatch.setattr(
        report_service,
        "workflow_by_id",
        lambda *_args: {"id": "workflow-id", "occurrence_id": "occurrence-id"},
    )
    monkeypatch.setattr(report_service, "resume_editing", lambda *_args: None)
    monkeypatch.setattr(
        report_service,
        "register_job",
        lambda *args, **kwargs: registered.append((args, kwargs)),
    )

    class UnitOfWork:
        def get(self, _table, _identifier):
            return revision

        def add(self, _table, **values):
            row = {"id": "check-id", **values}
            check_rows.append(row)
            return row

    check_id = report_service.check_job(
        UnitOfWork(),
        {
            "target_id": "revision-id",
            "run_id": "run-id",
            "input_ref": {},
            "id": "review-job-id",
            "ai_adapter_selected": True,
        },
        SimpleNamespace(config=Config(_env_file=None, max_report_recipients=50)),
        [],
    )

    assert check_id == "check-id"
    assert check_rows[0]["status"] == "succeeded"
    assert check_rows[0]["kind"] == "initial"
    assert registered == []


def test_설정저장은_실제수신자상한을적용한다(monkeypatch):
    owner_id = "owner-id"
    settings_row = {"settings_version": 1}
    monkeypatch.setattr(
        settings_service, "get_settings", lambda *_args: {"saved": True}
    )

    class UnitOfWork:
        def one(self, _table, **_kwargs):
            return settings_row

        def change(self, _table, _where, **values):
            settings_row.update(values)

    app = SimpleNamespace(config=Config(_env_file=None, max_report_recipients=2))
    payload = {
        "expected_settings_version": 1,
        "defaults": {"recipients": _recipients(3)},
    }
    with pytest.raises(AppError) as error:
        settings_service.update_settings(UnitOfWork(), owner_id, payload, {}, {}, app)
    assert error.value.info["code"] == "VALIDATION_ERROR"
    assert settings_row["settings_version"] == 1


def test_출력스냅샷은_PDF_렌더링전에_수신자수를_검증한다(monkeypatch):
    revision = {
        "delivery_config": {"recipients": _recipients(51)},
    }
    unit_of_work = SimpleNamespace(
        get=lambda _table, _identifier: revision,
    )
    monkeypatch.setattr(
        report_service,
        "user_by_id",
        lambda *_args: pytest.fail("수신자 검사 전에 출력 준비를 진행했습니다."),
    )
    with pytest.raises(AppError) as error:
        report_service.output_snapshot(
            unit_of_work,
            {"target_id": "revision-id"},
            max_recipients=50,
        )
    assert error.value.info["code"] == "VALIDATION_ERROR"
