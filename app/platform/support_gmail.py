"""운영 전용 Gmail 자격증명으로 고객 문의 답변을 발송한다."""

import base64
import json
from email.message import EmailMessage
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2

from app.core.deadlines import http_timeout
from app.core.exceptions import AppError, rate_limit_error

if TYPE_CHECKING:
    from app.core.config import Config


class SupportGmail:
    def __init__(self, config: "Config") -> None:
        self.config = config

    def access_token(self) -> str:
        config = self.config
        if (
            config.app_env == "test"
            or config.use_test_adapters
            or not config.support_gmail_credentials_file
            or not config.support_gmail_sender
        ):
            raise AppError("OAUTH_SCOPE_REQUIRED", 403, owner="operator")
        try:
            credentials = json.loads(
                Path(config.support_gmail_credentials_file).read_text(encoding="utf-8")
            )
            client_id, client_secret, refresh_token = (
                credentials[key]
                for key in ("client_id", "client_secret", "refresh_token")
            )
            if not all(
                isinstance(value, str) and value.strip()
                for value in (client_id, client_secret, refresh_token)
            ):
                raise ValueError("missing credentials")
        except OSError, ValueError, TypeError, KeyError:
            raise AppError("OAUTH_SCOPE_REQUIRED", 403, owner="operator") from None
        try:
            response = httpx2.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                },
                timeout=http_timeout(httpx2, 10),
            )
        except httpx2.HTTPError:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                external_result="not_started",
                origin="network",
            ) from None
        if response.status_code == 429:
            raise rate_limit_error(response.headers)
        if response.status_code >= 500:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                external_result="not_started",
                origin="external_service",
            )
        if response.status_code != 200:
            raise AppError("OAUTH_SCOPE_REQUIRED", 403, owner="operator")
        try:
            payload = response.json()
            token = payload["access_token"]
            rotated = payload.get("refresh_token")
            if (
                not isinstance(token, str)
                or not token
                or rotated not in (None, refresh_token)
            ):
                raise ValueError("invalid token")
        except ValueError, TypeError, KeyError:
            raise AppError("OAUTH_SCOPE_REQUIRED", 403, owner="operator") from None
        return token

    def send(self, token: str, recipient: str, text: str) -> str:
        message = EmailMessage()
        message["From"] = self.config.support_gmail_sender
        message["To"] = recipient
        message["Subject"] = "해줘 고객 문의 답변"
        message.set_content(text)
        try:
            response = httpx2.post(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                headers={"Authorization": f"Bearer {token}"},
                json={"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()},
                timeout=http_timeout(httpx2, 30),
            )
        except httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                external_result="not_started",
                origin="network",
            ) from None
        except httpx2.HTTPError:
            raise AppError(
                "RESULT_UNKNOWN", 409, external_result="unknown", origin="network"
            ) from None
        if response.status_code == 429:
            raise rate_limit_error(response.headers)
        if response.status_code >= 500:
            raise AppError(
                "RESULT_UNKNOWN",
                409,
                external_result="unknown",
                origin="external_service",
            )
        if response.status_code in {401, 403}:
            raise AppError(
                "OAUTH_SCOPE_REQUIRED",
                403,
                external_result="confirmed_failure",
                owner="operator",
            )
        if not 200 <= response.status_code < 300:
            raise AppError(
                "SOURCE_ACCESS_FAILED",
                422,
                external_result="confirmed_failure",
                owner="operator",
            )
        try:
            provider_id = response.json()["id"]
            if not isinstance(provider_id, str) or not provider_id:
                raise ValueError("missing message id")
        except ValueError, TypeError, KeyError:
            raise AppError(
                "RESULT_UNKNOWN",
                409,
                external_result="unknown",
                origin="external_service",
            ) from None
        return provider_id
