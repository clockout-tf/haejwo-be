"""개발 환경 전용 로컬 연동 자격증명 보호."""

import hashlib
import json

from cryptography.exceptions import InvalidTag
from joserfc import jwe, jwk
from joserfc.errors import DecodeError

from app.core.config import Config


def _key(config: Config) -> bytes:
    if (
        config.app_env != "development"
        or len(config.local_integration_key.encode()) < 32
    ):
        raise RuntimeError("로컬 연동 키는 별도 개발 환경에서만 사용할 수 있습니다")
    return hashlib.sha256(config.local_integration_key.encode()).digest()


def encrypt(config: Config, values: dict) -> dict[str, str]:
    encrypted = jwe.encrypt_compact(
        {"alg": "dir", "enc": "A256GCM"},
        json.dumps(values).encode(),
        jwk.import_key(_key(config), "oct"),
        algorithms=["dir", "A256GCM"],
    )
    return {"ciphertext": str(encrypted)}


def decrypt(config: Config, protected: dict) -> dict:
    try:
        result = jwe.decrypt_compact(
            protected["ciphertext"],
            jwk.import_key(_key(config), "oct"),
            algorithms=["dir", "A256GCM"],
        )
    except DecodeError as error:
        if not isinstance(error.__cause__, InvalidTag):
            raise
        raise InvalidTag from error
    if result.protected != {"alg": "dir", "enc": "A256GCM"}:
        raise ValueError("잘못된 로컬 자격증명 형식")
    return json.loads(result.plaintext)
