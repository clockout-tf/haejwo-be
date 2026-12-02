"""전사 업무가 사용하는 음성 인식 계약."""

from typing import Protocol


class SpeechRecognizer(Protocol):
    def transcribe(
        self, data: bytes, container: str, terms: list[str]
    ) -> list[dict[str, object]]: ...
