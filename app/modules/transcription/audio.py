"""Lossless compression only for explicitly supported PCM source audio."""

import wave
from io import BytesIO

from app.core.exceptions import AppError, require
from app.platform.storage.files import sha


def prepare_audio(
    data: bytes, codec: str, container: str
) -> tuple[bytes, str, bytes | None, dict]:
    info = {"codec": codec, "container": container, "compression": "original"}
    if container.lower() != "wav" or codec.lower() not in {"pcm", "pcm_s16le"}:
        # Lossy Opus and other original formats remain unchanged.
        return data, container, None, info
    try:
        with wave.open(BytesIO(data), "rb") as source:
            channels, rate, width = (
                source.getnchannels(),
                source.getframerate(),
                source.getsampwidth(),
            )
            samples = source.readframes(source.getnframes())
        require(
            width == 2 and channels in (1, 2) and bool(samples), "INVALID_CONTENT", 422
        )
        require(
            any(samples),
            "EXTRACTION_FAILED",
            422,
            "유효한 발화가 없습니다. 다시 녹음하거나 자료를 제외하세요.",
        )
        import av  # installed by the selected faster-whisper model extra
        import numpy as np

        layout = "mono" if channels == 1 else "stereo"
        out = BytesIO()
        with av.open(out, mode="w", format="flac") as output:
            stream = output.add_stream("flac", rate=rate)
            stream.layout = layout
            stream.codec_context.format = "s16"
            # Bound frame size; no conversion to a lossy format.
            framesize = 4096 * channels * width
            for offset in range(0, len(samples), framesize):
                frame = av.AudioFrame.from_ndarray(
                    np.frombuffer(
                        samples[offset : offset + framesize], dtype="<i2"
                    ).reshape(1, -1),
                    format="s16",
                    layout=layout,
                )
                frame.sample_rate = rate
                for packet in stream.encode(frame):
                    output.mux(packet)
            for packet in stream.encode(None):
                output.mux(packet)
        encoded = out.getvalue()
        restored = bytearray()
        with av.open(BytesIO(encoded)) as source:
            resampler = av.AudioResampler(format="s16", layout=layout, rate=rate)
            for frame in source.decode(audio=0):
                for normalized in resampler.resample(frame):
                    restored.extend(
                        normalized.to_ndarray().astype("<i2", copy=False).tobytes()
                    )
            for normalized in resampler.resample(None):
                restored.extend(
                    normalized.to_ndarray().astype("<i2", copy=False).tobytes()
                )
        require(
            bytes(restored) == samples, "INVALID_CONTENT", 422, "무손실 복원 검증 실패"
        )
        info.update(
            compression="flac",
            verified=True,
            pcm_sha256=sha(samples),
            flac_sha256=sha(encoded),
            sample_rate=rate,
            channels=channels,
            original_size=len(data),
            compressed_size=len(encoded),
        )
        return encoded, "flac", encoded, info
    except AppError:
        raise
    except ImportError as exc:
        raise AppError(
            "INTEGRATION_UNAVAILABLE",
            503,
            "선정 음성 처리 의존성을 설치하세요.",
            external_result="not_started",
            retryable=True,
        ) from exc
    except Exception as exc:
        raise AppError("INVALID_CONTENT", 422, "PCM 압축/복원 검증 실패") from exc
