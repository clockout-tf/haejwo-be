"""백업 생성 중 달라진 분류 정책을 최종 커밋에서 다시 확인한다."""

from threading import Event, Thread
from uuid import uuid4

import pytest

from app.modules.lifecycle import service as backup_service
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import S3Storage, purge_staged_objects
from app.workers.engine import execute
from tests.api_contract_checks import assert_success

pytest_plugins = ("tests.test_report_edit_conflicts",)


def test_S3임시객체는_KMS_암호화로만_저장한다():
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


@pytest.mark.parametrize("change", ["unconfirmed", "l1_to_l3"])
def test_서명자료준비중_정책이바뀌면_백업참조를만들지않고_임시객체를정리한다(
    review_http_case, monkeypatch, change
):
    runtime, seeded, _, _, post = review_http_case

    if change == "l1_to_l3":
        with runtime.engine.begin() as connection:
            UnitOfWork(connection).change(
                "classification_policies",
                {"resource_type": "report", "resource_id": seeded["report_id"]},
                classification="L1",
                confirmation_state="confirmed",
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

    original_prepare = backup_service.prepare_object
    prepared_keys = []
    external_calls = []

    def count_external_backup_write(*args, **kwargs):
        external_calls.append((args, kwargs))
        raise AssertionError("denied backups must not call external storage")

    monkeypatch.setattr(
        runtime.adapters.google,
        "write_backup_file",
        count_external_backup_write,
    )

    def prepare_then_change_policy(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 2:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                if change == "unconfirmed":
                    u.change(
                        "classification_policies",
                        {"resource_type": "report", "resource_id": seeded["report_id"]},
                        confirmation_state="unconfirmed",
                        policy_version=2,
                    )
                elif change == "l1_to_l3":
                    u.change(
                        "classification_policies",
                        {"resource_type": "report", "resource_id": seeded["report_id"]},
                        classification="L3",
                        policy_version=2,
                    )
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_change_policy)
    assert execute(runtime, job["job_id"]) is False
    assert not external_calls

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("backup_packages", revision_id=seeded["revision_id"])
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
        assert u.get("jobs", job["job_id"])["status"] == "failed"
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(prepared_keys) <= pending
        assert all(
            runtime.storage.read_if_exists(key) is not None for key in prepared_keys
        )

    original_delete = runtime.storage.delete
    failed_delete = set()

    def fail_once(key):
        if key == prepared_keys[0] and key not in failed_delete:
            failed_delete.add(key)
            raise OSError("temporary delete failure")
        return original_delete(key)

    monkeypatch.setattr(runtime.storage, "delete", fail_once)
    assert not purge_staged_objects(runtime, set(prepared_keys))
    with runtime.engine.begin() as connection:
        pending = {
            row["object_key"]
            for row in UnitOfWork(connection).rows("pending_object_deletions")
        }
        assert prepared_keys[0] in pending
        assert runtime.storage.read_if_exists(prepared_keys[0]) is not None
    assert purge_staged_objects(runtime, set(prepared_keys))
    assert all(runtime.storage.read_if_exists(key) is None for key in prepared_keys)


def test_최종인가와패키지확정사이에_정책변경이직렬화된다(review_http_case, monkeypatch):
    from app.modules import classification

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

    original_authorize = classification.authorize_resource_access
    update_started = Event()
    update_finished = Event()
    update_errors = []
    authorizations = 0

    def update_policy():
        update_started.set()
        try:
            with runtime.engine.begin() as connection:
                UnitOfWork(connection).change(
                    "classification_policies",
                    {"resource_type": "report", "resource_id": seeded["report_id"]},
                    classification="L3",
                    policy_version=2,
                )
        except Exception as exc:  # surfaced in the main test thread
            update_errors.append(exc)
        finally:
            update_finished.set()

    def authorize_then_race(u, actor, resource_type, resource_id, capability):
        nonlocal authorizations
        if resource_type == "report" and capability == "export":
            authorizations += 1
            if authorizations == 2:
                thread = Thread(target=update_policy)
                thread.start()
                assert update_started.wait(timeout=2)
                assert not update_finished.wait(timeout=0.1)
        return original_authorize(u, actor, resource_type, resource_id, capability)

    monkeypatch.setattr(
        classification, "authorize_resource_access", authorize_then_race
    )
    assert execute(runtime, job["job_id"]) is True
    assert update_finished.wait(timeout=2)
    assert not update_errors

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.rows("backup_packages", revision_id=seeded["revision_id"])
        assert (
            u.one(
                "classification_policies",
                resource_type="report",
                resource_id=seeded["report_id"],
            )["classification"]
            == "L3"
        )


def test_상속원본의_정책강화후에는_백업패키지와참조를확정하지않는다(
    review_http_case, monkeypatch
):
    from app.modules.classification import initialize_policy

    runtime, seeded, _, _, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        document = u.add(
            "documents",
            owner_id=seeded["reviewer_id"],
            source_id=None,
            external_id=None,
            title="백업 상속 원본",
            latest_version_id=None,
            tracked=False,
        )
        version = u.add(
            "document_versions",
            owner_id=seeded["reviewer_id"],
            document_id=document["id"],
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=None,
            extraction_version="test",
            extracted_text="근거",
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
        initialize_policy(u, "document", document["id"], "L1", seeded["reviewer_id"])
        u.change(
            "classification_policies",
            {"resource_type": "report", "resource_id": seeded["report_id"]},
            classification="L1",
            confirmation_state="confirmed",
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
    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_then_raise_source(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 2:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                u.change(
                    "classification_policies",
                    {"resource_type": "document", "resource_id": document["id"]},
                    classification="L3",
                    policy_version=2,
                )
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_raise_source)
    assert execute(runtime, job["job_id"]) is False
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("backup_packages", revision_id=seeded["revision_id"])
        assert not u.rows(
            "file_refs", resource_id=seeded["revision_id"], kind="backup_json"
        )
        assert not u.rows(
            "file_refs", resource_id=seeded["revision_id"], kind="backup_manifest"
        )
        pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
        assert set(prepared_keys) <= pending
