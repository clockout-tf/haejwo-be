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
            retryable=True,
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
    def __init__(
        self,
        model: str,
        revision: str | None = None,
        *,
        device: str = "cpu",
        compute_type: str = "int8",
    ) -> None:
        self.device = device
        self.compute_type = compute_type
        self.model_id = model
        self.model_revision = revision
        self.model = None

    def preload(self) -> None:
        """모델과 런타임 의존성이 준비됐는지 외부 효과 전에 확인한다."""
        try:
            import av  # noqa: F401
            import numpy  # noqa: F401
            from faster_whisper import WhisperModel

            if self.model is None:
                self.model = WhisperModel(
                    self.model_id,
                    device=self.device,
                    compute_type=self.compute_type,
                    revision=self.model_revision,
                )
        except ImportError as exc:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                "선정 음성 처리 의존성을 설치하세요.",
                external_result="not_started",
                retryable=True,
            ) from exc
        except Exception:
            # 로컬 모델 캐시·네트워크·네이티브 런타임 오류를 외부 결과로
            # 오인하지 않도록, 실패 원문을 노출하지 않고 실행 전 오류로 정규화한다.
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                "음성 인식 모델을 준비할 수 없습니다.",
                external_result="not_started",
                retryable=True,
            ) from None

    def transcribe(
        self,
        data: bytes,
        container: str,
        terms: list[str],
    ) -> list[dict[str, object]]:
        self.preload()
        audio = _decode_pcm(data)

        segments, _ = self.model.transcribe(
            audio,
            language="ko",
            initial_prompt=", ".join(terms),
            no_speech_threshold=0.6,
            # 무음은 추론에서 제외하고 이전 구간의 오인식이 다음 구간에 이어지지 않게 한다.
            vad_filter=True,
            condition_on_previous_text=False,
        )

        return [
            {
                "start_ms": round(segment.start * 1000),
                "end_ms": round(segment.end * 1000),
                "raw_text": segment.text,
                "corrected_text": segment.text,
                "no_speech_prob": float(segment.no_speech_prob),
            }
            for segment in segments
        ]
