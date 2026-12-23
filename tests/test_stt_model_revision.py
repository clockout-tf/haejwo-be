"""STT 작업이 고정 모델 revision을 사용하는지 확인한다."""

from types import ModuleType

import pytest
from pydantic import ValidationError

from app.core.adapters import RealAdapters
from app.core.config import Config
from app.platform import speech_recognition


@pytest.mark.parametrize(
    "device,compute", [("cpu", "int8"), ("cuda", "float16"), ("cuda", "int8_float16")]
)
def test_전사_모델_로딩에_설정된_revision을_전달한다(monkeypatch, device, compute):
    if device == "cpu":
        monkeypatch.delenv("STT_DEVICE", raising=False)
        monkeypatch.delenv("STT_COMPUTE_TYPE", raising=False)
    else:
        monkeypatch.setenv("STT_DEVICE", device)
        monkeypatch.setenv("STT_COMPUTE_TYPE", compute)
    calls = []

    class FakeWhisperModel:
        def __init__(self, model_id, **options):
            calls.append((model_id, options))

        def transcribe(self, audio, **options):
            return [], None

    fake_module = ModuleType("faster_whisper")
    fake_module.WhisperModel = FakeWhisperModel
    monkeypatch.setitem(__import__("sys").modules, "faster_whisper", fake_module)
    monkeypatch.setitem(__import__("sys").modules, "av", ModuleType("av"))
    monkeypatch.setitem(__import__("sys").modules, "numpy", ModuleType("numpy"))
    monkeypatch.setattr(speech_recognition, "_decode_pcm", lambda data: object())
    config = Config(_env_file=None)

    RealAdapters(config).stt.transcribe(b"audio", "wav", [])

    assert calls == [
        (
            config.stt_model,
            {
                "device": device,
                "compute_type": compute,
                "revision": config.stt_model_revision,
            },
        )
    ]


def test_모델_revision은_고정된_40자리_commit_hash여야_한다():
    with pytest.raises(ValidationError):
        Config(_env_file=None, stt_model_revision="un-pinned")
