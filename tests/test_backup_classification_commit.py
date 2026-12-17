"""백업 생성 중 달라진 분류 정책을 최종 커밋에서 다시 확인한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import sleep
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError

from app.modules.auth import begin_withdrawal
from app.modules.auth.service import SCOPES
from app.modules.classification import initialize_policy
from app.modules.classification.changes import request_policy_change
from app.modules.lifecycle import service as backup_service
from app.modules.report import service as report_service
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import purge_staged_objects
from app.workers.engine import execute
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_company_workflows", "tests.test_report_edit_conflicts")


def _assert_no_backup_package_refs(u, package_id: str) -> None:
    for kind in ("backup_json", "backup_manifest"):
        assert not u.rows("file_refs", resource_id=package_id, kind=kind), (
            f"패키지 {package_id}에 고아 {kind} 참조가 있습니다."
        )


@pytest.mark.parametrize("kind", ["backup_json", "backup_manifest"])
def test_백업참조검사는_각_패키지_참조키의_고아행을_찾는다(review_http_case, kind):
    from app.platform.storage.files import create_ref

    runtime, seeded, _, _, _ = review_http_case
    package_id = str(uuid4())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        create_ref(
            u,
            runtime.storage,
            seeded["owner_id"],
            kind,
            package_id,
            f"{kind}.json",
            "application/json",
            f"dangling {kind}".encode(),
        )
        with pytest.raises(AssertionError, match=kind):
            _assert_no_backup_package_refs(u, package_id)


def _attach_l1_source(runtime, seeded):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        owner_id = seeded["owner_id"]
        document = u.add(
            "documents",
            owner_id=owner_id,
            owner_kind="user",
            owner_company_id=None,
            created_by=owner_id,
            source_id=None,
            external_id=None,
            title="백업 상속 정책 원본",
            latest_version_id=None,
            tracked=False,
        )
        initialize_policy(u, "document", document["id"], "L1", owner_id)
        version = u.add(
            "document_versions",
            owner_id=owner_id,
            owner_kind="user",
            owner_company_id=None,
            created_by=owner_id,
            document_id=document["id"],
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=None,
            extraction_version="test",
            extracted_text="합성 백업 원본",
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change("documents", {"id": document["id"]}, latest_version_id=version["id"])
        u.change(
            "report_revisions",
            {"id": seeded["revision_id"]},
            source_refs=[
                {
                    "kind": "document",
                    "version_id": version["id"],
                    "locator": "본문",
                    "extraction_version": "test",
                }
            ],
        )
    return document["id"]


def _company_report_without_pdf(company_case):
    from app.modules.auth import companies
    from app.modules.settings.service import initialize
    from tests.fixtures.template_assets import seed_template_assets

    request, ids, runtime = company_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company = companies.create(
            u, "합성 백업 회사", ids["alice"], quota_bytes=10_000_000
        )
        u.add(
            "company_memberships",
            company_id=company["id"],
            user_id=ids["bob"],
            active=True,
            is_admin=False,
            revision=1,
        )
        initialize(u, ids["bob"])
        template_id = seed_template_assets(u, runtime.storage)

    response = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "template_id": template_id,
            "source_ids": [],
            "input_modes": ["direct"],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
        },
    )
    assert response.status_code == 201, response.json()
    work = response.json()["data"]
    report_body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": "가상 회사 보고서",
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        owner = {
            "owner_kind": "company",
            "owner_company_id": company["id"],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
        }
        report = u.add(
            "reports",
            **owner,
            workflow_id=work["workflow"]["id"],
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        initialize_policy(u, "report", report["id"], "L1", ids["bob"])
        revision = u.add(
            "report_revisions",
            owner_id=None,
            **owner,
            workflow_id=work["workflow"]["id"],
            report_id=report["id"],
            run_id=work["run"]["id"],
            version_no=1,
            parent_revision_id=None,
            restored_from_id=None,
            template_id=template_id,
            title="합성 회사 보고서",
            body=report_body,
            source_refs=[],
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_source_ids": [],
                "output_format": "pdf",
            },
            created_by=ids["bob"],
            completion_policy="independent_review",
        )
        u.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
    return request, ids, runtime, company, report, revision


def _company_backup_output_source(runtime, owner_id: str, company_id: str) -> str:
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.add(
            "integrations",
            user_id=owner_id,
            provider="google",
            account_ref=f"backup-check-{company_id}",
            granted_scopes=[SCOPES["drive_write"]],
            encrypted_credentials={"fixture": True},
            status="active",
            expires_at=None,
        )
        source = u.add(
            "sources",
            user_id=owner_id,
            kind="drive",
            purpose="output",
            integration_id=integration["id"],
            device_id=None,
            locator="test-folder",
            status="active",
        )
    return source["id"]


def test_비관리자_백업검사는_기존_회사패키지만_사용한다(company_case):
    request, ids, runtime, company, _, revision = _company_report_without_pdf(
        company_case
    )
    source_id = _company_backup_output_source(runtime, ids["bob"], company["id"])
    response = request(
        "bob",
        "POST",
        "/backup-checks",
        json={"revision_id": revision["id"], "source_ids": [source_id]},
    )
    assert response.status_code == 202, response.text

    assert not execute(runtime, response.json()["data"]["job_id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("backup_packages", revision_id=revision["id"])
        assert not u.rows("backup_checks", revision_id=revision["id"])
        job = u.get("jobs", response.json()["data"]["job_id"])
        assert job["status"] == "failed"
        assert job["error_code"] == "BACKUP_INVALID"


def test_백업검사_대기중_회사권한이_회수되면_기존패키지도_열지_않는다(company_case):
    request, ids, runtime, company, _, revision = _company_report_without_pdf(
        company_case
    )
    prepared = request(
        "alice", "POST", f"/report-revisions/{revision['id']}/backups", json={}
    )
    assert prepared.status_code == 202, prepared.text
    assert execute(runtime, prepared.json()["data"]["job_id"])
    source_id = _company_backup_output_source(runtime, ids["bob"], company["id"])
    checked = request(
        "bob",
        "POST",
        "/backup-checks",
        json={"revision_id": revision["id"], "source_ids": [source_id]},
    )
    assert checked.status_code == 202, checked.text

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "company_memberships",
            {"company_id": company["id"], "user_id": ids["bob"]},
            active=False,
        )

    assert not execute(runtime, checked.json()["data"]["job_id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("backup_packages", revision_id=revision["id"]) is not None
        assert not u.rows("backup_checks", revision_id=revision["id"])
        job = u.get("jobs", checked.json()["data"]["job_id"])
        assert job["status"] == "cancelled"


def test_서명자료준비중_확인상태가바뀌면_백업참조를만들지않고_임시객체를정리한다(
    review_http_case, monkeypatch
):
    runtime, seeded, _, _, post = review_http_case
    package_id = str(uuid4())
    monkeypatch.setattr(backup_service, "uid", lambda: package_id)

    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )

    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}
    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_then_change_policy(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 2:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                request_policy_change(
                    u,
                    seeded["owner_id"],
                    "report",
                    seeded["report_id"],
                    {
                        "expected_policy_version": 1,
                        "target_classification": "L3",
                        "reason": "백업 준비 중 정책 상향",
                        "owner_confirmation": True,
                    },
                    change_mode_checker=lambda: "owner_confirmation",
                )
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_change_policy)
    assert execute(runtime, job["job_id"]) is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("backup_packages", revision_id=seeded["revision_id"])
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        assert not u.rows(
            "file_refs",
            resource_id=seeded["revision_id"],
            kind="backup_json",
        )
        assert not u.rows(
            "file_refs",
            resource_id=seeded["revision_id"],
            kind="backup_manifest",
        )
        _assert_no_backup_package_refs(u, package_id)
        assert u.get("jobs", job["job_id"])["status"] == "failed"
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(prepared_keys) <= pending
        assert all(
            runtime.storage.read_if_exists(key) is not None for key in prepared_keys
        )

    assert purge_staged_objects(runtime, set(prepared_keys))
    assert all(runtime.storage.read_if_exists(key) is None for key in prepared_keys)


def test_최종백업검증중_정책변경은_커밋과직렬화된다(review_http_case, monkeypatch):
    runtime, seeded, _, _, post = review_http_case
    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )
    locked = Event()
    release_final_check = Event()
    updater_started = Event()
    lock_policy_graph = backup_service._lock_backup_policy_graph

    def pause_with_graph_locked(u, report_id, expected_inputs):
        lock_policy_graph(u, report_id, expected_inputs)
        locked.set()
        assert release_final_check.wait(5)

    monkeypatch.setattr(
        backup_service, "_lock_backup_policy_graph", pause_with_graph_locked
    )

    def raise_policy():
        updater_started.set()
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            return request_policy_change(
                u,
                seeded["owner_id"],
                "report",
                seeded["report_id"],
                {
                    "expected_policy_version": 1,
                    "target_classification": "L3",
                    "reason": "최종 백업 권한 검증과 경합",
                    "owner_confirmation": True,
                },
                change_mode_checker=lambda: "owner_confirmation",
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        backup_future = pool.submit(execute, runtime, job["job_id"])
        assert locked.wait(5)
        policy_future = pool.submit(raise_policy)
        assert updater_started.wait(5)
        sleep(0.1)
        assert not policy_future.done()
        release_final_check.set()
        assert backup_future.result(timeout=5) is True
        assert policy_future.result(timeout=5)["status"] == "owner_confirmed"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        package = u.one("backup_packages", revision_id=seeded["revision_id"])
        assert package is not None
        assert package["json_ref_id"]
        assert package["manifest_ref_id"]


def test_임시백업준비중_접근이철회되면_참조없이정리예약후삭제재시도(
    review_http_case, monkeypatch
):
    runtime, seeded, _, _, post = review_http_case
    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}

    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_then_revoke(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 2:
            with runtime.engine.begin() as connection:
                begin_withdrawal(UnitOfWork(connection), seeded["owner_id"])
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_revoke)
    assert execute(runtime, job["job_id"]) is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("backup_packages", revision_id=seeded["revision_id"]) is None
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(prepared_keys) <= pending

    original_delete = runtime.storage.delete
    delete_attempts = 0
    failed_key = None

    def fail_first_delete(key):
        nonlocal delete_attempts, failed_key
        delete_attempts += 1
        if delete_attempts == 1:
            failed_key = key
            raise OSError("합성 삭제 일시 실패")
        original_delete(key)

    monkeypatch.setattr(runtime.storage, "delete", fail_first_delete)
    assert purge_staged_objects(runtime, set(prepared_keys)) is False
    with runtime.engine.begin() as connection:
        pending = {
            row["object_key"]
            for row in UnitOfWork(connection).rows("pending_object_deletions")
        }
        assert pending == {failed_key}

    assert purge_staged_objects(runtime, set(prepared_keys)) is True
    with runtime.engine.begin() as connection:
        pending = {
            row["object_key"]
            for row in UnitOfWork(connection).rows("pending_object_deletions")
        }
        assert not (set(prepared_keys) & pending)
    assert all(runtime.storage.read_if_exists(key) is None for key in prepared_keys)


def test_상속원본정책이_임시백업중상향되면_패키지참조를만들지않는다(
    review_http_case, monkeypatch
):
    runtime, seeded, _, _, post = review_http_case
    package_id = str(uuid4())
    monkeypatch.setattr(backup_service, "uid", lambda: package_id)
    document_id = _attach_l1_source(runtime, seeded)
    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}

    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_then_raise_source(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 2:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                request_policy_change(
                    u,
                    seeded["owner_id"],
                    "document",
                    document_id,
                    {
                        "expected_policy_version": 1,
                        "target_classification": "L3",
                        "reason": "백업 준비 중 원본 상향",
                    },
                )
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_raise_source)
    assert execute(runtime, job["job_id"]) is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("backup_packages", revision_id=seeded["revision_id"]) is None
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        assert not u.rows(
            "file_refs", resource_id=seeded["revision_id"], kind="backup_json"
        )
        assert not u.rows(
            "file_refs", resource_id=seeded["revision_id"], kind="backup_manifest"
        )
        _assert_no_backup_package_refs(u, package_id)
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(prepared_keys) <= pending


def test_외부저장대상선택상태에서_l3백업거부는_외부호출과참조가없다(
    review_http_case, monkeypatch
):
    runtime, seeded, _, _, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.one(
            "integrations", user_id=seeded["owner_id"], provider="google"
        )
        destination = u.add(
            "sources",
            user_id=seeded["owner_id"],
            kind="drive",
            purpose="output",
            integration_id=integration["id"],
            device_id=None,
            locator="synthetic-external-destination",
            status="active",
        )
        revision = u.get("report_revisions", seeded["revision_id"])
        delivery_config = dict(revision["delivery_config"])
        delivery_config["output_source_ids"] = [destination["id"]]
        u.change(
            "report_revisions",
            {"id": seeded["revision_id"]},
            delivery_config=delivery_config,
        )
        request_policy_change(
            u,
            seeded["owner_id"],
            "report",
            seeded["report_id"],
            {
                "expected_policy_version": 1,
                "target_classification": "L3",
                "reason": "외부 저장 차단 확인",
                "owner_confirmation": True,
            },
            change_mode_checker=lambda: "owner_confirmation",
        )
        before_refs = {row["id"] for row in u.rows("file_refs")}

    prepare_calls = 0
    original_prepare = backup_service.prepare_object

    def record_private_prepare(storage, data):
        nonlocal prepare_calls
        prepare_calls += 1
        return original_prepare(storage, data)

    monkeypatch.setattr(backup_service, "prepare_object", record_private_prepare)
    external_calls = {"allocate": 0, "write": 0}

    def external_call(name):
        original = getattr(runtime.adapters, name)

        def count(*args, **kwargs):
            external_calls["allocate" if name == "allocate_backup_id" else "write"] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(runtime.adapters, name, count)

    external_call("allocate_backup_id")
    external_call("write_backup_file")
    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    assert_error(response, 403, "CLASSIFICATION_DENIED")
    assert prepare_calls == 0
    assert external_calls == {"allocate": 0, "write": 0}
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("backup_packages", revision_id=seeded["revision_id"]) is None
        assert {row["id"] for row in u.rows("file_refs")} == before_refs


def test_회사_pdf가없는_유효한백업은_출력과패키지참조를_최종승인뒤함께만든다(
    company_case, monkeypatch
):
    request, ids, runtime, company, report, revision = _company_report_without_pdf(
        company_case
    )
    response = request(
        "alice",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        before_refs = {row["id"] for row in u.rows("file_refs")}
        assert not u.rows("report_outputs", revision_id=revision["id"])

    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_without_refs(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert {row["id"] for row in u.rows("file_refs")} == before_refs
            assert not u.rows("report_outputs", revision_id=revision["id"])
            assert not u.rows("backup_packages", revision_id=revision["id"])
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_without_refs)
    monkeypatch.setattr(report_service, "prepare_object", prepare_without_refs)
    assert execute(runtime, job_id) is True

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        outputs = u.rows("report_outputs", revision_id=revision["id"])
        assert [output["audience_key"] for output in outputs] == ["full"]
        package = u.one("backup_packages", revision_id=revision["id"])
        assert package is not None
        refs = {row["id"] for row in u.rows("file_refs")}
        assert len(refs - before_refs) == 3
        assert package["pdf_ref_id"] == outputs[0]["file_ref_id"]
        assert package["json_ref_id"] in refs - before_refs
        assert package["manifest_ref_id"] in refs - before_refs
        assert u.get("jobs", job_id)["status"] == "succeeded"
    assert len(prepared_keys) == 3


def test_회사_pdf임시생성중_정책상향되면_출력과백업참조를모두만들지않는다(
    company_case, monkeypatch
):
    request, ids, runtime, company, report, revision = _company_report_without_pdf(
        company_case
    )
    response = request(
        "alice",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}

    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_then_restrict(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 1:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                request_policy_change(
                    u,
                    ids["alice"],
                    "report",
                    report["id"],
                    {
                        "expected_policy_version": 1,
                        "target_classification": "L3",
                        "reason": "회사 PDF 임시 생성 중 정책 상향",
                    },
                )
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_restrict)
    monkeypatch.setattr(report_service, "prepare_object", prepare_then_restrict)
    assert execute(runtime, job_id) is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("report_outputs", revision_id=revision["id"])
        assert not u.rows("backup_packages", revision_id=revision["id"])
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(prepared_keys) <= pending
    assert purge_staged_objects(runtime, set(prepared_keys))
    assert all(runtime.storage.read_if_exists(key) is None for key in prepared_keys)


def test_회사_pdf렌더실패로_부분생성된임시객체도_삭제예약한다(
    company_case, monkeypatch
):
    request, ids, runtime, company, report, revision = _company_report_without_pdf(
        company_case
    )
    response = request(
        "alice",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}

    prepared_keys = []

    def prepare_then_fail(_runtime, _snapshot, _missing, *, prepared_objects):
        prepared = backup_service.prepare_object(
            runtime.storage, b"private partial PDF"
        )
        prepared_keys.append(prepared.key)
        prepared_objects.append(prepared)
        raise OSError("합성 PDF 렌더 실패")

    monkeypatch.setattr(backup_service, "render_outputs", prepare_then_fail)
    assert execute(runtime, job_id) is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("report_outputs", revision_id=revision["id"])
        assert u.one("backup_packages", revision_id=revision["id"]) is None
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(prepared_keys) <= pending

    assert purge_staged_objects(runtime, set(prepared_keys))
    assert all(runtime.storage.read_if_exists(key) is None for key in prepared_keys)


def test_회사_pdf생성과_최종백업커밋사이_정책변경은_직렬화된다(
    company_case, monkeypatch
):
    request, ids, runtime, company, report, revision = _company_report_without_pdf(
        company_case
    )
    response = request(
        "alice",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]

    locked = Event()
    release_final_check = Event()
    updater_started = Event()
    lock_policy_graph = backup_service._lock_backup_policy_graph

    def pause_with_graph_locked(u, report_id, expected_inputs):
        lock_policy_graph(u, report_id, expected_inputs)
        locked.set()
        assert release_final_check.wait(5)

    monkeypatch.setattr(
        backup_service, "_lock_backup_policy_graph", pause_with_graph_locked
    )

    def raise_policy():
        updater_started.set()
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            return request_policy_change(
                u,
                ids["alice"],
                "report",
                report["id"],
                {
                    "expected_policy_version": 1,
                    "target_classification": "L3",
                    "reason": "회사 백업 최종 커밋과 경합",
                },
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        backup_future = pool.submit(execute, runtime, job_id)
        assert locked.wait(10)
        policy_future = pool.submit(raise_policy)
        assert updater_started.wait(5)
        sleep(0.1)
        assert not policy_future.done()
        release_final_check.set()
        assert backup_future.result(timeout=10) is True
        assert policy_future.result(timeout=10)["status"] == "pending"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        outputs = u.rows("report_outputs", revision_id=revision["id"])
        package = u.one("backup_packages", revision_id=revision["id"])
        assert len(outputs) == 1
        assert package is not None
        assert package["pdf_ref_id"] == outputs[0]["file_ref_id"]
        assert u.get("jobs", job_id)["status"] == "succeeded"


def test_회사멤버십해제와_백업경합은_재시도후부분참조없이끝난다(
    company_case, monkeypatch
):
    from app.modules.auth import companies
    from app.platform.database.store import run_uow_transaction
    from app.use_cases import company_flow

    request, ids, runtime, company, report, revision = _company_report_without_pdf(
        company_case
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        member = companies.membership(u, company["id"], ids["bob"])
        u.change(
            "company_memberships",
            {"id": member["id"]},
            is_admin=True,
            revision=member["revision"] + 1,
        )
        current_company = u.get("companies", company["id"])
        companies.bump_revision(u, current_company, permissions_changed=True)

    response = request(
        "bob",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_company = u.get("companies", company["id"])
        member = companies.membership(u, company["id"], ids["alice"])
        body = {
            "expected_company_revision": current_company["revision"],
            "expected_member_revision": member["revision"],
            "active": False,
            "is_admin": False,
        }
    path = {"company_id": company["id"], "user_id": ids["alice"]}
    backup_locked = Event()
    release_backup = Event()
    lock_graph = backup_service._lock_backup_policy_graph

    def pause_final_backup(u, report_id, expected_inputs):
        lock_graph(u, report_id, expected_inputs)
        backup_locked.set()
        assert release_backup.wait(5)

    monkeypatch.setattr(backup_service, "_lock_backup_policy_graph", pause_final_backup)

    def revoke_membership():
        def update_membership(u):
            operation = "setCompanyMembership"
            participants = company_flow.lock_participants(
                u, operation, ids["bob"], body, path
            )
            u.lock_users(*participants)
            return company_flow.change_membership(
                u, ids["bob"], body, path, {}, runtime
            )

        return run_uow_transaction(runtime.engine, update_membership)

    with ThreadPoolExecutor(max_workers=2) as pool:
        backup_future = pool.submit(execute, runtime, job_id)
        assert backup_locked.wait(10)
        revoke_future = pool.submit(revoke_membership)
        sleep(0.1)
        assert not revoke_future.done()
        release_backup.set()
        backup_result = backup_future.result(timeout=15)
        revoke_future.result(timeout=15)
        revocation_committed = True

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        package = u.one("backup_packages", revision_id=revision["id"])
        outputs = u.rows("report_outputs", revision_id=revision["id"])
        refs = {row["id"] for row in u.rows("file_refs")}
        member = companies.membership(u, company["id"], ids["alice"])
        assert bool(package) == backup_result
        assert bool(outputs) == backup_result
        if backup_result:
            assert {
                package["pdf_ref_id"],
                package["json_ref_id"],
                package["manifest_ref_id"],
                outputs[0]["file_ref_id"],
            } <= refs
        else:
            assert refs == before_refs
        assert member["active"] is (not revocation_committed)
        assert member["is_admin"] is (not revocation_committed)
        assert backup_result is True
        assert u.get("jobs", job_id)["status"] == "succeeded"


def test_회사멤버십해제가_백업최종검증보다먼저끝나면_패키지참조가없다(
    company_case, monkeypatch
):
    from app.modules.auth import companies
    from app.platform.database.store import run_uow_transaction
    from app.use_cases import company_flow

    request, ids, runtime, company, _, revision = _company_report_without_pdf(
        company_case
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        member = companies.membership(u, company["id"], ids["bob"])
        u.change(
            "company_memberships",
            {"id": member["id"]},
            is_admin=True,
            revision=member["revision"] + 1,
        )
        companies.bump_revision(
            u, u.get("companies", company["id"]), permissions_changed=True
        )

    response = request(
        "alice",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}
        u = UnitOfWork(connection)
        company_row = u.get("companies", company["id"])
        owner_membership = companies.membership(u, company["id"], ids["alice"])
        body = {
            "expected_company_revision": company_row["revision"],
            "expected_member_revision": owner_membership["revision"],
            "active": False,
            "is_admin": False,
        }
    path = {"company_id": company["id"], "user_id": ids["alice"]}

    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_then_revoke(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 1:

            def revoke(u):
                participants = company_flow.lock_participants(
                    u, "setCompanyMembership", ids["bob"], body, path
                )
                u.lock_users(*participants)
                return company_flow.change_membership(
                    u, ids["bob"], body, path, {}, runtime
                )

            run_uow_transaction(runtime.engine, revoke)
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_revoke)
    assert execute(runtime, job_id) is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("backup_packages", revision_id=revision["id"]) is None
        assert not u.rows("report_outputs", revision_id=revision["id"])
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        member = companies.membership(u, company["id"], ids["alice"])
        assert member["active"] is False
        assert u.get("jobs", job_id)["status"] == "failed"
        assert {row["object_key"] for row in u.rows("pending_object_deletions")} >= set(
            prepared_keys
        )


def test_보고서요청거부와_백업확정은_원본부터잠가_교착없이직렬화된다(
    company_case, monkeypatch
):
    from app.modules import classification
    from app.modules.auth import companies
    from app.modules.classification.changes import decide_policy_request
    from app.platform.database.store import run_uow_transaction

    request_http, ids, runtime, company, report, revision = _company_report_without_pdf(
        company_case
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        member = companies.membership(u, company["id"], ids["bob"])
        u.change(
            "company_memberships",
            {"id": member["id"]},
            is_admin=True,
            revision=member["revision"] + 1,
        )
        companies.bump_revision(
            u, u.get("companies", company["id"]), permissions_changed=True
        )
        document = u.add(
            "documents",
            owner_id=None,
            owner_kind="company",
            owner_company_id=company["id"],
            created_by=ids["alice"],
            source_id=None,
            external_id=None,
            title="합성 백업 원본",
            latest_version_id=None,
            tracked=False,
        )
        initialize_policy(u, "document", document["id"], "L1", ids["alice"])
        version = u.add(
            "document_versions",
            owner_id=None,
            owner_kind="company",
            owner_company_id=company["id"],
            created_by=ids["alice"],
            document_id=document["id"],
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=None,
            extraction_version="test",
            extracted_text="합성 출처 내용",
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change("documents", {"id": document["id"]}, latest_version_id=version["id"])
        source_ref = {
            "kind": "document",
            "version_id": version["id"],
            "locator": "본문",
            "extraction_version": "test",
        }
        u.change(
            "report_revisions",
            {"id": revision["id"]},
            source_refs=[source_ref],
        )
        u.change(
            "reports",
            {"id": report["id"]},
            state_version=report["state_version"] + 1,
        )
        pending = classification.request_policy_change(
            u,
            ids["alice"],
            "report",
            report["id"],
            {
                "target_classification": "L1",
                "expected_policy_version": 1,
                "reason": "잠금 경합 회귀",
            },
            change_mode_checker=lambda: "independent_review",
        )
        reassessment = u.one(
            "jobs",
            kind="classification_reassessment",
            target_id=report["id"],
            status="pending",
        )
        assert reassessment is not None

    assert execute(runtime, reassessment["id"]) is True
    response = request_http(
        "alice",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]

    source_locked = Event()
    release_backup = Event()
    report_lock_attempted = Event()
    lock_graph = backup_service._lock_backup_policy_graph
    original_resource_row = classification.changes.resource_row

    def pause_after_input_locks(u, report_id, expected_inputs):
        classification.service.lock_policy_input_graph(u, "report", report_id)
        source_locked.set()
        assert release_backup.wait(5)
        lock_graph(u, report_id, expected_inputs)

    def observe_report_lock(u, resource_type, resource_id, *, lock=False):
        if resource_type == "report" and lock:
            report_lock_attempted.set()
        return original_resource_row(u, resource_type, resource_id, lock=lock)

    monkeypatch.setattr(
        backup_service, "_lock_backup_policy_graph", pause_after_input_locks
    )
    monkeypatch.setattr(classification.changes, "resource_row", observe_report_lock)

    def reject_request():
        def reject(u):
            return decide_policy_request(
                u,
                ids["bob"],
                pending["id"],
                {
                    "decision": "reject",
                    "expected_policy_version": pending["policy_version"],
                    "reason": "독립 검토 완료",
                },
            )

        return run_uow_transaction(runtime.engine, reject)

    with ThreadPoolExecutor(max_workers=2) as pool:
        backup_future = pool.submit(execute, runtime, job_id)
        assert source_locked.wait(10)
        decision_future = pool.submit(reject_request)
        sleep(0.1)
        assert not decision_future.done()
        assert not report_lock_attempted.is_set()
        release_backup.set()
        assert backup_future.result(timeout=15) is True
        decision = decision_future.result(timeout=15)

    assert decision["status"] == "rejected"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("backup_packages", revision_id=revision["id"]) is not None
        assert u.get("jobs", job_id)["status"] == "succeeded"
        assert (
            u.one("classification_requests", id=pending["id"])["status"] == "rejected"
        )


def test_계정탈퇴가_백업실행권보다먼저잠기면_외부저장없이백업을취소한다(
    company_case, monkeypatch
):
    from app.modules.auth import companies
    from app.modules.auth import service as auth_service

    request, ids, runtime, company, report, revision = _company_report_without_pdf(
        company_case
    )
    response = request(
        "alice",
        "POST",
        f"/report-revisions/{revision['id']}/backups",
        json={},
    )
    assert response.status_code == 202, response.json()
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}

    user_locked = Event()
    release_withdrawal = Event()
    original_withdraw_user = companies.withdraw_user

    def pause_after_user_lock(u, actor):
        user_locked.set()
        assert release_withdrawal.wait(5)
        return original_withdraw_user(u, actor)

    monkeypatch.setattr(companies, "withdraw_user", pause_after_user_lock)
    storage_calls = 0
    original_prepare = backup_service.prepare_object

    def count_storage_calls(storage, data):
        nonlocal storage_calls
        storage_calls += 1
        return original_prepare(storage, data)

    monkeypatch.setattr(backup_service, "prepare_object", count_storage_calls)

    def withdraw():
        with runtime.engine.begin() as connection:
            return auth_service.begin_withdrawal(UnitOfWork(connection), ids["alice"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        withdrawal_future = pool.submit(withdraw)
        assert user_locked.wait(5)
        backup_future = pool.submit(execute, runtime, job_id)
        sleep(0.1)
        assert not backup_future.done()
        release_withdrawal.set()
        withdrawal_future.result(timeout=10)
        assert backup_future.result(timeout=10) is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("users", ids["alice"])["status"] == "withdrawing"
        assert u.one("backup_packages", revision_id=revision["id"]) is None
        assert not u.rows("report_outputs", revision_id=revision["id"])
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        assert u.get("jobs", job_id)["status"] == "pending"
    assert storage_calls == 0


def test_백업DB재시도는_교착상태를세번까지만실행한다(review_http_case):
    from app.platform.database.store import run_db_transaction

    runtime, *_ = review_http_case
    attempts = 0

    class Deadlock(Exception):
        sqlstate = "40P01"

    def always_deadlock(_connection):
        nonlocal attempts
        attempts += 1
        raise DBAPIError("synthetic deadlock", None, Deadlock(), False)

    with pytest.raises(DBAPIError):
        run_db_transaction(runtime.engine, always_deadlock)

    assert attempts == 3


def test_백업최종DB재시도소진은_파일참조없이정리예약한다(review_http_case, monkeypatch):
    runtime, seeded, _, _, post = review_http_case
    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )
    with runtime.engine.begin() as connection:
        before_refs = {row["id"] for row in UnitOfWork(connection).rows("file_refs")}

    from app.platform.database.store import run_db_transaction

    calls = 0
    attempts = 0
    staged_keys = []
    original_prepare = backup_service.prepare_object
    original_transaction = backup_service.run_db_transaction

    class Deadlock(Exception):
        sqlstate = "40P01"

    def record_prepare(storage, data):
        prepared = original_prepare(storage, data)
        staged_keys.append(prepared.key)
        return prepared

    def exhaust_final_commit(engine, action, **kwargs):
        nonlocal calls, attempts
        calls += 1
        if calls < 3:
            return original_transaction(engine, action, **kwargs)

        def deadlock(_connection):
            nonlocal attempts
            attempts += 1
            raise DBAPIError("synthetic deadlock", None, Deadlock(), False)

        return run_db_transaction(engine, deadlock, **kwargs)

    monkeypatch.setattr(backup_service, "prepare_object", record_prepare)
    monkeypatch.setattr(backup_service, "run_db_transaction", exhaust_final_commit)
    assert execute(runtime, job["job_id"]) is False
    assert calls == 3
    assert attempts == 3

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("backup_packages", revision_id=seeded["revision_id"]) is None
        assert {row["id"] for row in u.rows("file_refs")} == before_refs
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(staged_keys) <= pending

    assert purge_staged_objects(runtime, set(staged_keys))
    assert all(runtime.storage.read_if_exists(key) is None for key in staged_keys)


def test_최종백업검증중_고정원본만료는_원본행잠금뒤직렬화된다(
    review_http_case, monkeypatch
):
    runtime, seeded, _, _, post = review_http_case
    document_id = _attach_l1_source(runtime, seeded)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version = u.one("document_versions", document_id=document_id)
        u.change(
            "document_versions",
            {"id": version["id"]},
            expires_at=u.timestamp + timedelta(days=1),
        )
        version_id = version["id"]

    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )
    locked = Event()
    release_backup = Event()
    expiry_started = Event()
    lock_graph = backup_service._lock_backup_policy_graph

    def pause_with_lineage_locked(u, report_id, expected_inputs):
        lock_graph(u, report_id, expected_inputs)
        locked.set()
        assert release_backup.wait(5)

    monkeypatch.setattr(
        backup_service, "_lock_backup_policy_graph", pause_with_lineage_locked
    )

    def expire_source():
        from app.modules.lifecycle.purge import expire_due

        expiry_started.set()
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "document_versions",
                {"id": version_id},
                expires_at=u.timestamp - timedelta(seconds=1),
            )
            expire_due(u, runtime)

    with ThreadPoolExecutor(max_workers=2) as pool:
        backup_future = pool.submit(execute, runtime, job["job_id"])
        assert locked.wait(10)
        expiry_future = pool.submit(expire_source)
        assert expiry_started.wait(5)
        sleep(0.1)
        assert not expiry_future.done()
        release_backup.set()
        assert backup_future.result(timeout=10) is True
        expiry_future.result(timeout=10)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        package = u.one("backup_packages", revision_id=seeded["revision_id"])
        version = u.one("document_versions", id=version_id, live=False)
        assert package is not None
        assert version is None or version["access_state"] == "purged"


def test_불확정커밋뒤_임시삭제는_생성된참조와_같은객체잠금으로직렬화된다(
    review_http_case,
):
    runtime, seeded, _, _, _ = review_http_case
    data = b"prepared backup bytes"
    prepared = backup_service.prepare_object(runtime.storage, data)
    ref_created = Event()
    release_commit = Event()

    def commit_reference():
        with runtime.engine.begin() as connection:
            ref = backup_service.create_ref(
                UnitOfWork(connection),
                runtime.storage,
                seeded["owner_id"],
                "source",
                str(uuid4()),
                "prepared.txt",
                "text/plain",
                data,
                prepared=prepared,
            )
            ref_created.set()
            assert release_commit.wait(5)
            return ref["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        reference_future = pool.submit(commit_reference)
        assert ref_created.wait(5)
        cleanup_future = pool.submit(
            backup_service._queue_unreferenced_prepared_objects,
            runtime,
            [prepared],
        )
        sleep(0.1)
        assert not cleanup_future.done()
        release_commit.set()
        ref_id = reference_future.result(timeout=5)
        cleanup_future.result(timeout=5)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("file_refs", ref_id)["blob_id"]
        assert not u.one("pending_object_deletions", object_key=prepared.key)
        assert runtime.storage.read_if_exists(prepared.key) == data


def test_S3임시객체는_KMS로암호화한다():
    from app.platform.storage.files import S3Storage

    class Client:
        def __init__(self):
            self.calls = []

        def put_object(self, **kwargs):
            self.calls.append(kwargs)

    storage = S3Storage.__new__(S3Storage)
    storage.client = Client()
    storage.bucket = "private-test-bucket"
    storage.key_id = "test-kms-key"

    storage.put("temporary/backup", b"encrypted temp")

    assert storage.client.calls == [
        {
            "Bucket": "private-test-bucket",
            "Key": "temporary/backup",
            "Body": b"encrypted temp",
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": "test-kms-key",
        }
    ]


def test_백업중_원본만료는_행위자잠금뒤최종검증으로거부된다(
    review_http_case, monkeypatch
):
    from app.modules.auth import lock_users_for_maintenance
    from app.modules.classification import initialize_policy
    from app.modules.lifecycle.purge import expire_due
    from app.platform.database.store import run_uow_transaction
    from app.platform.storage.files import create_ref

    runtime, seeded, _, _, post = review_http_case
    package_id = str(uuid4())
    monkeypatch.setattr(backup_service, "uid", lambda: package_id)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        owner_id = seeded["owner_id"]
        document_row = u.add(
            "documents",
            owner_id=owner_id,
            source_id=None,
            external_id=None,
            title="만료 경합 원본",
            latest_version_id=None,
            tracked=False,
        )
        initialize_policy(u, "document", document_row["id"], "L1", owner_id)
        version_id = str(uuid4())
        file_ref = create_ref(
            u,
            runtime.storage,
            owner_id,
            "source",
            version_id,
            "source.txt",
            "text/plain",
            b"source content",
            expires_at=u.timestamp + timedelta(days=1),
        )
        version = u.add(
            "document_versions",
            id=version_id,
            owner_id=owner_id,
            document_id=document_row["id"],
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=file_ref["id"],
            extraction_version="test",
            extracted_text="원본 내용",
            extraction_metadata={},
            source_modified_at=None,
            expires_at=u.timestamp + timedelta(days=1),
        )
        u.change(
            "documents", {"id": document_row["id"]}, latest_version_id=version["id"]
        )
        u.add(
            "resource_grants",
            resource_kind="file_ref",
            resource_id=file_ref["id"],
            user_id=seeded["reviewer_id"],
            role="read",
            scope={},
            valid_until=u.timestamp + timedelta(days=1),
            revoked_at=None,
        )
        u.change(
            "report_revisions",
            {"id": seeded["revision_id"]},
            source_refs=[
                {
                    "kind": "document",
                    "version_id": version["id"],
                    "locator": "본문",
                    "extraction_version": "test",
                }
            ],
        )
        report = u.get("reports", seeded["report_id"])
        u.change(
            "reports",
            {"id": report["id"]},
            state_version=report["state_version"] + 1,
        )

    response = post(
        "owner",
        f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
        {},
        str(uuid4()),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )
    owner_locked = Event()
    release_backup = Event()
    maintenance_started = Event()
    lock_graph = backup_service._lock_backup_policy_graph

    def pause_with_owner_lock(u, report_id, expected_inputs):
        from app.modules.classification.service import lock_policy_input_graph

        lock_policy_input_graph(u, "report", report_id)
        owner_locked.set()
        assert release_backup.wait(5)
        lock_graph(u, report_id, expected_inputs)

    monkeypatch.setattr(
        backup_service, "_lock_backup_policy_graph", pause_with_owner_lock
    )

    def expire_source():
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "document_versions",
                {"id": version_id},
                expires_at=u.timestamp - timedelta(seconds=1),
            )
            u.change(
                "file_refs",
                {"id": file_ref["id"]},
                expires_at=u.timestamp - timedelta(seconds=1),
            )

        def maintenance(u):
            maintenance_started.set()
            lock_users_for_maintenance(u)
            expire_due(u, runtime)

        return run_uow_transaction(runtime.engine, maintenance)

    with ThreadPoolExecutor(max_workers=2) as pool:
        backup_future = pool.submit(execute, runtime, job["job_id"])
        assert owner_locked.wait(10)
        expiry_future = pool.submit(expire_source)
        assert maintenance_started.wait(5)
        sleep(0.1)
        assert not expiry_future.done()
        release_backup.set()
        backup_result = backup_future.result(timeout=20)
        expiry_future.result(timeout=20)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        package = u.one("backup_packages", revision_id=seeded["revision_id"])
        version_after = u.one("document_versions", id=version_id, live=False)
        assert backup_result is False
        assert package is None
        assert version_after is None or version_after["access_state"] == "purged"
        assert u.get("jobs", job["job_id"])["status"] == "failed"
        assert not u.rows(
            "file_refs", resource_id=seeded["revision_id"], kind="backup_json"
        )
        assert not u.rows(
            "file_refs", resource_id=seeded["revision_id"], kind="backup_manifest"
        )
        _assert_no_backup_package_refs(u, package_id)
