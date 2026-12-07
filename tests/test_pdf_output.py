from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics

from app.core.exceptions import AppError
from app.modules.delivery import service as delivery
from app.modules.delivery.service import render_send
from app.modules.report import service as report
from app.modules.report.renderer import PdfRenderer
from app.modules.report.service import project_output
from app.modules.review import service as review
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import LocalStorage
from app.use_cases.delivery_flow import confirm as confirm_receipt
from app.use_cases.delivery_flow import finalize_send
from app.use_cases.review_flow import approve as approve_report
from tests.fixtures.pdf_fonts import nanum_font_paths
from tests.fixtures.template_assets import seed_template_assets


def test_한글_표_다페이지_pdf는_a4와_각_페이지_작성자를_포함한다():
    regular, bold = nanum_font_paths()
    renderer = PdfRenderer(regular, bold)
    rows = [
        [
            f"항목 {number}",
            f"긴 설명 {number}: " + "업무 진행 상황과 검토 결과를 기록합니다. " * 5,
        ]
        for number in range(1, 91)
    ]
    data = renderer.render(
        "한글 보고서 제목",
        {
            "sections": [
                {
                    "order": 1,
                    "title": "표와 긴 문장",
                    "text": "검토자가 확인할 한글 문장입니다. " * 30,
                    "tables": [{"headers": ["구분", "상세 내용"], "rows": rows}],
                }
            ],
            "followups": [],
        },
        "김 보고서 작성자",
    )

    pdf = PdfReader(BytesIO(data))
    assert len(pdf.pages) > 1
    assert all(
        abs(float(page.mediabox.width) - A4[0]) < 1
        and abs(float(page.mediabox.height) - A4[1]) < 1
        for page in pdf.pages
    )
    for page in pdf.pages:
        text = page.extract_text()
        assert "작성자: 김 보고서 작성자" in text
        assert "항목" in text or "구분" in text
        positions = []
        page.extract_text(
            visitor_text=lambda text, cm, tm, _font, _size: positions.append(
                (text, cm[4] + tm[4], cm[5] + tm[5])
            )
        )
        watermark = [p for p in positions if "작성자:" in p[0]]
        content = [p for p in positions if p[0].strip() and "작성자:" not in p[0]]
        assert len(watermark) == 1
        _, watermark_x, watermark_y = watermark[0]
        watermark_right = watermark_x + pdfmetrics.stringWidth(
            "작성자: 김 보고서 작성자", "HaejwoRegular", 9
        )
        assert abs(watermark_right - (float(page.mediabox.width) - 18 * mm)) < 2
        assert 10 < watermark_y < 55
        assert min(p[2] for p in content) > watermark_y + 10
    combined = "\n".join(page.extract_text() for page in pdf.pages)
    assert "한글 보고서 제목" in combined
    assert "항목 90" in combined


def test_참조자_pdf_projection은_비공개_정보를_제외한다():
    body = {
        "sections": [
            {
                "id": "visible",
                "order": 1,
                "title": "공개 내용",
                "text": "수신자가 볼 내용",
                "source_refs": [],
                "tables": [],
            },
            {
                "id": "private",
                "order": 2,
                "title": "비공개 제목: 내부 예산",
                "text": "비공개 본문: 987654",
                "source_refs": [],
                "tables": [],
            },
        ],
        "followups": [
            {
                "action_key": "private-action",
                "description": "비공개 후속 업무: 민감 조치",
                "assignee_id": None,
                "deadline_at": "2099-01-01",
                "source_refs": [],
            }
        ],
    }
    recipient = {
        "visible_section_ids": ["visible"],
        "visible_followup_keys": [],
        "visible_source_ref_keys": [],
    }

    projected = project_output(None, body, recipient)
    rendered_text = repr(projected)
    regular, bold = nanum_font_paths()
    pdf = PdfReader(
        BytesIO(
            PdfRenderer(regular, bold).render("참조 보고서", projected, "김 작성자")
        )
    )
    pdf_text = "\n".join(page.extract_text() for page in pdf.pages)

    assert "공개 내용" in rendered_text
    assert "비공개" not in rendered_text
    assert "987654" not in rendered_text
    assert "2099-01-01" not in rendered_text
    assert "수신자가 볼 내용" in pdf_text
    assert "비공개" not in pdf_text
    assert "987654" not in pdf_text
    assert "2099-01-01" not in pdf_text
    assert all("비공개" not in (value or "") for value in pdf.metadata.values())


