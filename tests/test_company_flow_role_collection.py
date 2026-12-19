"""Company flow_v2 role-based collection follows the current run owner boundary."""

from uuid import uuid4

from app.bootstrap import COMMAND_KEY
from app.core.exceptions import AppError
from app.modules.auth.service import SCOPES
from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from app.use_cases.input_flow import assign_unique_automatic_input_roles
from app.use_cases.workflow_flow import start_workflow
from app.workers.engine import execute
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ["tests.test_company_workflows"]


def _start_company_flow(company_case, *, source_locators: tuple[str, ...]):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 자동수집 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        integration = u.add(
            "integrations",
            user_id=ids["bob"],
            provider="google",
            account_ref=f"company-flow-{uuid4()}",
            granted_scopes=[SCOPES["drive_read"]],
            encrypted_credentials={"fixture": True},
            status="active",
            expires_at=None,
        )
        sources = [
            u.add(
                "sources",
                user_id=ids["bob"],
                kind="drive",
                purpose="input",
                integration_id=integration["id"],
                device_id=None,
                locator=locator,
                status="active",
            )
            for locator in source_locators
        ]
        mappings = [
            {
                "role_id": "ledger",
                "source_ids": [source["id"] for source in sources],
                "title_query": "ledger",
            }
        ]
        COMMAND_KEY.set(f"company-flow-role-{uuid4()}")
        created = start_workflow(
            u,
            ids["bob"],
            {
                "work_context": {
                    "kind": "company",
                    "company_id": company["id"],
                    "org_id": None,
                },
                "template_id": registered["template"]["id"],
                "input_modes": ["automatic"],
                "source_ids": [source["id"] for source in sources],
                "role_mappings": mappings,
                "scope_values": registered["scope"],
            },
            {},
            {},
            runtime,
        )
    return {
        "company": company,
        "ids": ids,
        "runtime": runtime,
        "template": registered["template"],
        "sources": sources,
        "mappings": mappings,
        **created,
    }


def _configure_file_adapters(runtime, *, failed_locators: frozenset[str] = frozenset()):
    discovered_queries: list[tuple[str, str]] = []

    def discover(integration, folder, start, end, title_query=""):
        discovered_queries.append((folder, title_query))
        if folder in failed_locators:
            raise AppError("SOURCE_ACCESS_FAILED", 422)
        return [{"id": "company-ledger", "name": "ledger.csv"}]

    def collect(integration, folder, file_id):
        assert folder not in failed_locators
        return b"account,amount\nA,12\n", "ledger.csv", "text/csv", None

    def extract(data, name, media):
        from app.modules.document.extraction import txt_extract

        return txt_extract(data)

    runtime.adapters.discover = discover
    runtime.adapters.collect = collect
    runtime.adapters.extract = extract
    return discovered_queries


def test_회사_flow_v2_선언형_역할을_자동수집하고_유일자료에_연결한다(company_case):
    case = _start_company_flow(company_case, source_locators=("company-drive",))
    runtime = case["runtime"]
    queries = _configure_file_adapters(runtime)

    with runtime.engine.begin() as connection:
        run = UnitOfWork(connection).get("workflow_runs", case["run"]["id"])
    assert run["owner_company_id"] == case["company"]["id"]
    assert run["owner_id"] is None
    assert run["assignee_user_id"] == case["ids"]["bob"]
    assert run["work_context"] == {
        "kind": "company",
        "company_id": case["company"]["id"],
        "org_id": None,
    }
    assert case["sources"][0]["user_id"] == case["ids"]["bob"]
    assert case["sources"][0]["purpose"] == "input"
    assert (
        case["run"]["calculation_input_roles"]
        == case["template"]["schema"]["calculation_plan"]["input_roles"]
    )
    assert case["run"]["role_mappings"] == case["mappings"]
    assert case["template"]["schema"]["calculation_plan"]["mode"] == "declarative"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        discovery = u.one(
            "jobs",
            kind="collect_document",
            target_id=case["sources"][0]["id"],
            live=False,
        )
        assert discovery["owner_company_id"] == case["company"]["id"]
        assert discovery["actor_user_id"] == case["ids"]["bob"]

    assert execute(runtime, discovery["id"])
    assert queries == [("company-drive", "ledger")]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [item] = u.rows("input_items", run_id=run["id"])
        acquisition = u.one("jobs", kind="collect_document", target_id=item["id"])
        assert item["source_id"] == case["sources"][0]["id"]
        assert item["external_id"] == "company-ledger"

    assert execute(runtime, acquisition["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        item = u.get("input_items", item["id"])
        version = u.get("document_versions", item["document_version_id"])
        assert item["role_id"] == "ledger"
        assert item["ownership_company_id"] == case["company"]["id"]
        assert version["owner_company_id"] == case["company"]["id"]
        assert version["owner_id"] is None


def test_실패한_역할탐색은_남은자료를_유일후보로_간주하지_않는다(company_case):
    case = _start_company_flow(
        company_case, source_locators=("company-drive", "failed-drive")
    )
    runtime = case["runtime"]
    queries = _configure_file_adapters(
        runtime, failed_locators=frozenset({"failed-drive"})
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        discoveries = u.rows(
            "jobs",
            run_id=case["run"]["id"],
            kind="collect_document",
            live=False,
        )
        by_source = {
            u.get("sources", job["target_id"])["locator"]: job for job in discoveries
        }

    assert execute(runtime, by_source["company-drive"]["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [item] = u.rows("input_items", run_id=case["run"]["id"])
        acquisition = u.one("jobs", kind="collect_document", target_id=item["id"])
    assert execute(runtime, acquisition["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("input_items", item["id"])["role_id"] is None
        assert u.get("jobs", by_source["failed-drive"]["id"])["status"] == "pending"

    assert not execute(runtime, by_source["failed-drive"]["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert queries == [
            ("company-drive", "ledger"),
            ("failed-drive", "ledger"),
        ]
        assert u.get("jobs", by_source["failed-drive"]["id"])["status"] == "failed"
        assert u.get("input_items", item["id"])["role_id"] is None
        blocked_run = u.get("workflow_runs", case["run"]["id"])
        assert blocked_run["status"] == "blocked"
        assert blocked_run["blocked_stage"] == "input_collection"
        assert blocked_run["generation_input_snapshot"] is None
        assert not u.rows("jobs", run_id=blocked_run["id"], kind="generate_report")
        u.change(
            "jobs",
            {"id": by_source["failed-drive"]["id"]},
            status="unknown",
            error_code="RESULT_UNKNOWN",
            error_info={"code": "RESULT_UNKNOWN", "external_result": "unknown"},
            unknown_since=u.timestamp,
        )
        assert (
            assign_unique_automatic_input_roles(
                u, u.get("workflow_runs", case["run"]["id"])
            )
            == []
        )
        assert u.get("input_items", item["id"])["role_id"] is None
