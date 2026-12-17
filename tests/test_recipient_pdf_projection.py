"""수신자별 PDF 투영과 파일 식별을 검증한다."""

from copy import deepcopy
from hashlib import sha256
from io import BytesIO

from pypdf import PdfReader

from app.modules.report import service as report
from app.platform.database.store import UnitOfWork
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
        for audience_key, _projection in snapshot["projections"]:
            if audience_key == "full":
                continue
            output = outputs[audience_key]
            file_ref = u.get("file_refs", output["file_ref_id"])
            blob = u.get("file_blobs", file_ref["blob_id"])
            data = runtime.storage.read(blob["object_key"])
            pdf_hashes[audience_key] = sha256(data).hexdigest()
            rendered[audience_key] = "\n".join(
                page.extract_text() or "" for page in PdfReader(BytesIO(data)).pages
            )
            filenames[audience_key] = file_ref["filename"]
            assert sha256(data).hexdigest() == blob["sha256"]

    [first_key, second_key] = [report.audience(recipient) for recipient in recipients]
    assert "처음 정식 저장된 내용" in rendered[first_key]
    assert "BL21_FINANCE_ONLY_8f27" not in rendered[first_key]
    assert "BL21_FINANCE_ONLY_8f27" in rendered[second_key]
    assert "처음 정식 저장된 내용" not in rendered[second_key]
    assert pdf_hashes[first_key] != pdf_hashes[second_key]
    assert len(set(filenames.values())) == 1
    assert all(
        address not in filename
        for address in recipient_addresses
        for filename in filenames.values()
    )
