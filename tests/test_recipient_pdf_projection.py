"""수신자별 PDF 투영과 파일 식별을 검증한다."""

from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

from pypdf import PdfReader

from app.modules.classification import initialize_policy
from app.modules.report import service as report
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref
from app.use_cases import review_flow
from app.workers.engine import execute
from tests.test_report_edit_conflicts import review_http_case  # noqa: F401


def test_수신자별_PDF는_허용된_섹션만_포함하고_파일명에_수신자정보를_넣지_않는다(
    review_http_case,  # noqa: F811
):
    runtime, seeded, _, _, _ = review_http_case
    owner = seeded["owner_id"]
    revision_id = seeded["revision_id"]
    recipient_addresses = ("finance-a@example.test", "finance-b@example.test")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.get("report_revisions", revision_id)
        body = deepcopy(revision["body"])
        body["sections"].append(
            {
                "id": "finance",
                "order": 2,
                "title": "재무 전용",
                "text": "BL21_FINANCE_ONLY_8f27",
                "source_refs": [],
                "tables": [],
            }
        )
        recipients = []
        for address, visible_section in zip(
            recipient_addresses, ("summary", "finance"), strict=True
        ):
            recipient = deepcopy(revision["delivery_config"]["recipients"][0])
            recipient["email"] = address
            recipient["visible_section_ids"] = [visible_section]
            recipients.append(recipient)
        config = deepcopy(revision["delivery_config"])
        config["recipients"] = recipients
        u.change(
            "report_revisions",
            {"id": revision_id},
            body=body,
            delivery_config=config,
        )

        job = {
            "target_id": revision_id,
            "actor_user_id": owner,
            "owner_id": owner,
            "owner_company_id": None,
        }
        report.prepare_job(u, job, runtime)
        snapshot = report.output_snapshot(u, job, runtime.config.max_report_recipients)
        outputs = {
            row["audience_key"]: row
            for row in u.rows(
                "report_outputs",
                revision_id=revision_id,
                config_digest=snapshot["config_digest"],
            )
        }
        rendered = {}
        pdf_hashes = {}
        filenames = {}
        pdf_metadata = {}
        for audience_key, _projection in snapshot["projections"]:
            if audience_key == "full":
                continue
            output = outputs[audience_key]
            file_ref = u.get("file_refs", output["file_ref_id"])
            blob = u.get("file_blobs", file_ref["blob_id"])
            data = runtime.storage.read(blob["object_key"])
            pdf_hashes[audience_key] = sha256(data).hexdigest()
            pdf = PdfReader(BytesIO(data))
            rendered[audience_key] = "\n".join(
                page.extract_text() or "" for page in pdf.pages
            )
            pdf_metadata[audience_key] = str(pdf.metadata)
            filenames[audience_key] = file_ref["filename"]
            assert sha256(data).hexdigest() == blob["sha256"]

    [first_key, second_key] = [report.audience(recipient) for recipient in recipients]
    assert "처음 정식 저장된 내용" in rendered[first_key]
    assert "BL21_FINANCE_ONLY_8f27" not in rendered[first_key]
    assert "BL21_FINANCE_ONLY_8f27" not in pdf_metadata[first_key]
    assert "BL21_FINANCE_ONLY_8f27" in rendered[second_key]
    assert "처음 정식 저장된 내용" not in pdf_metadata[second_key]
    assert "처음 정식 저장된 내용" not in rendered[second_key]
    assert pdf_hashes[first_key] != pdf_hashes[second_key]
    assert len(set(filenames.values())) == 1
    assert all(
        address not in filename
        and "BL21_FINANCE_ONLY_8f27" not in filename
        and "처음 정식 저장된 내용" not in filename
        and address not in rendered[key]
        and address not in pdf_metadata[key]
        for address in recipient_addresses
        for key, filename in filenames.items()
    )


def test_승인된_수신자의_첨부_고정참조가_설정범위와_다르면_발송하지_않는다(
    review_http_case,  # noqa: F811
):
    runtime, seeded, outputs, _, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        review_request = review_flow.request_review(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "output_ids": [output["id"] for output in outputs],
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )
    approval_response = post(
        "reviewer",
        f"/api/v1/review-requests/{review_request['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": review_request["config_digest"],
        },
        "approve-scope-mismatch",
    )
    assert approval_response.status_code == 201, approval_response.text
    approval = approval_response.json()["data"]
    [message_id] = approval["delivery_message_ids"]
    content = b"unexpected attachment outside approved recipient scope"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version_id = str(uuid4())
        owner_id = seeded["owner_id"]
        source_document = u.add(
            "documents",
            owner_id=owner_id,
            source_id=None,
            external_id=None,
            title="승인 범위 밖 첨부",
            latest_version_id=None,
            tracked=False,
        )
        initialize_policy(u, "document", source_document["id"], "L1", owner_id)
        file_ref = create_ref(
            u,
            runtime.storage,
            owner_id,
            "source",
            version_id,
            "unapproved.txt",
            "text/plain",
            content,
        )
        version = u.add(
            "document_versions",
            id=version_id,
            owner_id=owner_id,
            document_id=source_document["id"],
            version_no=1,
            file_ref_id=file_ref["id"],
            extracted_text="합성 첨부",
            extraction_metadata={},
        )
        u.change(
            "documents",
            {"id": source_document["id"]},
            latest_version_id=version["id"],
        )
        message = u.get("delivery_messages", message_id)
        u.add(
            "approval_files",
            approval_id=approval["id"],
            file_ref_id=file_ref["id"],
            source_version_id=version["id"],
            audience_key=message["audience_key"],
            role="attachment",
            frozen_sha256=sha256(content).hexdigest(),
            frozen_size=len(content),
        )
        [job] = u.rows("jobs", kind="send_message", target_id=message_id)

    assert not execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "ATTACHMENT_UNAVAILABLE"
        assert u.get("delivery_messages", message_id)["status"] != "accepted"
    mailbox = runtime.config.storage_dir.parent / "mailbox"
    assert not list(mailbox.glob("*.eml"))
