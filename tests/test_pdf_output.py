import os
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4

from app.modules.delivery.service import frozen_file_refs, render_send
from app.modules.report import service as report
from app.modules.report.renderer import PdfRenderer
from app.modules.report.service import project_output
from app.modules.review import service as review
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import LocalStorage


def korean_font_paths() -> tuple[str, str]:
    regular = os.environ.get(
        "PDF_FONT_REGULAR", "/usr/share/fonts/truetype/nanum/NanumGothic.ttf"
    )
    bold = os.environ.get(
        "PDF_FONT_BOLD", "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"
    )
    if not os.path.exists(regular) or not os.path.exists(bold):
        pytest.fail("PDF_FONT_REGULAR와 PDF_FONT_BOLD에 한글 글꼴 경로를 지정하세요.")
    return regular, bold


def test_한글_표_다페이지_pdf는_a4와_각_페이지_작성자를_포함한다():
    regular, bold = korean_font_paths()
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
        assert "김 보고서 작성자" in text
        assert "항목" in text or "구분" in text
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
    regular, bold = korean_font_paths()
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
    regular, bold = korean_font_paths()
    renderer = PdfRenderer(regular, bold)
    storage = LocalStorage(tmp_path)
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    app = SimpleNamespace(renderer=renderer, storage=storage)
    owner_id, reviewer_id, recipient_id = (str(uuid4()) for _ in range(3))
    workflow_id, run_id, report_id, revision_id = (str(uuid4()) for _ in range(4))

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        for user_id, name, email in (
            (owner_id, "김 보고서 작성자", "owner@example.test"),
            (reviewer_id, "이 독립 검토자", "reviewer@example.test"),
            (recipient_id, "박 수신자", "recipient@example.test"),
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
        u.add("workflows", id=workflow_id, owner_id=owner_id, start_key=str(uuid4()))
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            kind="manual",
            status="editing",
            settings_snapshot={"reviewer_id": reviewer_id},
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
                }
            ],
            "followups": [],
        }
        recipient = {
            "email": "recipient@example.test",
            "address_kind": "to",
            "visible_section_ids": ["public-section"],
            "attachment_ref_ids": [],
            "recipient_role": "recipient",
            "required_recipient": True,
            "visible_followup_keys": [],
            "visible_assignee_keys": [],
            "visible_deadline_keys": [],
            "visible_source_ref_keys": [],
            "visible_recipient_emails": [],
        }
        config = {
            "recipients": [recipient],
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
        approval, _, _, _ = review.freeze_approval(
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
        review.finish_approval(
            u,
            approval,
            u.get("report_revisions", revision_id),
            u.get("reports", report_id),
            u.get("review_requests", review_summary["id"]),
        )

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
        delivered_files = frozen_file_refs(u, approval["id"], "full")
        email_data = render_send(
            storage,
            {
                "message_id": str(uuid4()),
                "sender_email": "owner@example.test",
                "recipients": [
                    {"address_kind": "to", "email": "recipient@example.test"}
                ],
                "files": delivered_files,
            },
        )

    engine.dispose()
    email = BytesParser(policy=policy.default).parsebytes(email_data)
    delivered_pdf = next(part for part in email.iter_attachments()).get_payload(
        decode=True
    )

    assert full_output["id"] == frozen_file["output_id"]
    assert (
        frozen_file["frozen_sha256"]
        == blob["sha256"]
        == sha256(delivered_pdf).hexdigest()
    )
    assert frozen_file["frozen_size"] == blob["size_bytes"] == len(delivered_pdf)
    parsed_pdf = PdfReader(BytesIO(delivered_pdf))
    assert "김 보고서 작성자" in parsed_pdf.pages[0].extract_text()
