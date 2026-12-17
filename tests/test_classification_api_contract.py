"""승인된 기밀 계약과 실제 API 등록을 대조한다."""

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
}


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


def test_입력항목의_필수_분류필드가_응답_스키마에_정의된다():
    schema = CONTRACT["components"]["schemas"]["InputItem"]
    assert "classification" in schema["required"]
    assert schema["properties"]["classification"] == {
        "$ref": "#/components/schemas/ClassificationSummary"
    }
