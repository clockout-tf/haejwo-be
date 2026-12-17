"""B2 입력 수집과 검색에서 분류 정책을 우회하지 않는지 검증한다."""

from types import SimpleNamespace

import pytest

from app.core.exceptions import AppError
from app.modules.classification import initialize_policy, policy_summary
from app.modules.document import service as document
from app.modules.document import tracking
from app.modules.transcription import service as transcription
from app.modules.workflow import register_job
from app.platform.database.store import UnitOfWork
from app.use_cases import input_flow
from tests.test_input_readiness import _add_input, _add_valid_input, _stage_input_upload

pytest_plugins = ["tests.test_input_readiness"]


def test_direct_초기등급이_없으면_업로드_연결을_거절한다(input_case):
    case = input_case
    case["app"].storage = case["storage"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        item = _add_input(u, case["run"]["id"], "missing-classification", "selected")

    with pytest.raises(AppError) as error:
        _stage_input_upload(case, item, "missing.txt", "기밀 입력".encode())

    assert error.value.status == 422


def test_녹음은_최초_등급을_즉시_저장한다(input_case):
    case = input_case
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        device = u.add("devices", user_id=actor, last_seen_at=u.timestamp)
        recording = transcription.start(
            u,
            actor,
            {
                "device_id": device["id"],
                "mode": "meeting",
                "codec": "opus",
                "container": "webm",
                "initial_classification": "L3",
            },
            {"run_id": case["run"]["id"]},
            {},
            case["app"],
        )
        policy = policy_summary(u, "recording", recording["id"])

    assert recording["classification"]["current_classification"] == "L3"
    assert policy["effective_classification"] == "L3"
    assert policy["confirmation_state"] == "confirmed"


def test_전사_결과는_녹음_등급을_상속한다(input_case):
    case = input_case
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        device = u.add("devices", user_id=actor, last_seen_at=u.timestamp)
        recording = transcription.start(
            u,
            actor,
            {
                "device_id": device["id"],
                "mode": "meeting",
                "codec": "opus",
                "container": "webm",
                "initial_classification": "L3",
            },
            {"run_id": case["run"]["id"]},
            {},
            case["app"],
        )
        u.change(
            "recordings", {"id": recording["id"]}, status="ready", duration_ms=1000
        )
        job = register_job(
            u, "transcribe", recording["id"], actor, run_id=case["run"]["id"]
        )
        transcript_id = transcription.transcribe_job(
            u,
            job,
            case["app"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 900,
                    "raw_text": "내부 회의",
                    "corrected_text": "내부 회의",
                }
            ],
            None,
            None,
            {},
        )
        result = policy_summary(u, "transcript", transcript_id)

    assert result["effective_classification"] == "L3"


def test_오래된_검색색인에_있는_L3_문서는_검색결과에서_제외한다(input_case):
    case = input_case
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        item = _add_input(u, case["run"]["id"], "indexed-secret", "selected")
        del item
        owner = case["ids"]["reviewer"]
        doc = u.add(
            "documents",
            owner_id=owner,
            source_id=None,
            external_id=None,
            title="오래된 기밀 색인",
            latest_version_id=None,
            tracked=False,
        )
        version = u.add(
            "document_versions",
            owner_id=owner,
            document_id=doc["id"],
            version_no=1,
            parent_version_id=None,
            file_ref_id=None,
            extraction_version=None,
            extracted_text="기밀 내용",
            extraction_metadata={},
        )
        initialize_policy(u, "document", doc["id"], "L3", owner)
    runtime = SimpleNamespace(search=SimpleNamespace(search=lambda *_: {version["id"]}))

    with case["engine"].begin() as connection:
        result = document.list_documents(
            UnitOfWork(connection), actor, {}, {}, {"q": "기밀"}, runtime
        )

    assert result["items"] == []


def test_L3_문서의_직접_버전조회도_정책으로_거절한다(input_case):
    case = input_case
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        owner = case["ids"]["reviewer"]
        doc = u.add(
            "documents",
            owner_id=owner,
            source_id=None,
            external_id=None,
            title="직접 조회 제한",
            latest_version_id=None,
            tracked=False,
        )
        version = u.add(
            "document_versions",
            owner_id=owner,
            document_id=doc["id"],
            version_no=1,
            parent_version_id=None,
            file_ref_id=None,
            extraction_version=None,
            extracted_text="",
            extraction_metadata={},
        )
        initialize_policy(u, "document", doc["id"], "L3", owner)
        result = document.visible_document_versions(u, actor)

    assert version["id"] not in result


def test_단독열람_L3_문서는_추적_갱신과_PC_캐시_읽기도_거절한다(input_case):
    case = input_case
    owner = case["ids"]["author"]
    sole_viewer = case["ids"]["reviewer"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        device = u.add("devices", user_id=owner, last_seen_at=u.timestamp)
        source = u.add(
            "sources",
            user_id=owner,
            kind="pc",
            purpose="input",
            integration_id=None,
            device_id=device["id"],
            locator="fixture-pc",
            status="active",
        )
        doc = u.add(
            "documents",
            owner_id=owner,
            source_id=source["id"],
            external_id="private/report.txt",
            title="단독 열람 추적 문서",
            latest_version_id=None,
            tracked=True,
        )
        initialize_policy(u, "document", doc["id"], "L3", owner)
        policy = u.one(
            "classification_policies", resource_type="document", resource_id=doc["id"]
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            owner_only_read=True,
            sole_viewer_user_id=sole_viewer,
        )

        with pytest.raises(AppError) as track_error:
            document.track(
                u,
                owner,
                {"tracked": False},
                {"document_id": doc["id"]},
                {},
                case["app"],
            )
        assert track_error.value.status == 403

        with pytest.raises(AppError) as pc_cache_error:
            tracking.current(u, {"target_id": doc["id"], "owner_id": owner})
        assert pc_cache_error.value.status == 403


@pytest.mark.parametrize(
    ("classification", "confirmation_state"),
    [("L2", "unconfirmed"), ("L3", "confirmed")],
    ids=["unconfirmed-L2", "L3"],
)
def test_미확정_L2와_L3는_생성예약전에_AI정책오류로_차단된다(
    input_case, classification, confirmation_state
):
    case = input_case
    actor = case["ids"]["author"]
    run_id = case["run"]["id"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        item = _add_valid_input(u, case, run_id, "protected-input")
        version = document.version_by_id(u, item["document_version_id"])
        policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=version["document_id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification=classification,
            confirmation_state=confirmation_state,
        )
        document.close_selection(
            u,
            actor,
            {"input_modes": ["direct"]},
            {"run_id": run_id},
            {},
            case["app"],
        )

        with pytest.raises(AppError) as error:
            input_flow.try_generation(u, run_id, case["app"])

        run = u.get("workflow_runs", run_id)
        assert error.value.info["code"] == "AI_POLICY_BLOCKED"
        assert error.value.status == 403
        assert not error.value.auto_retry
        assert run["generation_input_snapshot"] is None
        assert not u.rows("jobs", run_id=run_id, kind="generate_report")
        assert not u.rows("job_attempts")
