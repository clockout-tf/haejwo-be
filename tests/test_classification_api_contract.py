"""승인된 기밀 계약과 실제 API 등록을 대조한다."""

from pathlib import Path

import yaml

from app.core.contracts import CONTRACT
from app.main import OPERATIONS, create_app

CLASSIFICATION_OPERATIONS = {
    "updateSourceClassificationDefault",
    "previewDocumentClassification",
    "requestDocumentClassification",
    "previewReportClassification",
    "requestReportClassification",
    "listClassificationRequests",
    "decideClassificationRequest",
    "getCompanyPcInputSourceClassificationDefault",
    "updateCompanyPcInputSourceClassificationDefault",
}

COMPANY_PC_SOURCE_OPERATIONS = {
    "listCompanyPcInputSources",
    "designateCompanyPcInputSource",
    "revokeCompanyPcInputSource",
}


def test_실행_OpenAPI에는_중복된_YAML_키가_없다():
    path = Path(__file__).parents[1] / "docs/openapi.yaml"
    pending = [yaml.compose(path.read_text())]
    while pending:
        node = pending.pop()
        if isinstance(node, yaml.MappingNode):
            keys = [key.value for key, _ in node.value]
            duplicate_keys = {key for key in keys if keys.count(key) > 1}
            assert not duplicate_keys, f"중복 계약 키: {duplicate_keys}"
            pending.extend(value for _, value in node.value)
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)


def test_기밀_API_7개가_실행_계약과_실제_핸들러에_등록된다():
    operations = {
        operation["operationId"]
        for methods in CONTRACT["paths"].values()
        for operation in methods.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    assert CLASSIFICATION_OPERATIONS <= operations
    assert CLASSIFICATION_OPERATIONS <= OPERATIONS.keys()
    app = create_app()
    registered = {getattr(route, "operation_id", None) for route in app.routes}
    assert CLASSIFICATION_OPERATIONS <= registered


def test_회사_PC_지정과_기밀_기본값_API가_실행_계약과_핸들러에_등록된다():
    operations = {
        operation["operationId"]
        for methods in CONTRACT["paths"].values()
        for operation in methods.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    app = create_app()
    registered = {getattr(route, "operation_id", None) for route in app.routes}

    assert COMPANY_PC_SOURCE_OPERATIONS <= operations
    assert COMPANY_PC_SOURCE_OPERATIONS <= OPERATIONS.keys()
    assert COMPANY_PC_SOURCE_OPERATIONS <= registered
    assert {
        "getCompanyPcInputSourceClassificationDefault",
        "updateCompanyPcInputSourceClassificationDefault",
    } <= operations
    assert {
        "getCompanyPcInputSourceClassificationDefault",
        "updateCompanyPcInputSourceClassificationDefault",
    } <= OPERATIONS.keys()
    assert {
        "getCompanyPcInputSourceClassificationDefault",
        "updateCompanyPcInputSourceClassificationDefault",
    } <= registered


def test_회사_PC_지정_응답은_source_id를_노출하지않는다():
    schemas = CONTRACT["components"]["schemas"]
    response_fields = set(schemas["CompanyPcInputSource"]["properties"])

    assert "designation_id" in response_fields
    assert "source_id" not in response_fields
    assert "owner_user_id" not in response_fields
    assert "device_id" not in response_fields


def test_역할매핑은_지정ID가_아닌_source_id_계약을_유지한다():
    schema = CONTRACT["components"]["schemas"]["InputRoleMapping"]
    assert "source_ids" in schema["required"]
    assert schema["properties"]["source_ids"]["items"]["format"] == "uuid"
    assert "designation_ids" not in schema["properties"]


def test_녹음은_최초등급을_요구하고_직접업로드_등급을_허용한다():
    schemas = CONTRACT["components"]["schemas"]
    assert "initial_classification" in schemas["RecordingInput"]["required"]
    assert schemas["UploadLink"]["properties"]["initial_classification"]["enum"] == [
        "L1",
        "L2",
        "L3",
    ]


def test_기존_레이아웃_확장을_유지한다():
    schemas = CONTRACT["components"]["schemas"]
    assert "border_bottom_space_before_pt" in schemas["Style"]["properties"]


def test_기밀_미리보기는_멱등키를_요구하지_않는다():
    from app.main import NO_KEY

    assert {"previewDocumentClassification", "previewReportClassification"} <= NO_KEY


def test_분류요청은_현재결정권한을_응답계약에_포함한다():
    schema = CONTRACT["components"]["schemas"]["ClassificationRequest"]
    assert "can_decide" in schema["required"]
    assert schema["properties"]["can_decide"]["type"] == "boolean"


def test_입력항목의_필수_분류필드가_응답_스키마에_정의된다():
    schema = CONTRACT["components"]["schemas"]["InputItem"]
    assert "classification" in schema["required"]
    assert schema["properties"]["classification"] == {
        "$ref": "#/components/schemas/ClassificationSummary"
    }


def test_보호_검사_실패와_AI_예산_정책_오류가_최신_계약에_구분된다():
    catalog = CONTRACT["x-error-catalog"]
    for code, status in {
        "SENSITIVE_DATA_BLOCKED": 422,
        "SENSITIVE_CHECK_UNAVAILABLE": 503,
        "AI_POLICY_BLOCKED": 403,
        "COMPANY_AI_BUDGET_CONFIG_UNAVAILABLE": 503,
        "COMPANY_AI_BUDGET_EXCEEDED": 409,
    }.items():
        assert catalog[code]["http_statuses"] == [status]
    assert (
        "sensitive_warning"
        in CONTRACT["components"]["schemas"]["Finding"]["properties"]["kind"]["enum"]
    )
    expected = {"startWorkflow", "listRunJobs", "requestRecheck", "prepareOutputs"}
    operations = {
        operation["operationId"]: operation
        for methods in CONTRACT["paths"].values()
        for operation in methods.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    for operation in expected:
        assert (
            "SENSITIVE_CHECK_UNAVAILABLE"
            in operations[operation]["x-stored-job-error-codes"]
        )
