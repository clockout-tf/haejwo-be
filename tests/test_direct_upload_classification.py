"""직접 업로드의 선택 등급이 연결·목록·재생에서 일치하는지 검증한다."""

from uuid import uuid4

import pytest

from app.core.command_replay import replay
from app.modules.classification import initialize_policy
from app.modules.classification.changes import set_source_default
from app.modules.document import service as document
from app.modules.document.extraction import txt_extract
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import create_ref
from tests.test_input_readiness import _add_input

pytest_plugins = ["tests.test_input_readiness"]


def _attach(case, item, classification):
    actor = case["ids"]["author"]
    runtime = case["app"]
    content = "합성 업로드 자료".encode()
    runtime.command_key = f"reserve:{uuid4()}"
    with case["engine"].begin() as connection:
        upload = document.reserve_upload(
            UnitOfWork(connection),
            actor,
            {
                "purpose": "input",
                "size_bytes": len(content),
                "filename": "upload.txt",
                "media_type": "text/plain",
                "run_id": item["run_id"],
                "input_id": item["id"],
            },
            {},
            {},
            runtime,
        )
    runtime.command_key = f"content:{uuid4()}"
    with case["engine"].begin() as connection:
        document.upload_content(
            UnitOfWork(connection),
            actor,
            content,
            {"upload_id": upload["id"]},
            {},
            runtime,
        )
    runtime.command_key = f"attach:{uuid4()}"
    body = {
        "upload_id": upload["id"],
        "initial_classification": classification,
    }
    path = {"input_id": item["id"]}
    with case["engine"].begin() as connection:
        result = document.attach_input(
            UnitOfWork(connection), actor, body, path, {}, runtime
        )
    return upload, body, path, result


def _listed_and_replayed(case, item_id, body, path):
    actor = case["ids"]["author"]
    runtime = case["app"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        listed = document.list_inputs(
            u, actor, {}, {"run_id": path["run_id"]}, {}, runtime
        )["items"][0]
        retried = replay(
            u,
            actor,
            "attachInputUpload",
            {"result_ref": item_id},
            body,
            path,
            {},
            runtime,
        )
    return listed, retried


@pytest.mark.parametrize("classification", ["L1", "L2", "L3"])
def test_직접업로드_최초응답_목록_멱등재생이_현재업로드등급을_반환한다(
    input_case, classification
):
    case = input_case
    case["app"].storage = case["storage"]
    with case["engine"].begin() as connection:
        item = _add_input(
            UnitOfWork(connection),
            case["run"]["id"],
            f"direct-{classification}",
            "selected",
        )

    upload, body, path, result = _attach(case, item, classification)
    path["run_id"] = item["run_id"]
    listed, retried = _listed_and_replayed(case, item["id"], body, path)

    assert result["classification"] == listed["classification"]
    assert result["classification"] == retried["classification"]
    assert result["classification"]["current_classification"] == classification
    assert result["classification"]["effective_classification"] == classification
    with case["engine"].begin() as connection:
        assert not UnitOfWork(connection).rows("classification_policies")
        assert (
            UnitOfWork(connection).get("input_items", item["id"])["upload_id"]
            == upload["id"]
        )


def test_실패후_재업로드는_새업로드등급을_목록과_이전요청재생에_일관되게_반영한다(
    input_case,
):
    case = input_case
    case["app"].storage = case["storage"]
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        item = _add_input(
            UnitOfWork(connection), case["run"]["id"], "retry", "selected"
        )

    old_upload, old_body, old_path, _ = _attach(case, item, "L3")
    old_path["run_id"] = item["run_id"]
    with case["engine"].begin() as connection:
        document.report_failure(
            UnitOfWork(connection),
            actor,
            {"error_code": "SOURCE_ACCESS_FAILED"},
            {"input_id": item["id"]},
            {},
            case["app"],
        )
    with case["engine"].begin() as connection:
        document.resolve_input(
            UnitOfWork(connection),
            actor,
            {"action": "retry"},
            {"input_id": item["id"]},
            {},
            case["app"],
        )

    new_upload, new_body, new_path, result = _attach(case, item, "L1")
    new_path["run_id"] = item["run_id"]
    listed, _ = _listed_and_replayed(case, item["id"], new_body, new_path)
    _, old_retry = _listed_and_replayed(case, item["id"], old_body, old_path)

    assert old_upload["id"] != new_upload["id"]
    assert result["classification"] == listed["classification"]
    assert result["classification"] == old_retry["classification"]
    assert result["classification"]["current_classification"] == "L1"


def test_버전생성후에는_업로드선택보다_저장된최신정책을_표시한다(input_case):
    case = input_case
    case["app"].storage = case["storage"]
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        item = _add_input(
            UnitOfWork(connection), case["run"]["id"], "versioned", "selected"
        )
    _, body, path, _ = _attach(case, item, "L3")
    path["run_id"] = item["run_id"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        document_row = u.add(
            "documents",
            owner_id=actor,
            source_id=None,
            external_id=None,
            title="최신 정책 문서",
            latest_version_id=None,
            tracked=False,
        )
        version_id = uid()
        file_ref = create_ref(
            u,
            case["storage"],
            actor,
            "source",
            version_id,
            "latest.txt",
            "text/plain",
            b"synthetic",
        )
        version = u.add(
            "document_versions",
            id=version_id,
            owner_id=actor,
            document_id=document_row["id"],
            version_no=1,
            parent_version_id=None,
            file_ref_id=file_ref["id"],
            extraction_version="test",
            extracted_text="synthetic",
            extraction_metadata={},
        )
        u.change(
            "documents", {"id": document_row["id"]}, latest_version_id=version["id"]
        )
        initialize_policy(u, "document", document_row["id"], "L2", actor)
        u.change("input_items", {"id": item["id"]}, document_version_id=version["id"])

    listed, retried = _listed_and_replayed(case, item["id"], body, path)

    assert listed["classification"]["current_classification"] == "L2"
    assert retried["classification"] == listed["classification"]


def test_자동수집은_출처기본등급을_버전정책으로_표시한다(input_case):
    case = input_case
    case["app"].storage = case["storage"]
    actor = case["ids"]["author"]
    data = "자동 수집 자료".encode()
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        source = u.add(
            "sources",
            user_id=actor,
            kind="manual",
            purpose="input",
            integration_id=None,
            device_id=None,
            locator="synthetic-source",
            status="active",
        )
        item = _add_input(u, case["run"]["id"], "automatic", "acquiring")
        u.change(
            "input_items",
            {"id": item["id"]},
            source_kind="drive",
            source_id=source["id"],
            external_id="synthetic-file",
        )
        set_source_default(
            u,
            actor,
            source["id"],
            "personal",
            actor,
            {"expected_policy_version": 1, "classification_default": "L3"},
        )
        version = document.persist_document(
            u,
            case["app"],
            u.get("input_items", item["id"]),
            u.get("workflow_runs", case["run"]["id"]),
            data,
            "automatic.txt",
            "text/plain",
            prepared_text=txt_extract(data),
        )
        document.complete_document_input(u, item["id"], version["id"])
        result = document.input_dto(u, u.get("input_items", item["id"]))

    assert result["classification"]["current_classification"] == "L3"
    assert result["classification"]["confirmation_state"] == "confirmed"
