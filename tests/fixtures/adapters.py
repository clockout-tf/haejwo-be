"""외부 경계만 대체한다. DB/HTTP/권한/Job/PDF는 제품 코드를 실행한다."""

import json
from collections.abc import Callable
from datetime import datetime, timezone

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.report import CURRENT_GENERATION_PROMPT_VERSION
from app.platform.document_extraction import PdfPlumberAdapter
from app.platform.google_adapter import GoogleAdapter
from app.platform.openai_report import OpenAIReportAdapter


def _native_draft(sources: list[dict], template: dict) -> dict:
    """Exercise registered native structure without inventing source facts."""
    source_text = "\n".join(source["text"] for source in sources)
    refs = [
        {key: source[key] for key in ("kind", "version_id", "locator")}
        for source in sources
    ]
    manual_ids = set(template.get("user_authored_section_ids", []))
    structures = template.get("sections") or ["summary"]
    tables = sorted(template.get("table_columns", []), key=lambda item: item["table"])
    sections = []
    for order, item in enumerate(structures, 1):
        key = item if isinstance(item, str) else item["id"]
        title = (
            item.get("title", key)
            if isinstance(item, dict)
            else ("업무 요약" if key == "summary" else key)
        )
        manual = key in manual_ids
        section = {
            "id": key,
            "title": title,
            "order": order,
            "text": "" if manual else source_text,
            "source_refs": [] if manual else refs,
        }
        if not manual:
            structured = []
            for table in tables:
                if table["section_id"] != key:
                    continue
                headers = table["headers"]
                values = [""] * len(headers)
                field = next(
                    (
                        index
                        for index, header in enumerate(headers)
                        if any(
                            word in header
                            for word in ("내역", "의견", "내용", "요약", "비고")
                        )
                    ),
                    0,
                )
                values[field] = source_text
                structured.append({"headers": headers, "rows": [values]})
            if structured:
                section["tables"] = structured
        sections.append(section)
    return {"sections": sections, "followups": []}


def _storyboard_draft(sources: list[dict]) -> dict:
    boards = {}
    steps = {}
    evidence = []
    for index, source in enumerate(sources, 1):
        if not source["locator"].startswith("question:"):
            continue
        identity = source["locator"].split(":", 1)[1]
        boards[identity] = {
            "objective": "",
            "material": "",
            "quiz": "",
            "review": "",
        }
        for sequence, (timecode, screen, narration) in enumerate(
            (
                ("00:00–00:12", "원문 문항 제시", source["text"]),
                ("00:12–00:24", "핵심 조건 확인", "제시된 조건을 확인합니다."),
                ("00:24–00:36", "풀이 과정", "조건을 적용해 설명합니다."),
                ("00:36–00:48", "이해 점검", "핵심 내용을 다시 확인합니다."),
            ),
            1,
        ):
            steps[f"step-{index}-{sequence}"] = {
                "story_id": identity,
                "timecode": timecode,
                "screen": screen,
                "narration": narration,
            }
        evidence.append(f"s{index}")
    return {
        "values": [
            {
                "field_id": field,
                "value_json": json.dumps(
                    {"order": list(rows), "rows": rows}, ensure_ascii=False
                ),
                "evidence_keys": evidence[:100],
            }
            for field, rows in (("storyboards", boards), ("story_steps", steps))
        ]
    }


def _weekly_research_draft(template: dict, sources: list[dict]) -> dict:
    facts = template["facts"]
    current = facts["document_count"]["value"]
    previous = facts["previous_document_count"]["value"]
    documents = facts["documents"]
    companies, themes, rows = [], [], {}
    for identity in documents["order"]:
        source = documents["rows"][identity]
        companies.append(source["company"]["value"])
        theme = source["source_theme"]["value"]
        if theme:
            themes.append(theme)
        rows[identity] = {
            "theme": theme or "",
            "judgment": source["source_judgment"]["value"] or "",
        }
    values = {
        "weekly_summary": f"수록 기간의 신규 문서는 {current}건, 전주 비교 문서는 {previous}건입니다.",
    }
    if rows:
        values.update(
            weekly_title="주간 신규 문서 검토",
            target_companies=", ".join(dict.fromkeys(companies)),
            main_theme=", ".join(dict.fromkeys(themes)),
            document_analysis={"order": list(rows), "rows": rows},
        )
    locators = {row["locator"] for row in template["evidence"].values()}
    evidence = [
        f"s{number}"
        for number, source in enumerate(sources, 1)
        if source["locator"] in locators
    ][:20]
    return {
        "values": [
            {
                "field_id": key,
                "value_json": json.dumps(value, ensure_ascii=False),
                "evidence_keys": evidence,
            }
            for key, value in values.items()
        ]
    }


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
        return self.extractor.extract(data, name, media, page_only=True)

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
        if template.get("definition_format") == "flow_v2":
            properties = template["authored_schema"]["properties"]
            if template.get("template_key") == "D04-02":
                return _weekly_research_draft(template, sources)
            if {"storyboards", "story_steps"} <= properties.keys():
                return _storyboard_draft(sources)
            first_text = next(
                (
                    name
                    for name, schema in properties.items()
                    if schema.get("type") == "string"
                ),
                None,
            )
            field = next(
                (name for name in ("weekly_summary", "analysis") if name in properties),
                first_text,
            )
            size = min(1200, properties[field].get("maxLength", 1200)) if field else 0
            value = "\n".join(source["text"] for source in sources)[:size]
            return {
                "values": [
                    {
                        "field_id": field,
                        "value_json": json.dumps(value, ensure_ascii=False),
                        "evidence_keys": list(template["evidence"])[:20],
                    },
                ]
                if field and value
                else []
            }
        return _native_draft(sources, template)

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
