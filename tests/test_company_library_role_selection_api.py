"""회사 공용 문서 계산 입력의 HTTP 권한·역할 경계를 확인한다."""

from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from tests.test_company_calculation_templates import _register_template
from tests.test_company_purge import _import
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ("tests.test_company_workflows",)


def _company_library_run(company_case, *, include_foreign_document=False):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], "공용 문서 역할 검증")
    company_id = company["id"]
    _set_company_member(request, runtime, company_id, ids["bob"], True)
    imported = _import(
        request,
        company_id,
        b"date,amount\n2026-12-01,125\n",
        revision=2,
    )
    foreign = None
    if include_foreign_document:
        other_company = _create(request, ids["alice"], "다른 회사 공용 문서")
        foreign = _import(
            request,
            other_company["id"],
            b"date,amount\n2026-12-01,999\n",
            revision=1,
        )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for item in (imported, foreign):
            if item is None:
                continue
            version = u.get("document_versions", item["version_id"])
            file_ref = u.get("file_refs", version["file_ref_id"])
            u.change(
                "file_refs",
                {"id": file_ref["id"]},
                filename="ledger.csv",
                media_type="text/csv",
            )
        initialize(u, ids["bob"])
        template = _register_template(u, company_id, "declarative", runtime, ids["bob"])
        template_row = u.get("report_templates", template["template"]["id"])
        template_schema = template_row["schema"]
        template_schema["calculation_plan"]["input_roles"] = [
            {
                "id": "ledger",
                "formats": ["csv"],
                "columns": [],
                "key_columns": [],
                "time_column": None,
                "timezone": "UTC",
                "duplicate_policy": "reject",
                "required": True,
            }
        ]
        u.change(
            "report_templates",
            {"id": template_row["id"]},
            schema=template_schema,
        )
        policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=imported["document_id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L1",
            confirmation_state="confirmed",
        )
        current_company = u.get("companies", company_id)

    grant = request(
        "alice",
        "PUT",
        f"/admin/companies/{company_id}/grants",
        json={
            "expected_company_revision": current_company["revision"],
            "resource_kind": "document",
            "resource_id": imported["document_id"],
            "user_id": ids["bob"],
            "role": "reader",
            "active": True,
        },
    )
    assert grant.status_code == 200, grant.text

    started = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "work_context": {
                "kind": "company",
                "company_id": company_id,
                "org_id": None,
            },
            "template_id": template["template"]["id"],
            "input_modes": ["direct"],
            "source_ids": [],
            "scope_values": template["scope"],
            **template["period"],
        },
    )
    assert started.status_code == 201, started.text
    return (
        request,
        ids,
        runtime,
        company_id,
        imported,
        foreign,
        started.json()["data"]["run"]["id"],
    )


def _select_company_document(request, run_id: str, version_id: str, *, role=True):
    payload = {
        "source_kind": "company_library",
        "company_document_version_id": version_id,
    }
    if role:
        payload["role_id"] = "ledger"
    return request("bob", "POST", f"/runs/{run_id}/inputs", json=payload)


def test_회사_공용문서_선택시_계산역할을_HTTP로_저장한다(company_case):
    request, _, _, _, imported, _, run_id = _company_library_run(company_case)

    selected = _select_company_document(request, run_id, imported["version_id"])

    assert selected.status_code == 201, selected.text
    assert selected.json()["data"]["role_id"] == "ledger"


def test_회사_공용문서_필수역할이_없으면_HTTP_선택을_거부한다(company_case):
    request, _, _, _, imported, _, run_id = _company_library_run(company_case)

    rejected = _select_company_document(
        request, run_id, imported["version_id"], role=False
    )

    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "INVALID_CONTENT"


def test_다른회사_공용문서는_계산역할이_있어도_HTTP_선택을_거부한다(
    company_case,
):
    request, _, _, _, _, foreign, run_id = _company_library_run(
        company_case, include_foreign_document=True
    )

    rejected = _select_company_document(request, run_id, foreign["version_id"])

    assert rejected.status_code == 404, rejected.text


def test_선택뒤_회사_파일권한이_회수되면_선택종료를_거부한다(company_case):
    request, ids, runtime, company_id, imported, _, run_id = _company_library_run(
        company_case
    )
    selected = _select_company_document(request, run_id, imported["version_id"])
    assert selected.status_code == 201, selected.text
    with runtime.engine.begin() as connection:
        company = UnitOfWork(connection).get("companies", company_id)
    revoked = request(
        "alice",
        "PUT",
        f"/admin/companies/{company_id}/grants",
        json={
            "expected_company_revision": company["revision"],
            "resource_kind": "document",
            "resource_id": imported["document_id"],
            "user_id": ids["bob"],
            "role": "reader",
            "active": False,
        },
    )
    assert revoked.status_code == 200, revoked.text

    completed = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )

    assert completed.status_code == 404, completed.text
    assert completed.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