def test_postgresql_검토_승인_pdf는_전달_시_같은_바이트를_사용한다(
    postgres_database_url, tmp_path
):
    regular, bold = nanum_font_paths()
    renderer = PdfRenderer(regular, bold)
    storage = LocalStorage(tmp_path)
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    app = SimpleNamespace(
        renderer=renderer,
        storage=storage,
        config=SimpleNamespace(max_report_recipients=50),
    )
    owner_id, reviewer_id, recipient_id = (str(uuid4()) for _ in range(3))
    second_recipient_id = str(uuid4())
    workflow_id, run_id, report_id, revision_id = (str(uuid4()) for _ in range(4))

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        for user_id, name, email in (
            (owner_id, "김 보고서 작성자", "owner@example.test"),
            (reviewer_id, "이 독립 검토자", "reviewer@example.test"),
            (recipient_id, "박 수신자", "recipient@example.test"),
            (second_recipient_id, "정 수신자", "second-recipient@example.test"),
        ):
            u.add(
                "users",
                id=user_id,
                google_sub=f"pdf-test-{user_id}",
                email=email,
                display_name=name,
                status="active",
                state_version=0,
            )
        u.add(
            "integrations",
            user_id=owner_id,
            provider="google",
            account_ref="pdf-test-google-sub",
            granted_scopes=["gmail_send"],
            encrypted_credentials={"fixture": True},
            status="active",
        )
        template_id = seed_template_assets(u, storage)
        u.add("workflows", id=workflow_id, owner_id=owner_id, start_key=str(uuid4()))
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            kind="manual",
            status="editing",
            settings_snapshot={"reviewer_id": reviewer_id},
            template_id=template_id,
            period_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
            period_end=datetime(2026, 1, 2, tzinfo=timezone.utc),
            state_version=1,
        )
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        body = {
            "sections": [
                {
                    "id": "public-section",
                    "order": 1,
                    "title": "승인 본문",
                    "text": "검토 후 고정된 한글 PDF입니다.",
                    "source_refs": [],
                    "tables": [],
                },
                {
                    "id": "recipient-a-private",
                    "order": 2,
                    "title": "수신자 A 전용",
                    "text": "RECIPIENT_A_PRIVATE_CONTENT",
                    "source_refs": [],
                    "tables": [],
                },
                {
                    "id": "recipient-b-private",
                    "order": 3,
                    "title": "수신자 B 전용",
                    "text": "RECIPIENT_B_PRIVATE_CONTENT",
                    "source_refs": [],
                    "tables": [],
                },
            ],
            "followups": [
                {
                    "action_key": "verify-delivery",
                    "description": "지정 수신자에게 전달됐는지 확인",
                    "assignee_id": second_recipient_id,
                    "deadline_at": None,
                    "conditions": {
                        "description": "승인된 Gmail 발송 접수 확인",
                        "required_information": [],
                        "allow_links": False,
                        "rule_key": "gmail_send",
                        "rule_parameters": {
                            "recipient_email": "second-recipient@example.test"
                        },
                    },
                    "judge_id": reviewer_id,
                    "source_refs": [],
                },
                {
                    "action_key": "confirm-receipt",
                    "description": "지정 수신자가 직접 확인했는지 확인",
                    "assignee_id": second_recipient_id,
                    "deadline_at": None,
                    "conditions": {
                        "description": "전달 당시 가입된 수신자의 명시 확인",
                        "required_information": [],
                        "allow_links": False,
                        "rule_key": "receipt_confirmation",
                        "rule_parameters": {
                            "recipient_email": "second-recipient@example.test",
                            "recipient_user_id": second_recipient_id,
                        },
                    },
                    "judge_id": reviewer_id,
                    "source_refs": [],
                },
            ],
        }
        recipient = {
            "email": "recipient@example.test",
            "address_kind": "to",
            "visible_section_ids": ["public-section"],
            "attachment_ref_ids": [],
            "recipient_role": "reference",
            "required_recipient": False,
            "visible_followup_keys": [],
            "visible_assignee_keys": [],
            "visible_deadline_keys": [],
            "visible_source_ref_keys": [],
            "visible_recipient_emails": [],
        }
        recipient_b = {
            **recipient,
            "email": "second-recipient@example.test",
            "recipient_role": "recipient",
            "required_recipient": True,
            "address_kind": "cc",
            "visible_section_ids": ["public-section", "recipient-b-private"],
        }
        recipient["visible_section_ids"] = [
            "public-section",
            "recipient-a-private",
        ]
        config = {
            "recipients": [recipient, recipient_b],
            "attachment_ref_ids": [],
            "output_format": "pdf",
            "output_source_ids": [],
        }
        u.add(
            "report_revisions",
            id=revision_id,
            owner_id=owner_id,
            workflow_id=workflow_id,
            report_id=report_id,
            run_id=run_id,
            version_no=1,
            title="승인된 보고서",
            template_id=template_id,
            body=body,
            source_refs=[],
            delivery_config=config,
            created_by=owner_id,
        )
        u.change("reports", {"id": report_id}, latest_revision_id=revision_id)
        u.add("active_slots", owner_id=owner_id, run_id=run_id, acquired_at=u.timestamp)
        u.add(
            "review_assignments",
            workflow_id=workflow_id,
            reviewer_id=reviewer_id,
            assigned_by=owner_id,
            assigned_at=u.timestamp,
        )

        report.prepare_job(u, {"target_id": revision_id}, app)
        output_ids = [
            row["id"] for row in u.rows("report_outputs", revision_id=revision_id)
        ]
        review_summary, _, _, _ = review.request_review(
            u,
            owner_id,
            {"expected_revision_id": revision_id, "output_ids": output_ids},
            {"report_id": report_id},
            {},
            app,
        )
        review_request = u.get("review_requests", review_summary["id"])
        approve_report(
            u,
            reviewer_id,
            {
                "expected_revision_id": revision_id,
                "expected_config_digest": review_request["config_digest"],
            },
            {"review_id": review_summary["id"]},
            {},
            app,
        )
        approval = u.one("approvals", review_request_id=review_summary["id"])
        for original in u.rows("report_template_assets", template_id=template_id):
            storage.delete(original["object_key"])
        assert report.prepare_job(u, {"target_id": revision_id}, app) == revision_id
        assert {
            row["id"] for row in u.rows("report_outputs", revision_id=revision_id)
        } == set(output_ids)
        full_output = u.one(
            "report_outputs", revision_id=revision_id, audience_key="full"
        )
        output_ref = u.get("file_refs", full_output["file_ref_id"])
        blob = u.get("file_blobs", output_ref["blob_id"])
        frozen_file = u.one(
            "approval_files",
            approval_id=approval["id"],
            audience_key="full",
            role="pdf",
        )
        full_files = delivery.frozen_file_refs(u, approval["id"], "full")
        full_pdf = delivery.read_snapshot(storage, full_files[0][2])
        messages = u.rows("delivery_messages", approval_id=approval["id"])
        sent = {}
        tampered_message = messages[0]
        tampered_job = u.one(
            "jobs", kind="send_message", target_id=tampered_message["id"]
        )
        tampered_recipient = u.one(
            "delivery_recipients", message_id=tampered_message["id"]
        )
        original_email = tampered_recipient["email"]
        u.change(
            "delivery_recipients",
            {"id": tampered_recipient["id"]},
            email="attacker@example.net",
        )
        with pytest.raises(AppError) as error:
            delivery.send_snapshot(u, tampered_job)
        assert error.value.info["code"] == "APPROVAL_OUTPUT_MISMATCH"
        u.change(
            "delivery_recipients",
            {"id": tampered_recipient["id"]},
            email=original_email,
        )
        for message in messages:
            job = u.one("jobs", kind="send_message", target_id=message["id"])
            snapshot = delivery.send_snapshot(u, job)
            email_data = render_send(storage, snapshot)
            sent[message["audience_key"]] = (snapshot, email_data)

        # 실제 전달 완료 경로가 독립 승인에 고정된 업무만 활성화하는지 확인한다.
        assert u.rows("evidence_tasks", approval_id=approval["id"]) == []
        recipient_message = next(
            message
            for message in messages
            if u.one("delivery_recipients", message_id=message["id"])["email"]
            == "recipient@example.test"
        )
        recipient_row = u.one("delivery_recipients", message_id=recipient_message["id"])
        recipient_job = u.one(
            "jobs", kind="send_message", target_id=recipient_message["id"]
        )
        finalize_send(
            u,
            recipient_job,
            app,
            "provider-reference-accepted",
            {recipient_row["id"]: None},
        )
        assert u.rows("evidence_tasks", approval_id=approval["id"]) == []

        assignee_message = next(
            message
            for message in messages
            if u.one("delivery_recipients", message_id=message["id"])["email"]
            == "second-recipient@example.test"
        )
        assignee_row = u.one("delivery_recipients", message_id=assignee_message["id"])
        assignee_job = u.one(
            "jobs", kind="send_message", target_id=assignee_message["id"]
        )
        u.change(
            "delivery_messages",
            {"id": assignee_message["id"]},
            status="unknown",
            provider_message_id=None,
        )
        assert u.rows("evidence_tasks", approval_id=approval["id"]) == []
        finalize_send(
            u,
            assignee_job,
            app,
            "provider-assignee-accepted",
            {assignee_row["id"]: second_recipient_id},
        )
        evidence_task = u.one(
            "evidence_tasks",
            approval_id=approval["id"],
            action_key="verify-delivery",
        )
        evidence_decision = u.one("evidence_decisions", task_id=evidence_task["id"])
        receipt_task = u.one(
            "evidence_tasks", approval_id=approval["id"], action_key="confirm-receipt"
        )
        assert receipt_task["status"] == "waiting"
        confirmed_receipt = confirm_receipt(
            u,
            second_recipient_id,
            {},
            {"recipient_id": assignee_row["id"]},
            {},
            app,
        )
        receipt_task = u.get("evidence_tasks", receipt_task["id"])
        receipt_decision = u.one("evidence_decisions", task_id=receipt_task["id"])
        receipt_record = u.one("receipts", recipient_id=assignee_row["id"])
        evidence_flow_facts = {
            "approval_id": approval["id"],
            "revision_id": revision_id,
            "message_id": assignee_message["id"],
            "task": evidence_task,
            "decision": evidence_decision,
            "receipt_task": receipt_task,
            "receipt_decision": receipt_decision,
            "receipt": confirmed_receipt,
            "receipt_record_id": receipt_record["id"],
            "receipt_recipient_id": assignee_row["id"],
        }
        recipient_outputs = {
            row["audience_key"]: row
            for row in u.rows("report_outputs", revision_id=revision_id)
            if row["audience_key"] != "full"
        }
        frozen_outputs = {
            row["audience_key"]: row
            for row in u.rows("approval_files", approval_id=approval["id"])
            if row["role"] == "pdf" and row["audience_key"] != "full"
        }
        recipient_blob_facts = {}
        for key, output in recipient_outputs.items():
            ref = u.get("file_refs", output["file_ref_id"])
            recipient_blob = u.get("file_blobs", ref["blob_id"])
            recipient_blob_facts[key] = (
                recipient_blob["sha256"],
                recipient_blob["size_bytes"],
            )

    engine.dispose()
    assert (
        evidence_flow_facts["task"]["approval_id"] == evidence_flow_facts["approval_id"]
    )
    assert (
        evidence_flow_facts["task"]["revision_id"] == evidence_flow_facts["revision_id"]
    )
    assert (
        evidence_flow_facts["task"]["activated_by_message_id"]
        == evidence_flow_facts["message_id"]
    )
    assert (
        evidence_flow_facts["decision"]["message_id"]
        == evidence_flow_facts["message_id"]
    )
    assert evidence_flow_facts["decision"]["outcome"] == "satisfied"
    assert evidence_flow_facts["receipt_task"]["status"] == "satisfied"
    assert (
        evidence_flow_facts["receipt_decision"]["receipt_id"]
        == evidence_flow_facts["receipt_record_id"]
    )
    assert (
        evidence_flow_facts["receipt"]["recipient_id"]
        == evidence_flow_facts["receipt_recipient_id"]
    )
    assert evidence_flow_facts["receipt"]["confirmed_at"] is not None
    assert full_output["id"] == frozen_file["output_id"]
    assert frozen_file["frozen_sha256"] == blob["sha256"]
    assert frozen_file["frozen_size"] == blob["size_bytes"]
    assert sha256(full_pdf).hexdigest() == frozen_file["frozen_sha256"]
    assert len(full_pdf) == frozen_file["frozen_size"]
    full_text = "\n".join(
        page.extract_text() for page in PdfReader(BytesIO(full_pdf)).pages
    )
    assert "작성자: 김 보고서 작성자" in full_text
    assert "RECIPIENT_A_PRIVATE_CONTENT" in full_text
    assert "RECIPIENT_B_PRIVATE_CONTENT" in full_text
    assert len(sent) == 2
    assert set(sent) == set(recipient_outputs) == set(frozen_outputs)
    for key, (_snapshot, email_data) in sent.items():
        email = BytesParser(policy=policy.default).parsebytes(email_data)
        delivered_pdf = next(part for part in email.iter_attachments()).get_payload(
            decode=True
        )
        approved = frozen_outputs[key]
        output = recipient_outputs[key]
        pdf = PdfReader(BytesIO(delivered_pdf))
        text = "\n".join(page.extract_text() for page in pdf.pages)
        assert approved["output_id"] == output["id"]
        assert approved["frozen_sha256"] == sha256(delivered_pdf).hexdigest()
        assert approved["frozen_size"] == len(delivered_pdf)
        assert recipient_blob_facts[key] == (
            approved["frozen_sha256"],
            approved["frozen_size"],
        )
        approved_recipients = [
            recipient
            for recipient in approval["snapshot"]["delivery_config"]["recipients"]
            if report.audience(recipient) == key
        ]
        for address_kind, header in (("to", "To"), ("cc", "Cc")):
            actual_addresses = sorted(
                address
                for _, address in getaddresses(
                    [str(value) for value in email.get_all(header, [])]
                )
            )
            approved_addresses = sorted(
                recipient["email"]
                for recipient in approved_recipients
                if recipient["address_kind"] == address_kind
            )
            assert actual_addresses == approved_addresses
        delivered_addresses = [
            address
            for header in ("To", "Cc")
            for _, address in getaddresses(
                [str(value) for value in email.get_all(header, [])]
            )
        ]
        assert len(delivered_addresses) == 1
        assert "작성자: 김 보고서 작성자" in text
        assert "검토 후 고정된 한글 PDF입니다." in text
        if delivered_addresses[0] == "recipient@example.test":
            assert "RECIPIENT_A_PRIVATE_CONTENT" in text
            assert "RECIPIENT_B_PRIVATE_CONTENT" not in text
        else:
            assert "RECIPIENT_B_PRIVATE_CONTENT" in text
            assert "RECIPIENT_A_PRIVATE_CONTENT" not in text
        body = email.get_body(preferencelist=("plain",)).get_content()
        assert "RECIPIENT_A_PRIVATE_CONTENT" not in body
        assert "RECIPIENT_B_PRIVATE_CONTENT" not in body
