from contextvars import ContextVar

from app.core.adapters import RealAdapters
from app.core.config import Config
from app.modules.report.renderer import PdfRenderer
from app.platform.database.store import create_engine
from app.platform.observability import Telemetry, bind_database_observability
from app.platform.storage.files import LocalStorage, S3Storage

COMMAND_KEY = ContextVar("command_key", default="")


class Runtime:
    def __init__(self, config: Config):
        config.validate_runtime()
        self.config = config
        self.engine = create_engine(config.database_url)
        self.telemetry = Telemetry(config)
        bind_database_observability(self.engine, lambda: self.telemetry)
        if config.use_test_adapters:
            from app.platform.google_adapter import GoogleAdapter
            from tests.fixtures.adapters import TestAdapters

            self.adapters = TestAdapters(config, GoogleAdapter(config, self.engine))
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

            self.search = DocumentIndex(config.elasticsearch_url)
        self.renderer = PdfRenderer(config.pdf_font_regular, config.pdf_font_bold)

    @property
    def command_key(self) -> str:
        return COMMAND_KEY.get()
