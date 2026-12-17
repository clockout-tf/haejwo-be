"""Compose 실행 형태마다 STT 소비자와 동일 revision 설정을 유지한다."""

import json
import os
import subprocess
from pathlib import Path

import yaml

COMPOSE_FILES = (
    "compose.yaml",
    "compose.development.yaml",
    "compose.integration.yaml",
    "compose.production.yaml",
)
MODEL_REVISION = (
    "${HAEJWO_STT_MODEL_REVISION:-0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf}"
)
PRODUCTION_COMPOSE_ENV = {
    "HAEJWO_AI_CONTEXT_LIMIT": "1000000",
    "HAEJWO_AI_DAILY_COST_LIMIT_MICROUSD": "1000000",
    "HAEJWO_AI_INPUT_PRICE": "1",
    "HAEJWO_AI_MONTHLY_COST_LIMIT_MICROUSD": "1000000",
    "HAEJWO_AI_OUTPUT_PRICE": "1",
    "HAEJWO_BACKEND_IMAGE": "backend:test",
    "HAEJWO_BACKUP_SIGNING_KEY_ID": "test-key",
    "HAEJWO_BACKUP_VERIFY_KEY_IDS": "test-key",
    "HAEJWO_DATABASE_URL_FILE": "/tmp/database-url",
    "HAEJWO_ELASTICSEARCH_URL_FILE": "/tmp/elasticsearch-url",
    "HAEJWO_GOOGLE_CLIENT_ID_FILE": "/tmp/google-client-id",
    "HAEJWO_GOOGLE_CLIENT_SECRET_FILE": "/tmp/google-client-secret",
    "HAEJWO_KMS_KEY_ID": "test-kms-key",
    "HAEJWO_NETWORK": "test-application",
    "HAEJWO_OPENAI_API_KEY_FILE": "/tmp/openai-api-key",
    "HAEJWO_OPERATOR_GOOGLE_CLIENT_ID_FILE": "/tmp/operator-google-client-id",
    "HAEJWO_OPERATOR_GOOGLE_CLIENT_SECRET_FILE": "/tmp/operator-google-client-secret",
    "HAEJWO_OPERATOR_NETWORK": "test-operator",
    "HAEJWO_OPERATOR_ORIGIN": "https://operator.example.test",
    "HAEJWO_OPERATOR_SESSION_SECRET_FILE": "/tmp/operator-session-secret",
    "HAEJWO_ORIGIN": "https://app.example.test",
    "HAEJWO_REDIS_URL_FILE": "/tmp/redis-url",
    "HAEJWO_REVIEW_AI_CONTEXT_LIMIT": "1000000",
    "HAEJWO_REVIEW_AI_INPUT_PRICE": "1",
    "HAEJWO_REVIEW_AI_OUTPUT_PRICE": "1",
    "HAEJWO_S3_BUCKET": "test-bucket",
    "HAEJWO_SESSION_SECRET_FILE": "/tmp/session-secret",
    "HAEJWO_STT_IMAGE": "backend-stt:test",
}


def test_모든_compose_profile이_stt_worker와_공통_revision을_설정한다():
    env_example = Path(".env.example").read_text(encoding="utf-8")
    assert "# HAEJWO_STT_MODEL_REVISION=" in env_example
    assert not any(
        line.startswith("# STT_MODEL_REVISION=") for line in env_example.splitlines()
    )

    for filename in COMPOSE_FILES:
        compose = yaml.safe_load(Path(filename).read_text(encoding="utf-8"))
        worker = compose["services"]["worker-stt"]
        producer_environment = compose["services"]["api"]["environment"]
        worker_environment = worker["environment"]
        command = worker["command"]
        command_text = " ".join(command) if isinstance(command, list) else command

        assert "--queues stt" in command_text
        assert worker["build"]["args"]["INSTALL_MODELS"] == 1
        assert compose["x-app"]["environment"]["STT_MODEL_REVISION"] == MODEL_REVISION
        assert producer_environment["STT_MODEL_REVISION"] == MODEL_REVISION
        assert worker_environment["STT_MODEL_REVISION"] == MODEL_REVISION


def test_운영_STT_worker가_전체_shell_script를_하나의_인자로_실행한다():
    compose_text = Path("compose.production.yaml").read_text(encoding="utf-8")
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        **PRODUCTION_COMPOSE_ENV,
        "HAEJWO_AI_COMPANY_BUDGETS": "{}",
    }
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            "-f",
            "-",
            "config",
            "--format",
            "json",
        ],
        input=compose_text,
        text=True,
        capture_output=True,
        check=True,
        env=environment,
    )
    worker = json.loads(result.stdout)["services"]["worker-stt"]

    assert worker["entrypoint"] == ["/bin/sh", "-ec"]
    assert len(worker["command"]) == 1
    script = worker["command"][0]
    assert "python scripts/check_stt_runtime.py --load-model" in script
    assert "&&" in script
    assert "exec celery -A app.workers.celery_app:celery_app worker" in script
    assert "--loglevel=INFO --queues stt --concurrency=1 --hostname=stt@%h" in script


def test_격리_테스트_컨테이너는_필요한_추적_구성만_읽기전용으로_마운트한다():
    compose = yaml.safe_load(Path("compose.tests.yaml").read_text(encoding="utf-8"))
    mounts = compose["services"]["tests"]["volumes"]

    assert set(mounts) == {
        "./compose.tests.yaml:/app/compose.tests.yaml:ro",
        "./.env.example:/app/.env.example:ro",
        "./compose.yaml:/app/compose.yaml:ro",
        "./compose.development.yaml:/app/compose.development.yaml:ro",
        "./compose.integration.yaml:/app/compose.integration.yaml:ro",
        "./compose.production.yaml:/app/compose.production.yaml:ro",
    }
