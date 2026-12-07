"""Backup manifest signature boundary, separate from session and encryption keys.

Production keys are explicit KMS asymmetric signing key ARNs; test keys can
never verify a production package. A v1 legacy key must be provided explicitly.
"""

import base64
import hashlib
import hmac
from typing import Any

from app.core.config import Config
from app.core.contracts import digest
from app.core.exceptions import AppError, require

TEST_KEY_ID = "haejwo-local-test-v2"
TEST_KEY = b"local-test-backup-signing-only-not-a-production-key"
TEST_ALGORITHM = "HMAC_SHA_256_TEST"
KMS_ALGORITHM = "RSASSA_PSS_SHA_256"


class ManifestSigner:
    def __init__(self, config: Config) -> None:
        self.config = config

    def _kms(self):
        import boto3

        return boto3.client("kms", region_name=self.config.aws_region)

    def _production_keys(self):
        c = self.config
        return {
            x.strip()
            for x in [c.backup_signing_key_id, *c.backup_verify_key_ids.split(",")]
            if x.strip()
        }

    @staticmethod
    def _message(facts: dict[str, Any]) -> bytes:
        return bytes.fromhex(digest(facts))

    def sign(self, facts: dict[str, Any]) -> tuple[dict[str, Any], str]:
        c = self.config
        if c.use_test_adapters:
            signed = {
                **facts,
                "schema_version": "2",
                "algorithm": TEST_ALGORITHM,
                "key_id": TEST_KEY_ID,
            }
            return signed, hmac.new(
                TEST_KEY, self._message(signed), hashlib.sha256
            ).hexdigest()
        key = c.backup_signing_key_id
        if not (key.startswith("arn:") and ":key/" in key and key != c.kms_key_id):
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                "별도 백업 서명 KMS 키 ARN을 설정하세요.",
                retryable=True,
                auto_retry=False,
                external_result="not_started",
            )
        signed = {
            **facts,
            "schema_version": "2",
            "algorithm": KMS_ALGORITHM,
            "key_id": key,
        }
        try:
            signature = self._kms().sign(
                KeyId=key,
                Message=self._message(signed),
                MessageType="DIGEST",
                SigningAlgorithm=KMS_ALGORITHM,
            )
            require(signature["KeyId"] == key, "BACKUP_INVALID", 422)
            return signed, base64.b64encode(signature["Signature"]).decode("ascii")
        except AppError:
            raise
        except Exception:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                external_result="confirmed_failure",
            ) from None

    def verify(self, facts: dict[str, Any], signature: str) -> bool:
        c = self.config
        if facts.get("schema_version") == "1":
            key = c.legacy_backup_verify_key
            return bool(key) and hmac.compare_digest(
                signature,
                hmac.new(
                    key.encode(), digest(facts).encode(), hashlib.sha256
                ).hexdigest(),
            )
        if facts.get("schema_version") != "2":
            return False
        if c.use_test_adapters:
            if (
                facts.get("key_id") != TEST_KEY_ID
                or facts.get("algorithm") != TEST_ALGORITHM
            ):
                return False
            return hmac.compare_digest(
                signature,
                hmac.new(TEST_KEY, self._message(facts), hashlib.sha256).hexdigest(),
            )
        key = facts.get("key_id")
        if (
            not isinstance(key, str)
            or key not in self._production_keys()
            or key == c.kms_key_id
            or not key.startswith("arn:")
            or ":key/" not in key
            or facts.get("algorithm") != KMS_ALGORITHM
        ):
            return False
        try:
            raw = base64.b64decode(signature, validate=True)
        except ValueError, TypeError:
            return False
        try:
            result = self._kms().verify(
                KeyId=key,
                Message=self._message(facts),
                MessageType="DIGEST",
                Signature=raw,
                SigningAlgorithm=KMS_ALGORITHM,
            )
            return result["KeyId"] == key and result["SignatureValid"] is True
        except Exception as exc:
            if (
                getattr(exc, "response", {}).get("Error", {}).get("Code")
                == "KMSInvalidSignatureException"
            ):
                return False
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                external_result="confirmed_failure",
            ) from None
