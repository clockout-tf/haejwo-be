"""기밀 정책 테이블 메타데이터 회귀."""

from app.platform.database.schema import metadata


def test_classification_tables_are_loaded_from_erd():
    expected = {
        "classification_policies",
        "classification_source_defaults",
        "classification_requests",
        "classification_audit_events",
    }

    assert expected <= metadata.tables.keys()


def test_company_pc_source_tables_are_loaded_from_erd():
    assert {
        "company_pc_input_source_designations",
        "company_pc_input_source_defaults",
    } <= metadata.tables.keys()


def test_classification_policy_and_source_default_have_unique_scopes():
    policy = metadata.tables["classification_policies"]
    source_default = metadata.tables["classification_source_defaults"]

    assert any(
        {column.name for column in constraint.columns}
        == {"resource_type", "resource_id"}
        for constraint in policy.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    )
    assert any(
        {column.name for column in constraint.columns}
        == {"source_id", "scope_type", "scope_id"}
        for constraint in source_default.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    )
