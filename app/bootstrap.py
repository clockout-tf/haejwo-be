from contextvars import ContextVar

from app.core.adapters import RealAdapters
from app.core.config import Config
from app.core.surface import ApiSurface
from app.modules.report.renderer import PdfRenderer
from app.platform.database.store import create_engine
from app.platform.observability import Telemetry, bind_database_observability
from app.platform.storage.files import LocalStorage, S3Storage

COMMAND_KEY = ContextVar("command_key", default="")


class ApiRuntime:
    """회원 API와 운영 API가 공통으로 사용하는 DB 및 관측성 연결."""

    def __init__(self, config: Config):
        config.validate_runtime()
        self.config = config
        self.engine = create_engine(config.database_url)
        self.telemetry = Telemetry(config)
        self.physical_storage = (
            S3Storage(config.s3_bucket, config.kms_key_id, config.aws_region)
            if config.api_surface is ApiSurface.OPERATOR
            and config.s3_bucket
            and config.kms_key_id
            and not config.local_integration_key
            else None
        )
        bind_database_observability(self.engine, lambda: self.telemetry)

    @property
    def command_key(self) -> str:
        return COMMAND_KEY.get()


class Runtime(ApiRuntime):
    """회원 업무를 처리하는 외부 연동과 자료 저장소."""

    def __init__(self, config: Config):
        super().__init__(config)
        from app.platform.support_gmail import SupportGmail

        self.support_gmail = SupportGmail(config)
        if config.use_test_adapters:
            from app.platform.google_adapter import GoogleAdapter
            from app.platform.openai_report import OpenAIReportAdapter
            from tests.fixtures.adapters import TestAdapters

            llm = OpenAIReportAdapter(config) if config.uses_real_ai else None
            self.adapters = TestAdapters(
                config,
                GoogleAdapter(config, self.engine),
                llm=llm,
                telemetry=self.telemetry,
            )
            self.storage = LocalStorage(config.storage_dir)
        else:
            self.adapters = RealAdapters(config, self.engine, telemetry=self.telemetry)
            if config.local_integration_key:
                self.storage = LocalStorage(config.storage_dir)
            else:
                if not config.s3_bucket or not config.kms_key_id:
                    raise RuntimeError("S3_BUCKET/KMS_KEY_ID 설정 필요")
                self.storage = S3Storage(
                    config.s3_bucket, config.kms_key_id, config.aws_region
                )
        self.physical_storage = self.storage
        use_memory_index = config.document_index_backend == "memory" or (
            config.document_index_backend == "auto"
            and config.use_test_adapters
            and config.database_url.startswith("sqlite")
        )
        if use_memory_index:
            from tests.fixtures.adapters import TestDocumentIndex

            self.search = TestDocumentIndex()
        else:
            from app.platform.document_index import DocumentIndex

            self.search = DocumentIndex(
                config.elasticsearch_url,
                ca_certs=config.elasticsearch_ca_certs,
            )
        self.renderer = PdfRenderer(config.pdf_font_regular, config.pdf_font_bold)
        if config.app_env != "test":
            from app.use_cases.default_catalog import ensure_default_catalog

            ensure_default_catalog(self)
