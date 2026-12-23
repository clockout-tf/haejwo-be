import json
import re
from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.surface import ApiSurface

PDF_FONT_DIRECTORY = Path(__file__).resolve().parent.parent / "fonts"


class CompanyAIBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    daily_limit_microusd: int | None = Field(default=None, ge=1)
    monthly_limit_microusd: int | None = Field(default=None, ge=1)


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        secrets_dir="/run/secrets" if Path("/run/secrets").is_dir() else None,
        extra="ignore",
        hide_input_in_errors=True,
    )
    api_surface: ApiSurface = ApiSurface.MEMBER
    app_env: Literal["test", "development", "staging", "production"] = "production"
    database_url: str = Field(
        default="postgresql+psycopg://haejwo:haejwo@postgres:5432/haejwo",
        repr=False,
    )
    redis_url: str = Field(default="redis://redis:6379/0", repr=False)
    member_lookup_per_minute_limit: int = Field(default=10, ge=1, le=1000)
    member_lookup_per_day_limit: int = Field(default=100, ge=1, le=100_000)
    elasticsearch_url: str = Field(default="http://elasticsearch:9200", repr=False)
    elasticsearch_ca_certs: str = ""
    document_index_backend: Literal["auto", "memory", "elasticsearch"] = "auto"
    storage_dir: Path = Path(".local/storage")
    max_report_recipients: int = Field(default=50, ge=1, le=50)
    report_link_allowed_domains: str = ""
    s3_bucket: str = ""
    kms_key_id: str = ""
    local_integration_key: str = Field(default="", repr=False)
    backup_signing_key_id: str = ""
    backup_verify_key_ids: str = ""
    legacy_backup_verify_key: str = Field(default="", repr=False)
    aws_region: str = "ap-northeast-2"
    support_recipient_key: str = Field(default="", repr=False)
    support_gmail_credentials_file: str = Field(default="", repr=False)
    support_gmail_sender: str = Field(default="", repr=False)
    public_mascot_url: str = ""
    otel_traces_exporter: Literal["otlp", "none"] = "otlp"
    otel_exporter_otlp_endpoint: str = ""
    member_origin: str = ""
    origin: str = "http://localhost:8000"
    session_secret: str = Field(default="", repr=False)
    nickname_reserved_words: str = "system,admin"
    nickname_blocked_fragments: str = "씨발"
    google_client_id: str = Field(default="", repr=False)
    google_client_secret: str = Field(default="", repr=False)
    google_oauth_client_file: str = Field(default="", repr=False)
    slack_client_id: str = ""
    slack_client_secret: str = Field(default="", repr=False)
    discord_client_id: str = ""
    discord_client_secret: str = Field(default="", repr=False)
    discord_bot_token: str = Field(default="", repr=False)
    openai_api_key: str = Field(default="", repr=False)
    generation_model: str = "gpt-5.4-mini"
    review_model: str = "gpt-5.4-mini"
    ai_input_price_microusd_per_million: int = 0
    ai_output_price_microusd_per_million: int = 0
    ai_context_limit: int = 0
    review_ai_context_limit: int = 0
    review_ai_input_price_microusd_per_million: int = 0
    review_ai_output_price_microusd_per_million: int = 0
    ai_daily_cost_limit_microusd: int | None = Field(default=None, ge=1)
    ai_monthly_cost_limit_microusd: int | None = Field(default=None, ge=1)
    ai_company_budgets: dict[str, CompanyAIBudget] = Field(
        default_factory=dict, repr=False
    )
    stt_device: Literal["cpu", "cuda"] = "cpu"
    stt_compute_type: Literal["int8", "float16", "int8_float16"] = "int8"
    stt_model: str = "large-v3-turbo"
    stt_model_revision: str = Field(
        default="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        pattern=r"^[0-9a-f]{40}$",
    )
    use_test_adapters: bool = False
    install_default_catalog_in_test: bool = False
    ai_adapter: Literal["auto", "openai"] = "auto"
    test_login_key: str = Field(default="", repr=False)
    test_run_id: str = ""
    cookie_secure: bool = True
    pdf_font_regular: str = str(PDF_FONT_DIRECTORY / "NotoSansKR-Regular.ttf")
    pdf_font_bold: str = str(PDF_FONT_DIRECTORY / "NotoSansKR-Bold.ttf")

    @field_validator("ai_company_budgets")
    @classmethod
    def company_budget_keys_are_canonical_ids(
        cls, value: dict[str, CompanyAIBudget]
    ) -> dict[str, CompanyAIBudget]:
        for company_id in value:
            try:
                canonical_id = str(UUID(company_id))
            except ValueError, TypeError, AttributeError:
                raise ValueError("회사 AI 예산 키는 회사 ID여야 합니다.") from None
            if company_id != canonical_id:
                raise ValueError("회사 AI 예산 키는 정규 회사 ID여야 합니다.")
        return value

    @property
    def session_cookie_name(self) -> str:
        return self.api_surface.cookie_name_for(
            test_mode=self.app_env == "test", secure=self.cookie_secure
        )

    @property
    def uses_real_ai(self) -> bool:
        """AI만 실제 OpenAI 어댑터로 실행하는지 반환한다."""
        return self.ai_adapter == "openai" or not self.use_test_adapters

    @model_validator(mode="after")
    def load_google_oauth_file(self) -> Self:
        """명시한 Google 웹 OAuth 파일을 프로세스 시작 시에만 읽는다."""
        if not self.google_oauth_client_file:
            return self
        if self.app_env == "test" or self.use_test_adapters:
            raise ValueError("테스트 환경에 실제 OAuth 파일을 연결할 수 없습니다.")
        if self.google_client_id or self.google_client_secret:
            raise ValueError("Google OAuth 환경변수와 파일 중 한 방식만 설정하세요.")
        try:
            data = json.loads(
                Path(self.google_oauth_client_file).read_text(encoding="utf-8")
            )
            web = data["web"]
            client_id = web["client_id"]
            client_secret = web["client_secret"]
            if not all(
                isinstance(value, str) and value.strip()
                for value in (client_id, client_secret)
            ):
                raise ValueError("missing credential")
        except OSError, ValueError, TypeError, KeyError:
            # 경로, 파일 내용 및 JSON 파서 오류를 로그/응답에 전달하지 않는다.
            raise ValueError("Google 웹 OAuth 자격증명 파일을 확인하세요.") from None
        self.google_client_id = client_id
        self.google_client_secret = client_secret
        return self

    def validate_runtime(self) -> None:
        if self.install_default_catalog_in_test and (
            self.app_env != "test"
            or not self.use_test_adapters
            or self.database_url.startswith("sqlite")
            or not self.test_login_key
            or not re.fullmatch(r"haejwo-e2e-[a-z0-9]{12,32}", self.test_run_id)
        ):
            raise RuntimeError(
                "기본 카탈로그 테스트 초기화는 격리된 E2E 환경에서만 사용할 수 있습니다"
            )
        if (
            self.api_surface is ApiSurface.MEMBER
            and (
                self.app_env in {"staging", "production"}
                or (
                    self.app_env == "development"
                    and self.uses_real_ai
                    and bool(self.openai_api_key)
                )
            )
            and (
                self.ai_daily_cost_limit_microusd is None
                or self.ai_monthly_cost_limit_microusd is None
            )
        ):
            raise RuntimeError("AI 일·월 사용자 비용 한도 설정이 필요합니다")
        if self.member_lookup_per_day_limit < self.member_lookup_per_minute_limit:
            raise RuntimeError("24시간 조회 한도는 1분 조회 한도 이상이어야 합니다")
        if self.local_integration_key and (
            self.app_env != "development"
            or len(self.local_integration_key.encode()) < 32
            or self.s3_bucket
            or self.kms_key_id
        ):
            raise RuntimeError("로컬 연동 키는 별도 개발 환경에서만 사용할 수 있습니다")
        if self.document_index_backend == "memory" and self.app_env != "test":
            raise RuntimeError("메모리 검색 대역은 test 환경에서만 허용")
        if self.use_test_adapters and self.app_env != "test":
            raise RuntimeError("테스트 대역은 test 환경에서만 허용")
        if self.app_env != "test" and (
            self.database_url.startswith("sqlite") or not self.cookie_secure
        ):
            raise RuntimeError("SQLite와 비보안 쿠키는 test 환경에서만 허용")
        if self.app_env != "test" and len(self.session_secret) < 32:
            raise RuntimeError("SESSION_SECRET 설정 필요")
        if self.app_env in {"staging", "production"}:
            from urllib.parse import parse_qs, urlsplit

            from sqlalchemy.engine import make_url

            if self.session_secret == "local-test-only-secret-do-not-use-production":
                raise RuntimeError("운영 환경에 테스트 세션 키를 사용할 수 없습니다")

            origin = urlsplit(self.origin)
            if (
                origin.scheme != "https"
                or not origin.hostname
                or origin.username
                or origin.password
                or origin.path not in {"", "/"}
                or origin.query
                or origin.fragment
                or self.origin.endswith("/")
            ):
                raise RuntimeError("운영 ORIGIN은 경로 없는 HTTPS 주소여야 합니다")
            if self.api_surface is ApiSurface.OPERATOR:
                member = urlsplit(self.member_origin)
                if (
                    member.scheme != "https"
                    or not member.hostname
                    or member.hostname == origin.hostname
                ):
                    raise RuntimeError(
                        "운영 콘솔에는 회원 앱과 다른 HTTPS 호스트가 필요합니다"
                    )
            db = make_url(self.database_url)
            if (
                db.get_backend_name() != "postgresql"
                or not db.host
                or db.query.get("sslmode") != "verify-full"
            ):
                raise RuntimeError("운영 PostgreSQL은 sslmode=verify-full이 필요합니다")
            redis = urlsplit(self.redis_url)
            redis_options = parse_qs(redis.query)
            if (
                redis.scheme != "rediss"
                or not redis.hostname
                or redis_options.get("ssl_cert_reqs") != ["required"]
                or redis_options.get("ssl_check_hostname", ["true"]) != ["true"]
            ):
                raise RuntimeError("운영 Redis는 TLS가 필요합니다")
            search = urlsplit(self.elasticsearch_url)
            if self.api_surface is ApiSurface.MEMBER and (
                search.scheme != "https" or not search.hostname
            ):
                raise RuntimeError("운영 Elasticsearch는 HTTPS가 필요합니다")
            if not self.google_client_id or not self.google_client_secret:
                raise RuntimeError("운영 Google OAuth 설정이 필요합니다")
            if self.test_login_key or self.test_run_id:
                raise RuntimeError(
                    "운영 환경에 테스트 로그인 설정을 사용할 수 없습니다"
                )
