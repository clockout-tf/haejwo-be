"""독립 조직 업무 맥락의 기밀 경계 회귀."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.classification import authorize_resource_access, set_source_default
from app.modules.document.extraction import ExtractedDocument
from app.modules.document.service import persist_document
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import LocalStorage
from app.use_cases.classification_flow import can_read_classification_resource
from tests.test_input_readiness import _add_valid_input

pytest_plugins = ["tests.test_input_readiness"]


def _set_team_context(case):
    engine = case["engine"]
    owner_id = case["ids"]["author"]
    reviewer_id = case["ids"]["reviewer"]
    context = {"kind": "team", "org_id": None}
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        team = uow.add("organizations", name="가상 독립 조직")
        context["org_id"] = team["id"]
        for user_id in (owner_id, reviewer_id):
            uow.add(
                "org_memberships",
                org_id=team["id"],
                user_id=user_id,
                is_admin=user_id == owner_id,
                active=True,
            )
        uow.change("workflows", {"id": case["workflow"]["id"]}, work_context=context)
        uow.change("workflow_runs", {"id": case["run"]["id"]}, work_context=context)
    return team["id"]


def _add_team_document(case, team_id, *, personal=False):
    engine = case["engine"]
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        item = _add_valid_input(uow, case, case["run"]["id"], f"team-{uuid4()}")
        version = uow.get("document_versions", item["document_version_id"])
        document = uow.get("documents", version["document_id"])
        context = (
            {"kind": "personal"}
            if personal
            else {
                "kind": "team",
                "org_id": team_id,
            }
        )
        uow.change("documents", {"id": document["id"]}, work_context=context)
        policy = uow.one(
            "classification_policies",
            resource_type="document",
            resource_id=document["id"],
        )
        uow.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        return document, version


def _add_file_grant(uow, actor_id, file_ref_id, *, revoked_at=None):
    uow.add(
        "resource_grants",
        resource_kind="file_ref",
        resource_id=file_ref_id,
        user_id=actor_id,
        role="reader",
        scope={},
        valid_until=uow.timestamp.replace(year=uow.timestamp.year + 1),
        revoked_at=revoked_at,
    )


def test_독립조직_활성구성원은_기존파일권한과_업무맥락이_모두있을때_읽는다(
    input_case,
):
    case = input_case
    team_id = _set_team_context(case)
    document, version = _add_team_document(case, team_id)
    actor_id = case["ids"]["reviewer"]
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        _add_file_grant(uow, actor_id, version["file_ref_id"])
        policy = authorize_resource_access(
            uow, actor_id, "document", document["id"], "read"
        )
        assert can_read_classification_resource(uow, actor_id, policy)


def test_팀자료_소유자도_조직에서_탈퇴하면_읽지못한다(input_case):
    case = input_case
    team_id = _set_team_context(case)
    document, _ = _add_team_document(case, team_id)
    owner_id = case["ids"]["author"]
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        uow.change(
            "org_memberships",
            {"org_id": team_id, "user_id": owner_id},
            active=False,
        )
        with pytest.raises(AppError) as error:
            authorize_resource_access(uow, owner_id, "document", document["id"], "read")
    assert error.value.info["code"] == "CLASSIFICATION_DENIED"


def test_개인자료_소유자는_조직맥락이_없으면_계속_읽을수있다(input_case):
    case = input_case
    owner_id = case["ids"]["author"]
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        item = _add_valid_input(uow, case, case["run"]["id"], f"personal-{uuid4()}")
        version = uow.get("document_versions", item["document_version_id"])
        document = uow.get("documents", version["document_id"])
        policy = uow.one(
            "classification_policies",
            resource_type="document",
            resource_id=document["id"],
        )
        uow.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        assert (
            authorize_resource_access(
                uow, owner_id, "document", document["id"], "read"
            ).classification
            == "L2"
        )


def test_조직에_속하지_않은_사용자는_파일권한만으로_읽지못한다(input_case):
    case = input_case
    team_id = _set_team_context(case)
    document, version = _add_team_document(case, team_id)
    actor_id = case["ids"]["reviewer"]
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        uow.change(
            "org_memberships",
            {"org_id": team_id, "user_id": actor_id},
            active=False,
        )
        _add_file_grant(uow, actor_id, version["file_ref_id"])
        with pytest.raises(AppError) as error:
            authorize_resource_access(uow, actor_id, "document", document["id"], "read")
        assert error.value.info["code"] == "CLASSIFICATION_DENIED"


def test_철회된파일권한은_조직구성원이어도_읽지못한다(input_case):
    case = input_case
    team_id = _set_team_context(case)
    document, version = _add_team_document(case, team_id)
    actor_id = case["ids"]["reviewer"]
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        _add_file_grant(uow, actor_id, version["file_ref_id"], revoked_at=uow.timestamp)
        assert not can_read_classification_resource(
            uow,
            actor_id,
            authorize_resource_access(
                uow, actor_id, "document", document["id"], "read"
            ),
        )


def test_개인자료는_소유자의_조직가입으로_공유자료가_되지않는다(input_case):
    case = input_case
    team_id = _set_team_context(case)
    document, _ = _add_team_document(case, team_id, personal=True)
    with case["engine"].begin() as connection:
        with pytest.raises(AppError) as error:
            authorize_resource_access(
                UnitOfWork(connection),
                case["ids"]["reviewer"],
                "document",
                document["id"],
                "read",
            )
    assert error.value.info["code"] == "CLASSIFICATION_DENIED"


def test_업무와_실행의_조직맥락이_다르면_차단한다(input_case):
    case = input_case
    team_id = _set_team_context(case)
    document, _ = _add_team_document(case, team_id)
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        other_team = uow.add("organizations", name="다른 가상 조직")
        uow.change(
            "workflow_runs",
            {"id": case["run"]["id"]},
            work_context={"kind": "team", "org_id": other_team["id"]},
        )
        with pytest.raises(AppError) as error:
            authorize_resource_access(
                uow,
                case["ids"]["reviewer"],
                "document",
                document["id"],
                "read",
            )
    assert error.value.info["code"] == "CLASSIFICATION_DENIED"


def test_새팀문서는_조직별출처기본값을_사용하고_기존개인문맥은_유지한다(
    input_case, tmp_path
):
    case = input_case
    team_id = _set_team_context(case)
    owner_id = case["ids"]["author"]
    data = b"team scoped source default"
    storage = LocalStorage(tmp_path / "team-source-default")
    app = SimpleNamespace(storage=storage, adapters=None)
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        source = uow.add(
            "sources",
            user_id=owner_id,
            kind="manual",
            purpose="classification_default_test",
            integration_id=None,
            device_id=None,
            locator=f"team-source-{uuid4()}",
            status="active",
        )
        set_source_default(
            uow,
            owner_id,
            source["id"],
            "organization",
            team_id,
            {"expected_policy_version": 1, "classification_default": "L1"},
        )
        run = uow.get("workflow_runs", case["run"]["id"])
        item = {
            "source_kind": "drive",
            "source_id": source["id"],
            "external_id": f"new-{uuid4()}",
        }
        persist_document(
            uow,
            app,
            item,
            run,
            data,
            "team.txt",
            "text/plain",
            prepared_text=ExtractedDocument(data.decode(), [], []),
        )
        created = uow.one("documents", owner_id=owner_id, source_id=source["id"])
        created_policy = uow.one(
            "classification_policies",
            resource_type="document",
            resource_id=created["id"],
        )

        personal_item = _add_valid_input(
            uow, case, case["run"]["id"], f"personal-{uuid4()}"
        )
        personal_version = uow.get(
            "document_versions", personal_item["document_version_id"]
        )
        personal_doc = uow.get("documents", personal_version["document_id"])
        uow.change(
            "documents",
            {"id": personal_doc["id"]},
            source_id=source["id"],
            external_id="existing-personal-source",
            work_context={"kind": "personal"},
        )
        persist_document(
            uow,
            app,
            {
                "source_kind": "drive",
                "source_id": source["id"],
                "external_id": "existing-personal-source",
            },
            run,
            "유효한 입력".encode(),
            "existing.txt",
            "text/plain",
            prepared_text=ExtractedDocument("유효한 입력", [], []),
        )
        reused = uow.get("documents", personal_doc["id"])

    assert created["work_context"] == {"kind": "team", "org_id": team_id}
    assert created_policy["classification"] == "L1"
    assert reused["work_context"] == {"kind": "personal"}


@pytest.mark.parametrize("mismatched_context", [None, "other_team"])
def test_업무와_실행맥락이_다르면_문서와_분류정책을_저장하지않는다(
    input_case, tmp_path, mismatched_context
):
    case = input_case
    _set_team_context(case)
    owner_id = case["ids"]["author"]
    storage = LocalStorage(tmp_path / f"mismatched-context-{uuid4()}")
    app = SimpleNamespace(storage=storage, adapters=None)
    data = b"must not persist on conflicting context"
    with case["engine"].begin() as connection:
        uow = UnitOfWork(connection)
        source = uow.add(
            "sources",
            user_id=owner_id,
            kind="manual",
            purpose="classification_default_test",
            integration_id=None,
            device_id=None,
            locator=f"mismatched-source-{uuid4()}",
            status="active",
        )
        run = uow.get("workflow_runs", case["run"]["id"])
        if mismatched_context == "other_team":
            other_team = uow.add("organizations", name="충돌하는 독립 조직")
            run["work_context"] = {"kind": "team", "org_id": other_team["id"]}
        else:
            run["work_context"] = None
        documents_before = len(uow.rows("documents", owner_id=owner_id))
        policies_before = len(uow.rows("classification_policies"))

        with pytest.raises(AppError) as error:
            persist_document(
                uow,
                app,
                {
                    "source_kind": "drive",
                    "source_id": source["id"],
                    "external_id": f"mismatch-{uuid4()}",
                },
                run,
                data,
                "mismatch.txt",
                "text/plain",
                prepared_text=ExtractedDocument(data.decode(), [], []),
            )

        assert error.value.info["code"] == "CLASSIFICATION_DENIED"
        assert len(uow.rows("documents", owner_id=owner_id)) == documents_before
        assert len(uow.rows("classification_policies")) == policies_before
