"""문서·보고서 버전 비교와 복원을 PostgreSQL에서 검증한다."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.document import service as document
from app.modules.document.extraction import txt_extract
from app.modules.report import service as report
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import (
    LocalStorage,
    prepare_object,
    read_snapshot,
    ref_snapshot,
)
from app.use_cases import review_flow
from app.use_cases.document_flow import diff_document as diff_document_use_case
from app.use_cases.report_flow import diff as diff_report_use_case
from scripts.seed import seed


@pytest.fixture
def history_case(postgres_database_url, tmp_path):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    storage = LocalStorage(tmp_path / "objects")
    values = {"engine": engine, "ids": ids, "storage": storage}
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        owner, outsider = ids["author"], ids["outsider"]
        doc_id, old_doc_version, latest_doc_version = (str(uuid4()) for _ in range(3))
        u.add(
            "documents",
            id=doc_id,
            owner_id=owner,
            title="원본 자료",
            latest_version_id=None,
            tracked=True,
            expires_at=u.timestamp + timedelta(days=90),
        )
        doc_versions = []
        for version_id, number, text, blocks in (
            (
                old_doc_version,
                1,
                "요약\n매출 100원\n종료",
                [
                    {"kind": "paragraph", "locator": "paragraph:1", "text": "요약"},
                    {
                        "kind": "paragraph",
                        "locator": "paragraph:2",
                        "text": "매출 100원",
                    },
                    {"kind": "paragraph", "locator": "paragraph:3", "text": "종료"},
                    {
                        "kind": "cell",
                        "locator": "table:1/row:1/column:1",
                        "row": 1,
                        "column": 1,
                        "text": "100",
                    },
                    {
                        "kind": "cell",
                        "locator": "table:1/row:1/column:2",
                        "row": 1,
                        "column": 2,
                        "text": "기존",
                    },
                    {
                        "kind": "cell",
                        "locator": "table:1/row:1/column:3",
                        "row": 1,
                        "column": 3,
                        "text": "삭제",
                    },
                ],
            ),
            (
                latest_doc_version,
                2,
                "종료\n매출 120원\n요약\n추가 문단 #2",
                [
                    {"kind": "paragraph", "locator": "paragraph:1", "text": "종료"},
                    {
                        "kind": "paragraph",
                        "locator": "paragraph:2",
                        "text": "매출 120원",
                    },
                    {"kind": "paragraph", "locator": "paragraph:3", "text": "요약"},
                    {
                        "kind": "paragraph",
                        "locator": "paragraph:4",
                        "text": "추가 문단 #2",
                    },
                    {
                        "kind": "cell",
                        "locator": "table:1/row:1/column:1",
                        "row": 1,
                        "column": 1,
                        "text": "120",
                    },
                    {
                        "kind": "cell",
                        "locator": "table:1/row:1/column:2",
                        "row": 1,
                        "column": 2,
                        "text": "확정",
                    },
                ],
            ),
        ):
            content = f"version-{number}".encode()
            prepared = prepare_object(storage, content)
            ref = document.create_ref(
                u,
                storage,
                owner,
                "source",
                version_id,
                f"source-{number}.txt",
                "text/plain",
                content,
                prepared=prepared,
            )
            doc_versions.append(
                u.add(
                    "document_versions",
                    id=version_id,
                    owner_id=owner,
                    document_id=doc_id,
                    version_no=number,
                    parent_version_id=old_doc_version if number == 2 else None,
                    file_ref_id=ref["id"],
                    extraction_version="v2",
                    extracted_text=text,
                    extraction_metadata={
                        "blocks": blocks,
                        "limitations": ["페이지 2는 텍스트만 비교"]
                        if number == 2
                        else [],
                    },
                    source_modified_at=datetime(
                        2026, 11, 28 + number, tzinfo=timezone.utc
                    ),
                )
            )
        u.change("documents", {"id": doc_id}, latest_version_id=latest_doc_version)

        workflow_id, run_id, report_id = (str(uuid4()) for _ in range(3))
        revision_ids = [str(uuid4()), str(uuid4())]
        u.add("workflows", id=workflow_id, owner_id=owner, start_key=str(uuid4()))
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=owner,
            kind="manual",
            status="editing",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=1),
            state_version=1,
        )
        u.add("active_slots", owner_id=owner, run_id=run_id, acquired_at=u.timestamp)
        u.add(
            "review_assignments",
            workflow_id=workflow_id,
            reviewer_id=ids["reviewer"],
            assigned_by=owner,
            assigned_at=u.timestamp,
        )
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=owner,
            latest_revision_id=None,
            known_max_version=2,
            state_version=2,
        )
        config = {
            "recipients": [],
            "attachment_ref_ids": [],
            "output_format": "pdf",
            "output_source_ids": [],
        }
        bodies = [
            {
                "sections": [
                    {
                        "id": "summary",
                        "order": 1,
                        "title": "요약",
                        "text": "매출 100원. 종료.",
                        "source_refs": [],
                        "tables": [
                            {"headers": ["항목", "금액"], "rows": [["매출", "100"]]}
                        ],
                    },
                    {
                        "id": "removed",
                        "order": 2,
                        "title": "구 항목",
                        "text": "삭제된 내용",
                        "source_refs": [],
                        "tables": [],
                    },
                ],
                "followups": [],
            },
            {
                "sections": [
                    {
                        "id": "summary",
                        "order": 2,
                        "title": "요약",
                        "text": "종료. 매출 120원!",
                        "source_refs": [],
                        "tables": [
                            {"headers": ["항목", "금액"], "rows": [["매출", "120"]]}
                        ],
                    },
                    {
                        "id": "added",
                        "order": 3,
                        "title": "새 항목",
                        "text": "추가된 내용 #3",
                        "source_refs": [],
                        "tables": [],
                    },
                ],
                "followups": [],
            },
        ]
        source_refs = [
            {
                "kind": "document",
                "version_id": old_doc_version,
                "locator": "paragraph:2",
            }
        ]
        for index, revision_id in enumerate(revision_ids):
            u.add(
                "report_revisions",
                id=revision_id,
                owner_id=owner,
                workflow_id=workflow_id,
                report_id=report_id,
                run_id=run_id,
                version_no=index + 1,
                parent_revision_id=revision_ids[index - 1] if index else None,
                title="주간 보고서",
                body=bodies[index],
                source_refs=source_refs,
                delivery_config=config,
                created_by=owner,
            )
        u.change("reports", {"id": report_id}, latest_revision_id=revision_ids[1])
        approval_snapshot = {
            "revision_id": revision_ids[0],
            "body": bodies[0],
            "source_refs": source_refs,
        }
        review_request = u.add(
            "review_requests",
            revision_id=revision_ids[0],
            workflow_id=workflow_id,
            reviewer_id=ids["reviewer"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            decided_at=u.timestamp,
            config_digest="fixture-config",
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        approval = u.add(
            "approvals",
            review_request_id=review_request["id"],
            revision_id=revision_ids[0],
            reviewer_id=ids["reviewer"],
            approved_at=u.timestamp,
            snapshot=approval_snapshot,
            snapshot_sha256="a" * 64,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        values.update(
            owner=owner,
            outsider=outsider,
            doc_id=doc_id,
            doc_versions=doc_versions,
            report_id=report_id,
            revision_ids=revision_ids,
            approval_id=approval["id"],
            approval_snapshot=approval_snapshot,
        )
    yield values
    engine.dispose()


def test_문서비교는문단순서숫자표셀및추출제한을반환한다(history_case):
    case = history_case
    with case["engine"].begin() as connection:
        result = diff_document_use_case(
            UnitOfWork(connection),
            case["owner"],
            {},
            {"document_id": case["doc_id"]},
            {
                "left_id": case["doc_versions"][0]["id"],
                "right_id": case["doc_versions"][1]["id"],
            },
            SimpleNamespace(),
        )

    assert result["mode"] == "paragraph"
    assert "페이지 2는 텍스트만 비교" in result["limitation"]
    assert {change["kind"] for change in result["changes"]} >= {
        "modified",
        "added",
        "removed",
    }
    assert any("120" in change["after"] for change in result["changes"])
    assert any(change["kind"] == "moved" for change in result["changes"])
    assert any("row:1/column:2" in change["item_id"] for change in result["changes"])
    assert any("row:1/column:3" in change["item_id"] for change in result["changes"])


def test_추적된원본은내용이바뀔때만새버전을만든다(history_case):
    case = history_case
    changed_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        source = u.add(
            "sources",
            user_id=case["owner"],
            kind="drive",
            purpose="input",
            locator="test-folder",
            status="active",
        )
        u.change(
            "documents",
            {"id": case["doc_id"]},
            source_id=source["id"],
            external_id="test-document",
        )
        latest = case["doc_versions"][1]
        repeated = document.persist_document(
            u,
            SimpleNamespace(storage=case["storage"], adapters=SimpleNamespace()),
            {"source_id": source["id"], "external_id": "test-document"},
            {"owner_id": case["owner"]},
            b"version-2",
            "source-2.txt",
            "text/plain",
            prepared_text=txt_extract(b"version-2"),
            source_modified_at=changed_at,
        )

        assert repeated["id"] == latest["id"]
        assert (
            u.get("document_versions", latest["id"])["source_modified_at"]
            == latest["source_modified_at"]
        )

        new_source_time = datetime(2026, 12, 2, tzinfo=timezone.utc)
        changed = document.persist_document(
            u,
            SimpleNamespace(storage=case["storage"], adapters=SimpleNamespace()),
            {"source_id": source["id"], "external_id": "test-document"},
            {"owner_id": case["owner"]},
            b"changed source",
            "source-2.txt",
            "text/plain",
            prepared_text=txt_extract(b"changed source"),
            source_modified_at=new_source_time,
        )
        assert changed["id"] != latest["id"]
        assert changed["parent_version_id"] == latest["id"]
        assert changed["source_modified_at"] == new_source_time
        assert u.get("documents", case["doc_id"])["latest_version_id"] == changed["id"]

        impacts = document.change_impacts(
            u,
            u.get("documents", case["doc_id"]),
            case["owner"],
            {
                version["id"]: u.get("document_versions", version["id"])
                for version in case["doc_versions"]
            }
            | {changed["id"]: changed},
            report.revisions_for_owner(u, case["owner"]),
        )
        assert {impact["report_id"] for impact in impacts} == {case["report_id"]}
        assert {impact["revision_id"] for impact in impacts} == set(
            case["revision_ids"]
        )
        assert all(
            impact["used_version_ids"] == [case["doc_versions"][0]["id"]]
            and impact["latest_version_id"] == changed["id"]
            for impact in impacts
        )
        assert (
            u.get("report_revisions", case["revision_ids"][0])["source_refs"][0][
                "version_id"
            ]
            == case["doc_versions"][0]["id"]
        )


def test_정확한본문추출이없으면파일정보만비교하고제한사항을표시한다(history_case):
    case = history_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "document_versions",
            {"id": case["doc_versions"][0]["id"]},
            extracted_text=None,
            extraction_metadata=None,
        )
    with case["engine"].begin() as connection:
        result = diff_document_use_case(
            UnitOfWork(connection),
            case["owner"],
            {},
            {"document_id": case["doc_id"]},
            {
                "left_id": case["doc_versions"][0]["id"],
                "right_id": case["doc_versions"][1]["id"],
            },
            SimpleNamespace(),
        )
    assert result["mode"] == "metadata"
    assert "본문 추출 불가" in result["limitation"]
    change = result["changes"][0]
    before, after = change["before"], change["after"]
    assert "source-1.txt" in before
    assert sha256(b"version-1").hexdigest() in before
    assert "9 bytes" in before
    assert "2026-11-29T00:00:00+00:00" in before
    assert "source-2.txt" in after
    assert sha256(b"version-2").hexdigest() in after
    assert "9 bytes" in after
    assert "2026-11-30T00:00:00+00:00" in after


def test_문서비교는다른소유자의버전을숨긴다(history_case):
    case = history_case
    with case["engine"].begin() as connection:
        with pytest.raises(AppError) as error:
            diff_document_use_case(
                UnitOfWork(connection),
                case["outsider"],
                {},
                {"document_id": case["doc_id"]},
                {
                    "left_id": case["doc_versions"][0]["id"],
                    "right_id": case["doc_versions"][1]["id"],
                },
                SimpleNamespace(),
            )
        assert error.value.status == 404
        with pytest.raises(AppError) as restore_error:
            document.restore_context(
                UnitOfWork(connection),
                case["outsider"],
                {
                    "source_version_id": case["doc_versions"][0]["id"],
                    "expected_latest_id": case["doc_versions"][1]["id"],
                },
                {"document_id": case["doc_id"]},
            )
        assert restore_error.value.status == 404


def test_문서복원은새버전을만들고기존버전과승인본을보존한다(history_case):
    case = history_case
    source = case["doc_versions"][0]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        snapshot = document.restore_context(
            u,
            case["owner"],
            {
                "source_version_id": source["id"],
                "expected_latest_id": case["doc_versions"][1]["id"],
            },
            {"document_id": case["doc_id"]},
        )[-1]
        source_ref = u.get("file_refs", source["file_ref_id"])
        source_snapshot = ref_snapshot(u, source_ref)
        raw = read_snapshot(case["storage"], source_snapshot)
        restored = document.OPERATIONS["restoreDocument"](
            u,
            case["owner"],
            {
                "source_version_id": source["id"],
                "expected_latest_id": case["doc_versions"][1]["id"],
            },
            {"document_id": case["doc_id"]},
            {},
            SimpleNamespace(storage=case["storage"]),
            verified=(snapshot, raw, prepare_object(case["storage"], raw)),
        )
        assert restored["version_no"] == 3
        assert restored["id"] != source["id"]
        restored_row = u.get("document_versions", restored["id"])
        assert restored_row["parent_version_id"] == case["doc_versions"][1]["id"]
        assert u.get("documents", case["doc_id"])["latest_version_id"] == restored["id"]
        assert restored_row["extracted_text"] == source["extracted_text"]
        restored_ref = u.get("file_refs", restored_row["file_ref_id"])
        restored_snapshot = ref_snapshot(u, restored_ref)
        assert read_snapshot(case["storage"], restored_snapshot) == b"version-1"
        assert read_snapshot(case["storage"], restored_snapshot) == raw
        assert restored_snapshot[4] == source_snapshot[4]
        assert restored_snapshot[5] == len(b"version-1")
        assert restored["file"]["sha256"] == restored_snapshot[4]
        assert (
            u.get("document_versions", source["id"])["extracted_text"]
            == "요약\n매출 100원\n종료"
        )
        assert (
            u.get("reports", case["report_id"])["latest_revision_id"]
            == case["revision_ids"][1]
        )
        approval = u.get("approvals", case["approval_id"])
        assert approval["snapshot"] == case["approval_snapshot"]
        assert approval["revision_id"] == case["revision_ids"][0]
        assert u.one("approvals", revision_id=restored["id"]) is None


def test_최신문서버전이바뀐뒤복원요청은거절한다(history_case):
    case = history_case
    source = case["doc_versions"][0]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            document.restore_context(
                u,
                case["owner"],
                {"source_version_id": source["id"], "expected_latest_id": source["id"]},
                {"document_id": case["doc_id"]},
            )
    assert error.value.info["code"] == "REVISION_CONFLICT"


def test_복원대상확인후최신문서가바뀌면파일복원을차단한다(history_case):
    case = history_case
    source = case["doc_versions"][0]
    expected_latest = case["doc_versions"][1]["id"]
    body = {
        "source_version_id": source["id"],
        "expected_latest_id": expected_latest,
    }
    path = {"document_id": case["doc_id"]}
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        snapshot = document.restore_context(u, case["owner"], body, path)[-1]
    raw = read_snapshot(case["storage"], snapshot)
    prepared = prepare_object(case["storage"], raw)

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        latest_bytes = b"new concurrent latest source"
        latest_version_id = str(uuid4())
        latest_file = document.create_ref(
            u,
            case["storage"],
            case["owner"],
            "source",
            latest_version_id,
            "source-3.txt",
            "text/plain",
            latest_bytes,
        )
        u.add(
            "document_versions",
            id=latest_version_id,
            owner_id=case["owner"],
            document_id=case["doc_id"],
            version_no=3,
            parent_version_id=expected_latest,
            file_ref_id=latest_file["id"],
            extraction_version="v2",
            extracted_text="새 최신 문서",
            extraction_metadata={"blocks": [], "limitations": []},
        )
        u.change(
            "documents", {"id": case["doc_id"]}, latest_version_id=latest_version_id
        )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        file_ref_count = len(u.rows("file_refs", owner_id=case["owner"]))
        with pytest.raises(AppError) as error:
            document.OPERATIONS["restoreDocument"](
                u,
                case["owner"],
                body,
                path,
                {},
                SimpleNamespace(storage=case["storage"]),
                verified=(snapshot, raw, prepared),
            )
        assert error.value.info["code"] == "REVISION_CONFLICT"
        assert (
            u.get("documents", case["doc_id"])["latest_version_id"] == latest_version_id
        )
        assert len(u.rows("document_versions", document_id=case["doc_id"])) == 3
        assert len(u.rows("file_refs", owner_id=case["owner"])) == file_ref_count


def test_보고서비교는숫자문장순서와표셀변경을표시한다(history_case):
    case = history_case
    with case["engine"].begin() as connection:
        result = diff_report_use_case(
            UnitOfWork(connection),
            case["owner"],
            {},
            {"report_id": case["report_id"]},
            {"left_id": case["revision_ids"][0], "right_id": case["revision_ids"][1]},
            SimpleNamespace(),
        )
    assert result["mode"] == "sentence"
    assert any(
        "100" in change.get("before", "") and "120" in change.get("after", "")
        for change in result["changes"]
    )
    assert any(change["kind"] == "moved" for change in result["changes"])
    assert any("table:1" in change["item_id"] for change in result["changes"])
    assert any(
        change["kind"] == "added" and change["item_id"] == "added"
        for change in result["changes"]
    )
    assert any(
        change["kind"] == "removed" and change["item_id"] == "removed"
        for change in result["changes"]
    )
    assert any("!" in change.get("after", "") for change in result["changes"])


def test_보고서복원은새버전을만들고기존승인본을보존한다(history_case):
    case = history_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        restored = review_flow.OPERATIONS["restoreReport"](
            u,
            case["owner"],
            {
                "source_version_id": case["revision_ids"][0],
                "expected_latest_id": case["revision_ids"][1],
            },
            {"report_id": case["report_id"]},
            {},
            SimpleNamespace(),
        )
        assert restored["version_no"] == 3
        restored_row = u.get("report_revisions", restored["id"])
        assert restored_row["restored_from_id"] == case["revision_ids"][0]
        original_row = u.get("report_revisions", case["revision_ids"][0])
        assert restored_row["body"] == original_row["body"]
        assert restored_row["title"] == original_row["title"]
        assert restored_row["delivery_config"] == original_row["delivery_config"]
        assert restored_row["source_refs"] == original_row["source_refs"]
        assert restored_row["parent_revision_id"] == case["revision_ids"][1]
        assert restored["id"] not in case["revision_ids"]
        assert (
            u.get("report_revisions", case["revision_ids"][0])["body"]["sections"][0][
                "text"
            ]
            == "매출 100원. 종료."
        )
        assert (
            u.get("reports", case["report_id"])["latest_revision_id"] == restored["id"]
        )
        approval = u.get("approvals", case["approval_id"])
        assert approval["snapshot"] == case["approval_snapshot"]
        assert approval["revision_id"] == case["revision_ids"][0]
        assert u.one("approvals", revision_id=restored["id"]) is None


def test_최신보고서버전이바뀐뒤복원요청은거절하고최신본을유지한다(history_case):
    case = history_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            review_flow.OPERATIONS["restoreReport"](
                u,
                case["owner"],
                {
                    "source_version_id": case["revision_ids"][0],
                    "expected_latest_id": case["revision_ids"][0],
                },
                {"report_id": case["report_id"]},
                {},
                SimpleNamespace(),
            )
        assert error.value.info["code"] == "REVISION_CONFLICT"
        assert (
            u.get("reports", case["report_id"])["latest_revision_id"]
            == case["revision_ids"][1]
        )
        assert len(u.rows("report_revisions", report_id=case["report_id"])) == 2


def test_다른사용자는보고서버전을비교하거나복원할수없다(history_case):
    case = history_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as compare_error:
            diff_report_use_case(
                u,
                case["outsider"],
                {},
                {"report_id": case["report_id"]},
                {
                    "left_id": case["revision_ids"][0],
                    "right_id": case["revision_ids"][1],
                },
                SimpleNamespace(),
            )
        assert compare_error.value.status == 404
        with pytest.raises(AppError) as restore_error:
            review_flow.OPERATIONS["restoreReport"](
                u,
                case["outsider"],
                {
                    "source_version_id": case["revision_ids"][0],
                    "expected_latest_id": case["revision_ids"][1],
                },
                {"report_id": case["report_id"]},
                {},
                SimpleNamespace(),
            )
        assert restore_error.value.status == 404
