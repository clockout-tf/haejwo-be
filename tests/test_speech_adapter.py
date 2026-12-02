"""음성 인식 제공자 연결의 입력과 결과 변환을 확인한다."""

import sys
from pathlib import Path
from types import SimpleNamespace

from app.platform.speech_recognition import FasterWhisperAdapter


def test_음성_인식기는_모델을_한번만_불러오고_언어와_용어를_전달한다(monkeypatch):
    loaded = []
    calls = []

    class Model:
        def __init__(self, model, *, device, compute_type):
            loaded.append((model, device, compute_type))

        def transcribe(self, path, *, language, initial_prompt):
            calls.append(
                (Path(path).suffix, Path(path).read_bytes(), language, initial_prompt)
            )
            return iter([SimpleNamespace(start=0.125, end=1.25, text="확인 123")]), None

    monkeypatch.setitem(
        sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model)
    )
    adapter = FasterWhisperAdapter("test-model")
    expected = [
        {
            "start_ms": 125,
            "end_ms": 1250,
            "raw_text": "확인 123",
            "corrected_text": "확인 123",
        }
    ]
    assert adapter.transcribe(b"audio", "wav", ["해줘", "보고서"]) == expected
    assert adapter.transcribe(b"audio", "wav", ["해줘", "보고서"]) == expected
    assert loaded == [("test-model", "cpu", "int8")]
    assert calls == [(".wav", b"audio", "ko", "해줘, 보고서")] * 2
