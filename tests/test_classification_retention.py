"""기밀 정책 테이블의 수명주기 보존 소유권 회귀."""

from app.modules.lifecycle.ownership import retention_owners
from app.platform.database.schema import SPEC


def test_보존_소유권이_전체_스키마를_포괄한다():
    owners = retention_owners()

    assert set(owners) == set(SPEC)
    assert {
        "classification_policies",
        "classification_source_defaults",
        "classification_requests",
        "classification_audit_events",
        "company_pc_input_source_designations",
        "company_pc_input_source_defaults",
    } <= set(owners)


def test_기밀정책_테이블은_database_소유권에등록된다():
    owners = retention_owners()
    assert {
        "classification_policies",
        "classification_source_defaults",
        "classification_requests",
        "classification_audit_events",
    } <= owners["classification_policies"].tables
    assert (
        "company_pc_input_source_defaults" in owners["classification_policies"].tables
    )
    assert owners["company_pc_input_source_designations"].owner == "settings"
