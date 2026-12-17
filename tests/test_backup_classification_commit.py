"""백업 생성 중 달라진 분류 정책을 최종 커밋에서 다시 확인한다."""

from uuid import uuid4

from app.modules.lifecycle import service as backup_service
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import purge_staged_objects
from app.workers.engine import execute
from tests.api_contract_checks import assert_success

pytest_plugins = ("tests.test_report_edit_conflicts",)


def test_서명자료준비중_확인상태가바뀌면_백업참조를만들지않고_임시객체를정리한다(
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

    original_prepare = backup_service.prepare_object
    prepared_keys = []

    def prepare_then_change_policy(storage, data):
        prepared = original_prepare(storage, data)
        prepared_keys.append(prepared.key)
        if len(prepared_keys) == 2:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                u.change(
                    "classification_policies",
                    {"resource_type": "report", "resource_id": seeded["report_id"]},
                    confirmation_state="unconfirmed",
                    policy_version=2,
                )
        return prepared

    monkeypatch.setattr(backup_service, "prepare_object", prepare_then_change_policy)
    assert execute(runtime, job["job_id"]) is False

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

    assert purge_staged_objects(runtime, set(prepared_keys))
    assert all(runtime.storage.read_if_exists(key) is None for key in prepared_keys)
