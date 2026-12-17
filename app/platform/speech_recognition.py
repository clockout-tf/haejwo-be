"""Faster Whisper 음성 인식 제공자 구현."""

from __future__ import annotations

from io import BytesIO
from typing import TYPE_CHECKING

from app.core.exceptions import AppError, require

if TYPE_CHECKING:
    from numpy import ndarray


SAMPLE_RATE = 16_000
MAX_AUDIO_SECONDS = 7_200
MAX_PCM_BYTES = SAMPLE_RATE * MAX_AUDIO_SECONDS * 2


def _decode_pcm(data: bytes) -> ndarray:
    """음성 데이터를 16kHz mono float32 배열로 변환한다."""
    try:
        import av
        import numpy as np
    except ImportError as exc:
        raise AppError(
            "INTEGRATION_UNAVAILABLE",
            503,
            "선정 음성 처리 의존성을 설치하세요.",
            external_result="not_started",
        ) from exc

    pcm = bytearray()

    def append_pcm(chunk: bytes) -> None:
        require(
            len(pcm) + len(chunk) <= MAX_PCM_BYTES,
            "RECORDING_LIMIT",
            413,
        )
        pcm.extend(chunk)

    try:
        resampler = av.AudioResampler(
            format="s16",
            layout="mono",
            rate=SAMPLE_RATE,
        )

        with av.open(BytesIO(data), mode="r") as source:
            require(bool(source.streams.audio), "EXTRACTION_FAILED", 422)

            for frame in source.decode(audio=0):
                frame.pts = None

                for output in resampler.resample(frame):
                    append_pcm(output.to_ndarray().tobytes())

            for output in resampler.resample(None):
                append_pcm(output.to_ndarray().tobytes())

    except av.error.FFmpegError, ValueError:
        raise AppError("EXTRACTION_FAILED", 422) from None

    require(bool(pcm), "EXTRACTION_FAILED", 422)

    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    audio /= 32768.0
    return audio


class FasterWhisperAdapter:
    def __init__(self, model: str, revision: str | None = None) -> None:
        self.model_id = model
        self.model_revision = revision
        self.model = None

    def transcribe(
        self,
        data: bytes,
        container: str,
        terms: list[str],
    ) -> list[dict[str, object]]:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                "선정 음성 처리 의존성을 설치하세요.",
                external_result="not_started",
            ) from exc

        audio = _decode_pcm(data)

        if self.model is None:
            self.model = WhisperModel(
                self.model_id,
                device="cpu",
                compute_type="int8",
                revision=self.model_revision,
            )

        segments, _ = self.model.transcribe(
            audio,
            language="ko",
            initial_prompt=", ".join(terms),
        )

        return [
            {
                "start_ms": round(segment.start * 1000),
                "end_ms": round(segment.end * 1000),
                "raw_text": segment.text,
                "corrected_text": segment.text,
            }
            for segment in segments
        ]
