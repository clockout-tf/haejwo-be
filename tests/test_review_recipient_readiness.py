"""회사 flow_v2 검토 전달을 테스트 대역으로 검증한다."""

from uuid import uuid4

from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_company_delivery import _approve, _company_form, _connect
from tests.test_company_registration import _change_member, _data
from tests.test_company_workflows import company_case  # noqa: F401


def test_회사_flow_v2_검토는_외부전송대역에서_한번만_전달된다(request, monkeypatch):
    case_data = request.getfixturevalue("company_case")
    request, users, runtime = case_data
    company_id = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": f"Q1 검토 수신자 {uuid4()}",
                "quota_bytes": 10_000_000,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    template_id, definition = _company_form(request, runtime, company_id)
    _connect(runtime, users["alice"])
    runtime.config.use_test_adapters = False
    import app.main

    monkeypatch.setattr(app.main, "Runtime", lambda _config: runtime)
    address = f"recipient-{uuid4()}@example.test"
    approval, messages = _approve(
        case_data, company_id, template_id, definition, [address]
    )
    message, job = messages[address]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered_job = u.get("jobs", job["id"])
        assert not (registered_job.get("input_ref") or {}).get("test_delivery_only")

    # Keep the real worker authorization path while the provider is a local fake.
    runtime.config = runtime.config.model_copy(update={"use_test_adapters": False})
    artifact = runtime.adapters.root / f"{message['id']}.eml"
    prior_artifacts = {path.name for path in runtime.adapters.root.glob("*.eml")}
    try:
        assert execute(runtime, job["id"])
        assert not execute(runtime, job["id"])
        current_artifacts = {path.name for path in runtime.adapters.root.glob("*.eml")}
        assert current_artifacts - prior_artifacts == {artifact.name}
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("delivery_messages", message["id"])["status"] == "accepted"
            assert u.get("approvals", approval["id"])["snapshot_sha256"]
    finally:
        artifact.unlink(missing_ok=True)


def test_테스트설정에서_만든_작업은_실제설정으로_전환해도_전송하지_않는다(request):
    case_data = request.getfixturevalue("company_case")
    request, users, runtime = case_data
    company_id = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": f"Q1 테스트 전용 {uuid4()}",
                "quota_bytes": 10_000_000,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    template_id, definition = _company_form(request, runtime, company_id)
    _connect(runtime, users["alice"])
    address = f"recipient-{uuid4()}@example.test"
    _, messages = _approve(case_data, company_id, template_id, definition, [address])
    message, job = messages[address]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", job["id"])["input_ref"] == {"test_delivery_only": True}
    runtime.config = runtime.config.model_copy(update={"use_test_adapters": False})

    assert not execute(runtime, job["id"])
    assert not (runtime.adapters.root / f"{message['id']}.eml").exists()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("delivery_messages", message["id"])["status"] != "accepted"
