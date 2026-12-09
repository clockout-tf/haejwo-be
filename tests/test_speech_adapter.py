"""음성 인식 제공자 연결과 PCM 변환을 검증한다."""

import sys
import wave
from io import BytesIO
from types import SimpleNamespace

import pytest

from app.core.exceptions import AppError
from app.platform import speech_recognition
from app.platform.speech_recognition import FasterWhisperAdapter


def test_음성인식기는_모델을_한번만_불러오고_용어를_전달한다(monkeypatch):
    loaded = []
    calls = []
    decoded = []
    pcm = object()

    def decode(data):
        decoded.append(data)
        return pcm

    monkeypatch.setattr(speech_recognition, "_decode_pcm", decode)

    class Model:
        def __init__(self, model, *, device, compute_type):
            loaded.append((model, device, compute_type))

        def transcribe(self, audio, *, language, initial_prompt):
            calls.append((audio, language, initial_prompt))

            return iter([SimpleNamespace(start=0.125, end=1.25, text="확인 123")]), None

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        SimpleNamespace(WhisperModel=Model),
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

    for _ in range(2):
        assert adapter.transcribe(b"audio", "wav", ["해줘", "보고서"]) == expected

    assert loaded == [("test-model", "cpu", "int8")]
    assert decoded == [b"audio", b"audio"]
    assert calls == [(pcm, "ko", "해줘, 보고서")] * 2


def test_손상된_음성은_추출실패로_처리한다():
    pytest.importorskip("av")
    pytest.importorskip("numpy")

    with pytest.raises(AppError) as error:
        speech_recognition._decode_pcm(b"invalid audio")

    assert error.value.status == 422
    assert error.value.info["code"] == "EXTRACTION_FAILED"


def test_실제_webm_opus를_pcm으로_변환한다():
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")

    buffer = BytesIO()
    rate = 48_000
    samples = (np.sin(np.arange(rate) * 2 * np.pi * 440 / rate) * 8000).astype(np.int16)

    with av.open(buffer, mode="w", format="webm") as output:
        stream = output.add_stream("libopus", rate=rate)
        stream.layout = "mono"
        stream.codec_context.format = "s16"

        for offset in range(0, len(samples), 960):
            frame = av.AudioFrame.from_ndarray(
                samples[offset : offset + 960].reshape(1, -1),
                format="s16",
                layout="mono",
            )
            frame.sample_rate = rate

            for packet in stream.encode(frame):
                output.mux(packet)

        for packet in stream.encode(None):
            output.mux(packet)

    pcm = speech_recognition._decode_pcm(buffer.getvalue())

    assert pcm.dtype == np.float32
    assert pcm.ndim == 1
    assert 15_000 <= pcm.size <= 17_000
    assert np.isfinite(pcm).all()
    assert np.abs(pcm).max() <= 1.0
    assert np.abs(pcm).max() > 0.01


@pytest.mark.parametrize("container", ["wav", "flac"])
def test_정상_wav와_flac을_pcm으로_변환한다(container):
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")

    rate = 16_000
    samples = (np.sin(np.arange(rate) * 2 * np.pi * 440 / rate) * 8000).astype(np.int16)
    buffer = BytesIO()

    if container == "wav":
        with wave.open(buffer, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes(samples.tobytes())
    else:
        with av.open(buffer, mode="w", format="flac") as output:
            stream = output.add_stream("flac", rate=rate)
            stream.layout = "mono"
            stream.codec_context.format = "s16"
            frame = av.AudioFrame.from_ndarray(
                samples.reshape(1, -1),
                format="s16",
                layout="mono",
            )
            frame.sample_rate = rate

            for packet in stream.encode(frame):
                output.mux(packet)

            for packet in stream.encode(None):
                output.mux(packet)

    pcm = speech_recognition._decode_pcm(buffer.getvalue())

    assert pcm.dtype == np.float32
    assert pcm.ndim == 1
    assert pcm.size == rate
    assert np.isfinite(pcm).all()


def test_pcm_누적_길이_제한을_강제한다(monkeypatch):
    pytest.importorskip("av")
    pytest.importorskip("numpy")

    buffer = BytesIO()

    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\x00\x00" * 16_000)

    data = buffer.getvalue()
    monkeypatch.setattr(speech_recognition, "MAX_PCM_BYTES", 32_000)
    assert speech_recognition._decode_pcm(data).size == 16_000

    monkeypatch.setattr(speech_recognition, "MAX_PCM_BYTES", 31_998)

    with pytest.raises(AppError) as error:
        speech_recognition._decode_pcm(data)

    assert error.value.status == 413
    assert error.value.info["code"] == "RECORDING_LIMIT"
