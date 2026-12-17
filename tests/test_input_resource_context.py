"""개인 전용 판정의 입력 출처 연결을 소유 모듈 경계에서 검증한다."""

from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.document import service as document
from app.modules.document.extraction import ExtractedDocument
from app.modules.transcription import service as transcription
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from tests.test_input_readiness import _add_valid_input

pytest_plugins = ["tests.test_input_readiness"]


def test_개인전용은_모든연결실행의_명시적인_개인맥락을_요구한다(input_case):
    case = input_case
    run_id = case["run"]["id"]
    owner_id = case["ids"]["author"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        context = {"kind": "personal", "org_id": None, "company_id": None}
        u.change("workflow_runs", {"id": run_id}, work_context=context)
        u.change("workflows", {"id": case["workflow"]["id"]}, work_context=context)
        assert workflow.all_personal_runs(u, [run_id, run_id], owner_id)
        assert not workflow.all_personal_runs(u, [], owner_id)
        assert not workflow.all_personal_runs(u, ["missing-run"], owner_id)
        assert not workflow.all_personal_runs(u, [run_id], "another-owner")

        u.change("workflow_runs", {"id": run_id}, work_context={"kind": "team"})
        assert not workflow.all_personal_runs(u, [run_id], owner_id)
        u.change("workflow_runs", {"id": run_id}, work_context={"kind": "personal"})
        for scope_field in ("org_id", "company_id"):
            u.change(
                "workflow_runs",
                {"id": run_id},
                work_context={"kind": "personal", scope_field: str(uuid4())},
            )
            assert not workflow.all_personal_runs(u, [run_id], owner_id)
        u.change("workflow_runs", {"id": run_id}, work_context=context)
        u.change(
            "workflows", {"id": case["workflow"]["id"]}, work_context={"kind": "team"}
        )
        assert not workflow.all_personal_runs(u, [run_id], owner_id)
        u.change("workflows", {"id": case["workflow"]["id"]}, work_context=context)
        u.change(
            "workflows",
            {"id": case["workflow"]["id"]},
            owner_id=case["ids"]["reviewer"],
        )
        assert not workflow.all_personal_runs(u, [run_id], owner_id)
        u.change("workflows", {"id": case["workflow"]["id"]}, owner_id=owner_id)
        u.change("workflow_runs", {"id": run_id}, work_context=None)
        assert not workflow.all_personal_runs(u, [run_id], owner_id)


def test_문서입력이력과_생성스냅샷에서_실행참조를_모두찾는다(input_case):
    case = input_case
    run_id = case["run"]["id"]
    owner_id = case["ids"]["author"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        context = {"kind": "personal", "org_id": None, "company_id": None}
        u.change("workflow_runs", {"id": run_id}, work_context=context)
        u.change("workflows", {"id": case["workflow"]["id"]}, work_context=context)
        item = _add_valid_input(u, case, run_id, f"personal-{uuid4()}")
        version = u.get("document_versions", item["document_version_id"])
        doc_id = version["document_id"]
        u.change("input_items", {"id": item["id"]}, access_state="deleted")
        u.change(
            "workflow_runs",
            {"id": run_id},
            generation_input_snapshot={
                "inputs": [{"kind": "document", "version_id": version["id"]}]
            },
        )

        assert document.resource_version_ids(u, doc_id) == (version["id"],)
        assert document.resource_run_ids(u, "document", doc_id) == (run_id,)
        assert workflow.resource_run_ids(u, "document", [version["id"]]) == (run_id,)
        assert workflow.all_personal_runs(u, [run_id], owner_id)

        class MissingRunReference:
            def __init__(self, delegate):
                self.delegate = delegate

            def one(self, *args, **kwargs):
                return self.delegate.one(*args, **kwargs)

            def rows(self, table, **kwargs):
                rows = self.delegate.rows(table, **kwargs)
                if table == "input_items":
                    return [{**row, "run_id": None} for row in rows]
                return rows

        assert (
            document.resource_run_ids(MissingRunReference(u), "document", doc_id)
            is None
        )

        u.change(
            "workflow_runs",
            {"id": run_id},
            generation_input_snapshot={"inputs": [None]},
        )
        assert workflow.resource_run_ids(u, "document", [version["id"]]) is None
        with pytest.raises(ValueError):
            transcription.resource_version_ids(u, "unexpected", doc_id)


def test_녹음과_전사의_모듈공개조회는_원본실행과_버전연결을_반환한다(input_case):
    case = input_case
    run_id = case["run"]["id"]
    owner_id = case["ids"]["author"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        recording = u.add(
            "recordings",
            run_id=run_id,
            owner_id=owner_id,
            mode="meeting",
            codec="opus",
            container="webm",
            status="ready",
            duration_ms=1000,
            missing_ranges=[],
        )
        transcript = u.add(
            "transcripts",
            recording_id=recording["id"],
            status="ready",
            model_id="test-model",
            codec_info={},
            segments=[],
        )
        u.add(
            "input_items",
            run_id=run_id,
            input_key=f"recording-{uuid4()}",
            source_kind="recording",
            status="acquiring",
            recording_id=recording["id"],
        )
        transcript_item = u.add(
            "input_items",
            run_id=run_id,
            input_key=f"transcript-{uuid4()}",
            source_kind="recording",
            status="valid",
            transcript_id=transcript["id"],
            recording_id=recording["id"],
        )

        assert transcription.resource_version_ids(u, "recording", recording["id"]) == (
            transcript["id"],
        )
        assert transcription.resource_version_ids(
            u, "transcript", transcript["id"]
        ) == (transcript["id"],)
        assert transcription.resource_run_ids(u, "recording", recording["id"]) == (
            run_id,
        )
        assert transcription.resource_run_ids(u, "transcript", transcript["id"]) == (
            run_id,
        )
        assert document.resource_run_ids(u, "recording", recording["id"]) == (run_id,)
        assert document.resource_run_ids(u, "transcript", transcript["id"]) == (run_id,)
        assert (
            u.get("input_items", transcript_item["id"])["transcript_id"]
            == transcript["id"]
        )


@pytest.mark.parametrize(
    ("stored_context", "expected"),
    [({"kind": "personal"}, {"kind": "personal"}), (None, {"kind": "personal"})],
    ids=["명시개인", "개인기본값"],
)
def test_신규문서는_생성실행의_맥락을_고정한다(input_case, stored_context, expected):
    case = input_case
    run_id = case["run"]["id"]
    case["app"].storage = case["storage"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.change("workflow_runs", {"id": run_id}, work_context=stored_context)
        run = u.get("workflow_runs", run_id)
        item = u.add(
            "input_items",
            run_id=run_id,
            input_key=f"persist-{uuid4()}",
            source_kind="direct",
            client_filename="scope.txt",
            status="acquiring",
        )
        version = document.persist_document(
            u,
            case["app"],
            item,
            run,
            b"work context is fixed at creation",
            "scope.txt",
            "text/plain",
            prepared_text=ExtractedDocument(
                "work context is fixed at creation", [], []
            ),
            initial_classification="L1",
        )
        saved = u.get("documents", version["document_id"])

    assert saved["work_context"] == expected


@pytest.mark.parametrize(
    ("run_context", "workflow_context"),
    [
        (
            {"kind": "personal", "org_id": "00000000-0000-0000-0000-000000000001"},
            {"kind": "personal", "org_id": "00000000-0000-0000-0000-000000000001"},
        ),
        (
            {
                "kind": "personal",
                "company_id": "00000000-0000-0000-0000-000000000001",
            },
            {
                "kind": "personal",
                "company_id": "00000000-0000-0000-0000-000000000001",
            },
        ),
        (
            {"kind": "team", "org_id": "00000000-0000-0000-0000-000000000001"},
            {"kind": "personal"},
        ),
    ],
    ids=["개인-조직혼합", "개인-회사혼합", "팀-개인불일치"],
)
def test_잘못된실행맥락은_문서저장을차단한다(input_case, run_context, workflow_context):
    case = input_case
    run_id = case["run"]["id"]
    workflow_id = case["workflow"]["id"]
    case["app"].storage = case["storage"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.change("workflow_runs", {"id": run_id}, work_context=run_context)
        u.change("workflows", {"id": workflow_id}, work_context=workflow_context)
        run = u.get("workflow_runs", run_id)
        item = u.add(
            "input_items",
            run_id=run_id,
            input_key=f"invalid-context-{uuid4()}",
            source_kind="direct",
            client_filename="invalid-scope.txt",
            status="acquiring",
        )

        with pytest.raises(AppError, match="CLASSIFICATION_DENIED"):
            document.persist_document(
                u,
                case["app"],
                item,
                run,
                b"invalid mixed context",
                "invalid-scope.txt",
                "text/plain",
                prepared_text=ExtractedDocument("invalid mixed context", [], []),
                initial_classification="L1",
            )

        assert u.rows("documents") == []
        assert u.rows("classification_policies", resource_type="document") == []
