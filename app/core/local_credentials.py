"""개발 환경 전용 로컬 연동 자격증명 보호."""

import hashlib
import json

from authlib.jose import JsonWebEncryption

from app.core.config import Config


def _key(config: Config) -> bytes:
    if (
        config.app_env != "development"
        or len(config.local_integration_key.encode()) < 32
    ):
        raise RuntimeError("로컬 연동 키는 별도 개발 환경에서만 사용할 수 있습니다")
    return hashlib.sha256(config.local_integration_key.encode()).digest()


def encrypt(config: Config, values: dict) -> dict[str, str]:
    encrypted = JsonWebEncryption(algorithms=["dir", "A256GCM"]).serialize_compact(
        {"alg": "dir", "enc": "A256GCM"}, json.dumps(values).encode(), _key(config)
    )
    return {"ciphertext": encrypted.decode("ascii")}


def decrypt(config: Config, protected: dict) -> dict:
    result = JsonWebEncryption(algorithms=["dir", "A256GCM"]).deserialize_compact(
        protected["ciphertext"], _key(config)
    )
    if result["header"] != {"alg": "dir", "enc": "A256GCM"}:
        raise ValueError("잘못된 로컬 자격증명 형식")
    return json.loads(result["payload"])
