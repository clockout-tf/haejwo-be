"""Compose 실행 형태마다 STT 소비자와 동일 revision 설정을 유지한다."""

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


def test_모든_compose_profile이_stt_worker와_공통_revision을_설정한다():
    for filename in COMPOSE_FILES:
        compose = yaml.safe_load(Path(filename).read_text(encoding="utf-8"))
        worker = compose["services"]["worker-stt"]
        command = worker["command"]
        command_text = " ".join(command) if isinstance(command, list) else command

        assert "--queues stt" in command_text
        assert worker["build"]["args"]["INSTALL_MODELS"] == 1
        assert compose["x-app"]["environment"]["STT_MODEL_REVISION"] == MODEL_REVISION
