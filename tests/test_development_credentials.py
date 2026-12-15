from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from app import bootstrap
from app.core.config import Config
from app.main import create_app
from app.platform.channel_adapter import ChannelAdapter
from app.platform.google_adapter import GoogleAdapter
from app.platform.openai_report import OpenAIReportAdapter
from app.platform.storage.files import LocalStorage
from app.use_cases import default_catalog
from tests.fixtures.adapters import TestAdapters as FixtureTestAdapters


def test_개발_환경에서_실제_연동_자격증명을_암호화하여_복원한다():
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="development",
        local_integration_key="a" * 32,
    )
    google = GoogleAdapter(config)
    channel = ChannelAdapter(config)
    secret = "synthetic-provider-token"
    protected = google.protect_credentials({"access_token": secret})
    assert secret not in str(protected)
    assert google.credentials({"encrypted_credentials": protected}) == {
        "access_token": secret
    }
    protected_channel = channel.protect(secret)
    assert secret not in str(protected_channel)
    assert channel.token({"encrypted_credentials": protected_channel}) == secret


def test_환경변수의_elasticsearch_ca_경로를_설정으로_읽는다(monkeypatch):
    monkeypatch.setenv("ELASTICSEARCH_CA_CERTS", "/etc/haejwo-ca/ca.crt")
    config = Config(_env_file=None, _secrets_dir=None)

    assert config.elasticsearch_ca_certs == "/etc/haejwo-ca/ca.crt"


@pytest.mark.parametrize("environment", ["test", "staging", "production"])
def test_로컬_연동_암호화는_개발_환경에서만_허용한다(environment):
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env=environment,
        local_integration_key="a" * 32,
        session_secret="s" * 40,
        ai_daily_cost_limit_microusd=1_000_000,
        ai_monthly_cost_limit_microusd=10_000_000,
    )
    with pytest.raises(RuntimeError, match="로컬 연동 키"):
        config.validate_runtime()


def test_개발_키가_바뀌거나_암호문이_손상되면_복호화하지_않는다():
    one = GoogleAdapter(
        Config(
            _env_file=None,
            _secrets_dir=None,
            app_env="development",
            local_integration_key="a" * 32,
        )
    )
    two = GoogleAdapter(
        Config(
            _env_file=None,
            _secrets_dir=None,
            app_env="development",
            local_integration_key="b" * 32,
        )
    )
    protected = one.protect_credentials({"access_token": "synthetic-provider-token"})
    with pytest.raises(InvalidTag):
        two.credentials({"encrypted_credentials": protected})

    parts = protected["ciphertext"].split(".")
    parts[4] = ("A" if parts[4][0] != "A" else "B") + parts[4][1:]
    corrupted = {**protected, "ciphertext": ".".join(parts)}
    with pytest.raises(InvalidTag):
        one.credentials({"encrypted_credentials": corrupted})


def test_AWS_없이_개발_환경은_실제_연동과_로컬_저장소를_사용한다(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "PdfRenderer", lambda *_: object())
    seed_calls = []
    monkeypatch.setattr(default_catalog, "ensure_default_catalog", seed_calls.append)
    received_index_options = {}

    class DocumentIndexProbe:
        def __init__(self, url, *, ca_certs=""):
            received_index_options.update(url=url, ca_certs=ca_certs)

    monkeypatch.setattr("app.platform.document_index.DocumentIndex", DocumentIndexProbe)
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="development",
        local_integration_key="a" * 32,
        session_secret="s" * 40,
        storage_dir=tmp_path,
        document_index_backend="elasticsearch",
        elasticsearch_ca_certs="/tmp/test-only-ca.crt",
        use_test_adapters=False,
    )
    runtime = bootstrap.Runtime(config)
    calls_after_runtime_creation = list(seed_calls)
    app = create_app(config)
    app.state.runtime = runtime
    with TestClient(app):
        assert seed_calls == [runtime]
        assert calls_after_runtime_creation == []
        assert isinstance(runtime.adapters.google, GoogleAdapter)
        assert isinstance(runtime.storage, LocalStorage)
        assert received_index_options == {
            "url": config.elasticsearch_url,
            "ca_certs": config.elasticsearch_ca_certs,
        }


def test_카탈로그_초기화_실패에도_Runtime_자원을_정리한다(tmp_path, monkeypatch):
    calls = []

    def fail_catalog_initialization(_runtime):
        raise RuntimeError("catalog initialization failed")

    monkeypatch.setattr(
        default_catalog, "ensure_default_catalog", fail_catalog_initialization
    )
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="development",
        local_integration_key="d" * 32,
        session_secret="runtime-cleanup-test-secret-0123456789",
        storage_dir=tmp_path,
    )
    runtime = SimpleNamespace(
        telemetry=SimpleNamespace(shutdown=lambda: calls.append("telemetry")),
        engine=SimpleNamespace(dispose=lambda: calls.append("engine")),
    )
    app = create_app(config)
    app.state.runtime = runtime

    with pytest.raises(RuntimeError, match="catalog initialization failed"):
        with TestClient(app):
            pytest.fail("failed initialization must prevent API startup")

    assert calls == ["telemetry", "engine"]


def test_테스트_로그인을_유지하며_OpenAI_보고서_어댑터만_사용한다(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bootstrap, "PdfRenderer", lambda *_: object())
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="test",
        use_test_adapters=True,
        ai_adapter="openai",
        database_url="sqlite://",
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        test_login_key="test-only-key",
        test_run_id="haejwo-e2e-123456789012",
    )
    runtime = bootstrap.Runtime(config)
    try:
        app = create_app(config)
        app.state.runtime = runtime
        client = TestClient(app)
        assert client.get(
            "/test/isolation", headers={"X-Test-Key": "test-only-key"}
        ).json() == {"run_id": "haejwo-e2e-123456789012"}
        client.close()
        assert isinstance(runtime.adapters, FixtureTestAdapters)
        assert isinstance(runtime.adapters.llm, OpenAIReportAdapter)
        assert config.uses_real_ai
        assert runtime.adapters.collect({}, "test-folder", "test-document")[0] == (
            "가상 Drive 자료".encode()
        )
    finally:
        runtime.engine.dispose()
        runtime.telemetry.shutdown()


@pytest.mark.parametrize(
    "provider,target", [("slack", "C123"), ("discord", "123456789012345")]
)
def test_개발_키로_보호한_채널_연동을_실제_발송_경로에서_사용한다(
    provider, target, monkeypatch
):
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="development",
        local_integration_key="a" * 32,
    )
    adapter = ChannelAdapter(config)
    integration = {
        "provider": provider,
        "encrypted_credentials": adapter.protect("synthetic-token"),
    }
    calls = []

    def request(provider, token, method, path, **kwargs):
        assert token == "synthetic-token"
        calls.append((method, path, kwargs))
        if path == "conversations.info":
            return {"channel": {"is_private": True, "is_member": True}}
        if method == "GET":
            return {"type": 1}
        return {"ts": "sent", "id": "sent"}

    monkeypatch.setattr(adapter, "request", request)
    assert adapter.send(integration, target, "test notification") == "sent"
    assert [method for method, _, _ in calls] == ["GET", "POST"]
    assert calls[-1][2]["send"] is True
