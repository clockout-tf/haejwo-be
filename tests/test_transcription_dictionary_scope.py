"""Team dictionaries must follow explicit workflow ownership context."""

from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.modules.transcription.service import dictionary_for_run
from app.modules.workflow import run_access
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork


@pytest.fixture
def database(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def _user(u, label: str) -> dict:
    return u.add(
        "users",
        google_sub=f"stt-dictionary-{label}-{uuid4()}",
        email=f"{label}-{uuid4()}@example.test",
        display_name=label,
        status="active",
        state_version=1,
    )


def _dictionary(u, org_id: str, template_id: str, owner_id: str, term: str) -> str:
    dictionary = u.add("dictionaries", org_id=org_id, scope=template_id)
    version = u.add(
        "dictionary_versions",
        dictionary_id=dictionary["id"],
        version_no=1,
        entries=[
            {
                "term": term,
                "standard_form": f"표준 {term}",
                "aliases": [],
                "enabled": True,
            }
        ],
        created_by=owner_id,
        active=True,
    )
    u.change("dictionaries", {"id": dictionary["id"]}, active_version_id=version["id"])
    return version["id"]


def test_개인_업무는_가입한_팀의_단어집을_사용하지않고_명시한_팀만_선택한다(
    database,
):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        personal_owner = _user(u, "member")
        outsider = _user(u, "other-team-only")
        team_a = u.add("organizations", name="단어집 팀 A")
        team_b = u.add("organizations", name="단어집 팀 B")
        for org in (team_a, team_b):
            u.add(
                "org_memberships",
                org_id=org["id"],
                user_id=personal_owner["id"],
                is_admin=False,
                active=True,
            )
        u.add(
            "org_memberships",
            org_id=team_b["id"],
            user_id=outsider["id"],
            is_admin=False,
            active=True,
        )
        template = u.add(
            "report_templates",
            template_key=f"stt-dictionary-{uuid4()}",
            version=1,
            schema={"title": "단어집 범위"},
            enabled=True,
        )
        version_a = _dictionary(
            u, team_a["id"], template["id"], personal_owner["id"], "용어A"
        )
        version_b = _dictionary(
            u, team_b["id"], template["id"], personal_owner["id"], "용어B"
        )

        personal_run = {
            "template_id": template["id"],
            "owner_id": personal_owner["id"],
            "owner_company_id": None,
            "work_context": {"kind": "personal"},
        }
        team_a_run = {
            **personal_run,
            "work_context": {"kind": "team", "org_id": team_a["id"]},
        }
        other_team_run = {
            **personal_run,
            "owner_id": outsider["id"],
            "work_context": {"kind": "team", "org_id": team_a["id"]},
        }
        legacy_run = {
            key: value for key, value in personal_run.items() if key != "work_context"
        }
        unknown_run = {**personal_run, "work_context": {"kind": "unknown"}}

        assert dictionary_for_run(u, personal_run) is None
        assert dictionary_for_run(u, team_a_run) == version_a
        assert dictionary_for_run(u, other_team_run) is None
        assert dictionary_for_run(u, legacy_run) is None
        assert dictionary_for_run(u, unknown_run) is None
        assert version_b != version_a


def test_회사_소유_명시_팀의_단어집은_현재_배정자와_회사_경계로_선택한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        company = u.add(
            "companies",
            name="전사용 회사",
            status="active",
            revision=1,
            authz_revision=1,
            quota_bytes=1024,
            created_at=u.timestamp,
        )
        assignee = _user(u, "company-assignee")
        team = u.add(
            "organizations", name="회사 소속 전사 팀", company_id=company["id"]
        )
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=assignee["id"],
            is_admin=False,
            active=True,
        )
        u.add(
            "company_memberships",
            company_id=company["id"],
            user_id=assignee["id"],
            active=True,
            is_admin=False,
            revision=1,
        )
        template = u.add(
            "report_templates",
            template_key=f"stt-company-dictionary-{uuid4()}",
            version=1,
            schema={"title": "회사 단어집 범위"},
            enabled=True,
            owner_kind="company",
            owner_company_id=company["id"],
        )
        expected = _dictionary(
            u, team["id"], template["id"], assignee["id"], "회사 용어"
        )
        context = {"kind": "team", "org_id": team["id"]}
        workflow = u.add(
            "workflows",
            owner_id=None,
            owner_kind="company",
            owner_company_id=company["id"],
            assignee_user_id=assignee["id"],
            created_by=assignee["id"],
            start_key=str(uuid4()),
            work_context=context,
        )
        run = u.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=None,
            owner_kind="company",
            owner_company_id=company["id"],
            assignee_user_id=assignee["id"],
            kind="initial",
            status="collecting",
            template_id=template["id"],
            settings_snapshot={},
            work_context=context,
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=1),
            state_version=1,
            generation_input_snapshot=None,
        )

        authorized_run = run_access(u, run["id"], assignee["id"], write=True)
        assert dictionary_for_run(u, authorized_run) == expected
