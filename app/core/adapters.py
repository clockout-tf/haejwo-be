"""실제 제공자 경계. 테스트 대역은 tests/fixtures에만 존재한다."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Protocol

from app.modules.document.extraction import ExtractedDocument
from app.modules.report import AIResponse
from app.platform.document_extraction import PdfPlumberAdapter
from app.platform.google_adapter import GoogleAdapter
from app.platform.openai_report import OpenAIReportAdapter

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from app.core.config import Config


JsonObject = dict[str, object]
Source = JsonObject


class DocumentExtractor(Protocol):
    def extract(self, data: bytes, name: str, media: str) -> ExtractedDocument: ...


class SpeechRecognizer(Protocol):
    def transcribe(
        self, data: bytes, container: str, terms: list[str]
    ) -> list[JsonObject]: ...


class FasterWhisperAdapter(SpeechRecognizer):
    def __init__(self, model: str) -> None:
        self.model_id = model
        self.model = None

    def transcribe(
        self, data: bytes, container: str, terms: list[str]
    ) -> list[JsonObject]:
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


class RealAdapters:
    def __init__(
        self,
        config: Config,
        engine: Engine | None = None,
        *,
        telemetry: object | None = None,
    ) -> None:
        from app.platform.channel_adapter import ChannelAdapter

        self.telemetry = telemetry
        self.channels = ChannelAdapter(config)
        self.google = GoogleAdapter(config, engine)
        self.llm: OpenAIReportAdapter = OpenAIReportAdapter(config)
        self.stt: SpeechRecognizer = FasterWhisperAdapter(config.stt_model)
        self.extractor: DocumentExtractor = PdfPlumberAdapter()

    def _call(self, operation, function, *args):
        if self.telemetry is None:
            return function(*args)
        return self.telemetry.call("provider", operation, function, *args)

    def extract(self, data: bytes, name: str, media: str) -> ExtractedDocument:
        return self._call("extract", self.extractor.extract, data, name, media)

    def generate(self, sources: list[Source], template: JsonObject) -> AIResponse:
        return self._call("generate", self.llm.generate, sources, template)

    def check(self, body: JsonObject, sources: list[Source]) -> AIResponse:
        return self._call("check", self.llm.check, body, sources)

    def transcribe(
        self, data: bytes, container: str, terms: list[str]
    ) -> list[JsonObject]:
        return self._call("transcribe", self.stt.transcribe, data, container, terms)

    def verify_folder(self, integration: JsonObject, folder: str, purpose: str) -> None:
        return self._call(
            "verify_folder", self.google.verify_folder, integration, folder, purpose
        )

    def collect(
        self, integration: JsonObject, folder: str, file_id: str
    ) -> tuple[bytes, str, str, datetime | None]:
        return self._call("collect", self.google.collect, integration, folder, file_id)

    def send(self, integration: JsonObject, message_id: str, mime: bytes) -> str:
        return self._call("send", self.google.send, integration, message_id, mime)

    def discover(
        self,
        integration: JsonObject,
        folder: str,
        start: datetime,
        end: datetime,
        title_query: str = "",
    ) -> list[JsonObject]:
        return self._call(
            "discover",
            self.google.discover,
            integration,
            folder,
            start,
            end,
            title_query,
        )

    def read_backup_file(
        self, integration: JsonObject, folder: str, name: str
    ) -> tuple[str, bytes] | None:
        return self._call(
            "read_backup_file", self.google.read_backup_file, integration, folder, name
        )

    def write_backup_file(
        self,
        integration: JsonObject,
        folder: str,
        name: str,
        media: str,
        data: bytes,
        target_id: str | None = None,
    ) -> str:
        return self._call(
            "write_backup_file",
            self.google.write_backup_file,
            integration,
            folder,
            name,
            media,
            data,
            target_id,
        )

    def allocate_backup_id(
        self, integration: JsonObject, folder: str, name: str, media: str, data: bytes
    ) -> str:
        return self._call(
            "allocate_backup_id",
            self.google.allocate_backup_id,
            integration,
            folder,
            name,
            media,
            data,
        )

    def read_backup_id(
        self, integration: JsonObject, folder: str, name: str, target_id: str
    ) -> tuple[str, bytes] | None:
        return self._call(
            "read_backup_id",
            self.google.read_backup_id,
            integration,
            folder,
            name,
            target_id,
        )

    def verify_channel(self, provider: str, credential: str) -> tuple[str, JsonObject]:
        return self._call("verify_channel", self.channels.verify, provider, credential)

    def verify_destination(self, integration: JsonObject, target: str) -> None:
        return self._call(
            "verify_destination", self.channels.verify_destination, integration, target
        )

    def notify(self, integration: JsonObject, target: str, text: str) -> str:
        return self._call("notify", self.channels.send, integration, target, text)

    def revoke_integration(self, provider: str, protected: JsonObject) -> str:
        if provider == "google":
            return self._call("revoke_integration", self.google.revoke, protected)
        return self._call(
            "revoke_integration", self.channels.revoke, provider, protected
        )
