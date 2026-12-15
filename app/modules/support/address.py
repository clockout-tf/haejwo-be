"""문의 답변용 수신 주소는 운영 콘솔과 발송 worker가 공유하는 전용 키로 보호한다."""

import hashlib

from joserfc import jwe, jwk

from app.core.config import Config
from app.core.exceptions import AppError


def _key(config: Config) -> bytes:
    secret = config.support_recipient_key
    if not secret and config.app_env == "test" and config.use_test_adapters:
        secret = "isolated-support-test-address-key-only"
    if len(secret.encode()) < 32:
        raise AppError(
            "SERVICE_UNAVAILABLE",
            503,
            "문의 답변 발송 설정을 확인하세요.",
            owner="operator",
        )
    return hashlib.sha256(secret.encode()).digest()


def protect_address(config: Config, email: str) -> str:
    encrypted = jwe.encrypt_compact(
        {"alg": "dir", "enc": "A256GCM"},
        email.encode(),
        jwk.import_key(_key(config), "oct"),
        algorithms=["dir", "A256GCM"],
    )
    return str(encrypted)


def reveal_address(config: Config, ciphertext: str) -> str:
    result = jwe.decrypt_compact(
        ciphertext,
        jwk.import_key(_key(config), "oct"),
        algorithms=["dir", "A256GCM"],
    )
    return result.plaintext.decode()
