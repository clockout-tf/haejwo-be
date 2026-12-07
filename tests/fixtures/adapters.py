"""외부 경계만 대체한다. DB/HTTP/권한/Job/PDF는 제품 코드를 실행한다."""

from collections.abc import Callable
from datetime import datetime, timezone

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.report import CURRENT_GENERATION_PROMPT_VERSION
from app.platform.document_extraction import PdfPlumberAdapter
from app.platform.google_adapter import GoogleAdapter
from app.platform.openai_report import OpenAIReportAdapter


class TestAdapters:
    def __init__(
        self,
        config: Config,
        google: GoogleAdapter | None = None,
        *,
        llm: OpenAIReportAdapter | None = None,
        telemetry: object | None = None,
    ) -> None:
        assert config.app_env == "test" and config.use_test_adapters
        self.root = config.storage_dir.parent / "mailbox"
        self.google = google
        self.llm = llm
        self.telemetry = telemetry
        self.root.mkdir(parents=True, exist_ok=True)
        self.extractor = PdfPlumberAdapter()
        self.send_failure = None

    def _call_ai(
        self,
        operation: str,
        function: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> object:
        if self.telemetry is None:
            return function(*args, **kwargs)
        return self.telemetry.call("provider", operation, function, *args, **kwargs)

    def extract(self, data, name, media):
        if name.lower().endswith(".pdf"):
            from app.modules.document.extraction import pdf_page_extract

            return pdf_page_extract(data)
        return self.extractor.extract(data, name, media)

    def generate(
        self,
        sources,
        template,
        *,
        prompt_version=CURRENT_GENERATION_PROMPT_VERSION,
        on_request_started=None,
    ):
        if self.llm is not None:
            return self._call_ai(
                "generate",
                self.llm.generate,
                sources,
                template,
                prompt_version=prompt_version,
                on_request_started=on_request_started,
            )
        return {
            "sections": [
                {
                    "id": "summary",
                    "order": 1,
                    "title": "업무 요약",
                    "text": "\n".join(s["text"] for s in sources),
                    "source_refs": [
                        {k: s[k] for k in ("kind", "version_id", "locator")}
                        for s in sources
                    ],
                }
            ],
            "followups": [],
        }

    def check(self, body, sources, *, on_request_started=None):
        if self.llm is not None:
            return self._call_ai(
                "check",
                self.llm.check,
                body,
                sources,
                on_request_started=on_request_started,
            )
        return []

    def transcribe(self, data, container, terms):
        if not data:
            raise AppError("EXTRACTION_FAILED", 422)
        return [
            {
                "start_ms": 0,
                "end_ms": 5000,
                "raw_text": "가상 회의 전사",
                "corrected_text": "가상 회의 전사",
            }
        ]

    def verify_folder(self, integration, folder, purpose):
        if folder != "test-folder":
            raise AppError("SOURCE_ACCESS_FAILED", 422)

    def collect(self, integration, folder, file_id):
        if folder != "test-folder" or file_id != "test-document":
            raise AppError("SOURCE_ACCESS_FAILED", 422)
        return (
            "가상 Drive 자료".encode(),
            "drive.txt",
            "text/plain",
            datetime(2026, 11, 30, tzinfo=timezone.utc),
        )

    def send(self, integration, message_id, mime):
        if self.send_failure:
            raise self.send_failure
        file = self.root / f"{message_id}.eml"
        if file.exists():
            raise RuntimeError("duplicate send")
        file.write_bytes(mime)
        return "test-accepted-" + message_id

    def discover(self, integration, folder, start, end, title_query=""):
        self.verify_folder(integration, folder, "input")
        return (
            [{"id": "test-document", "name": "drive.txt"}]
            if title_query.strip().casefold() in "drive.txt"
            else []
        )

    def read_backup_file(self, integration, folder, name):
        self.verify_folder(integration, folder, "output")
        path = self.root / "drive" / name
        return (name, path.read_bytes()) if path.exists() else None

    def allocate_backup_id(self, integration, folder, name, media, data):
        self.verify_folder(integration, folder, "output")
        return name

    def read_backup_id(self, integration, folder, name, target_id):
        if target_id != name:
            return None
        return self.read_backup_file(integration, folder, name)

    def write_backup_file(self, integration, folder, name, media, data, target_id=None):
        if target_id is not None and target_id != name:
            raise AppError("BACKUP_CONFLICT", 409)
        self.verify_folder(integration, folder, "output")
        path = self.root / "drive" / name
        path.parent.mkdir(exist_ok=True)
        if path.exists() and path.read_bytes() != data:
            raise AppError("BACKUP_CONFLICT", 409)
        path.write_bytes(data)
        return name

    def revoke_integration(self, provider, protected):
        assert protected.get("fixture") is True
        return "not_supported" if provider == "discord" else "revoked"

    def verify_channel(self, provider, token):
        if token != "test-token":
            raise AppError("SOURCE_ACCESS_FAILED", 422)
        return "fixture-account", {"fixture": True}

    def verify_destination(self, integration, target):
        if target != "private":
            raise AppError("SOURCE_ACCESS_FAILED", 422)

    def notify(self, integration, target, text):
        self.verify_destination(integration, target)
        from uuid import uuid4

        key = str(uuid4())
        (self.root / f"notification-{key}.txt").write_text(text)
        return key


class TestDocumentIndex:
    def __init__(self):
        self.documents = {}

    def put(self, id, document):
        self.documents[id] = dict(document)

    def remove(self, id):
        self.documents.pop(id, None)

    def ids(self):
        return set(self.documents)

    def search(self, owner_id, title):
        return {
            id
            for id, row in self.documents.items()
            if row["owner_id"] == owner_id and title.casefold() in row["title_folded"]
        }
