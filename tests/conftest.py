"""테스트마다 별도의 PostgreSQL 스키마를 사용한다."""

import os
from uuid import uuid4

import pytest
import sqlalchemy as sa

from tests.fixtures.pdf_fonts import pdf_font_paths


@pytest.fixture(scope="session")
def validate_pdf_test_fonts() -> tuple[str, str]:
    """PDF 렌더러 테스트에서 실제 Noto Sans KR 글꼴 설정을 확인한다."""
    return pdf_font_paths()


@pytest.fixture
def postgres_database_url():
    raw = os.environ.get("HAEJWO_TEST_DATABASE_URL")
    if not raw:
        pytest.fail(
            "HAEJWO_TEST_DATABASE_URL에 격리된 PostgreSQL 테스트 DB를 지정하세요.",
            pytrace=False,
        )
    url = sa.engine.make_url(raw)
    if (
        url.drivername != "postgresql+psycopg"
        or url.host != "127.0.0.1"
        or url.database != "haejwo_test"
    ):
        pytest.fail(
            "127.0.0.1의 haejwo_test PostgreSQL DB만 사용할 수 있습니다.", pytrace=False
        )
    schema = "haejwo_test_" + uuid4().hex
    admin = sa.create_engine(url, hide_parameters=True)
    with admin.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    try:
        scoped = url.update_query_dict({"options": f"-csearch_path={schema}"})
        yield scoped.render_as_string(hide_password=False)
    finally:
        with admin.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture
def isolated_redis_url() -> str:
    """Restricts integration tests to the disposable Redis database 15."""
    value = os.environ.get("HAEJWO_TEST_REDIS_URL")
    if not value:
        pytest.fail("HAEJWO_TEST_REDIS_URL에 격리된 Redis를 지정하세요.", pytrace=False)
    url = sa.engine.make_url(value)
    if url.host != "127.0.0.1" or url.database != "15":
        pytest.fail("127.0.0.1의 격리 Redis DB 15만 사용할 수 있습니다.", pytrace=False)
    return value
