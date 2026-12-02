"""Faster Whisper 음성 인식 제공자 구현."""

from pathlib import Path
from tempfile import TemporaryDirectory


class FasterWhisperAdapter:
    def __init__(self, model: str) -> None:
        self.model_id = model
        self.model = None

    def transcribe(
        self, data: bytes, container: str, terms: list[str]
    ) -> list[dict[str, object]]:
        from faster_whisper import WhisperModel

        if self.model is None:
            self.model = WhisperModel(self.model_id, device="cpu", compute_type="int8")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / ("audio." + container)
            path.write_bytes(data)
            segments, _ = self.model.transcribe(
                str(path), language="ko", initial_prompt=", ".join(terms)
            )
            return [
                {
                    "start_ms": round(s.start * 1000),
                    "end_ms": round(s.end * 1000),
                    "raw_text": s.text,
                    "corrected_text": s.text,
                }
                for s in segments
            ]
