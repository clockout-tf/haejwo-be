"""실제 Slack/Discord 비공개 알림 제공자. 임의 URL 호출 및 토큰 응답 노출 금지."""

from __future__ import annotations

import base64
import json
import re
from typing import TYPE_CHECKING, Any

from app.core.deadlines import http_timeout
from app.core.exceptions import AppError, rate_limit_error, require
from app.modules.reminder import public_mascot

if TYPE_CHECKING:
    from app.core.config import Config


class ChannelAdapter:
    def __init__(self, config: Config) -> None:
        self.config = config

    def protect(self, token: str) -> dict[str, str]:
        if self.config.local_integration_key:
            from app.core.local_credentials import encrypt

            return encrypt(self.config, {"token": token})
        import boto3

        result = boto3.client("kms", region_name=self.config.aws_region).encrypt(
            KeyId=self.config.kms_key_id,
            Plaintext=json.dumps({"token": token}).encode(),
        )
        return {"ciphertext": base64.b64encode(result["CiphertextBlob"]).decode()}

    def token(self, integration: dict) -> str:
        if self.config.local_integration_key:
            from app.core.local_credentials import decrypt

            return decrypt(self.config, integration["encrypted_credentials"])["token"]
        import boto3

        raw = boto3.client("kms", region_name=self.config.aws_region).decrypt(
            KeyId=self.config.kms_key_id,
            CiphertextBlob=base64.b64decode(
                integration["encrypted_credentials"]["ciphertext"]
            ),
        )["Plaintext"]
        return json.loads(raw)["token"]

    def request(
        self,
        provider: str,
        token: str,
        method: str,
        path: str,
        *,
        send: bool = False,
        bearer: bool = False,
        **kwargs: Any,
    ) -> dict:
        import httpx2

        base = (
            "https://slack.com/api/"
            if provider == "slack"
            else "https://discord.com/api/v10/"
        )
        timeout = http_timeout(httpx2, 20)
        try:
            r = httpx2.request(
                method,
                base + path,
                headers={
                    "Authorization": (
                        "Bearer " if provider == "slack" or bearer else "Bot "
                    )
                    + token
                },
                timeout=timeout,
                **kwargs,
            )
        except Exception:
            raise AppError(
                "RESULT_UNKNOWN" if send else "INTEGRATION_UNAVAILABLE",
                409 if send else 503,
                external_result="unknown" if send else "not_started",
                origin="network",
                retryable=not send,
            ) from None
        if r.status_code == 429:
            raise rate_limit_error(r.headers)
        if r.status_code >= 500:
            raise AppError(
                "RESULT_UNKNOWN" if send else "INTEGRATION_UNAVAILABLE",
                409 if send else 503,
                external_result="unknown" if send else "not_started",
                origin="external_service",
                retryable=not send,
            )
        if not 200 <= r.status_code < 300:
            raise AppError(
                "SOURCE_ACCESS_FAILED",
                422,
                external_result="confirmed_failure",
                origin="external_service",
            )
        try:
            body = r.json()
        except Exception:
            raise AppError(
                "RESULT_UNKNOWN" if send else "INTEGRATION_UNAVAILABLE",
                409 if send else 503,
                external_result="unknown" if send else "not_started",
            ) from None
        if not isinstance(body, dict):
            raise AppError(
                "RESULT_UNKNOWN" if send else "INTEGRATION_UNAVAILABLE",
                409 if send else 503,
                external_result="unknown" if send else "not_started",
            )
        if provider == "slack" and not isinstance(body.get("ok"), bool):
            raise AppError(
                "RESULT_UNKNOWN" if send else "INTEGRATION_UNAVAILABLE",
                409 if send else 503,
                external_result="unknown" if send else "not_started",
            )
        if provider == "slack" and not body.get("ok"):
            error = body.get("error")
            if error == "ratelimited":
                raise AppError(
                    "PROVIDER_RATE_LIMIT",
                    429,
                    external_result="confirmed_failure",
                    retryable=True,
                    origin="external_service",
                )
            raise AppError(
                "SOURCE_ACCESS_FAILED",
                422,
                external_result="confirmed_failure",
                origin="external_service",
            )
        return body

    def _oauth_exchange(self, provider: str, code: str) -> dict:
        import httpx2

        slack = provider == "slack"
        config = self.config
        try:
            response = httpx2.post(
                "https://slack.com/api/oauth.v2.access"
                if slack
                else "https://discord.com/api/oauth2/token",
                data={
                    "client_id": config.slack_client_id
                    if slack
                    else config.discord_client_id,
                    "client_secret": config.slack_client_secret
                    if slack
                    else config.discord_client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": config.origin + "/mypage",
                },
                timeout=http_timeout(httpx2, 20),
            )
            require(response.status_code == 200, "SOURCE_ACCESS_FAILED", 422)
            tokens = response.json()
        except httpx2.HTTPError, ValueError:
            raise AppError("INTEGRATION_UNAVAILABLE", 503) from None
        require(
            isinstance(tokens, dict)
            and tokens.get("access_token")
            and (not slack or tokens.get("ok")),
            "SOURCE_ACCESS_FAILED",
            422,
        )
        return tokens

    def authorize_dm(self, provider: str, code: str) -> dict:
        """Derive the recipient only from the provider's OAuth identity."""
        tokens = self._oauth_exchange(provider, code)
        token = tokens["access_token"]
        if provider == "slack":
            recipient = (tokens.get("authed_user") or {}).get("id")
            require(bool(recipient), "SOURCE_ACCESS_FAILED", 422)
            opened = self.request(
                provider, token, "POST", "conversations.open", json={"users": recipient}
            )
            target = (opened.get("channel") or {}).get("id")
            require(
                isinstance(target, str) and target.startswith("D"),
                "SOURCE_ACCESS_FAILED",
                422,
            )
        else:
            identity = self.request(provider, token, "GET", "users/@me", bearer=True)
            recipient = identity.get("id")
            token = self.config.discord_bot_token
            require(
                bool(token and recipient and not identity.get("bot")),
                "SOURCE_ACCESS_FAILED",
                422,
            )
            opened = self.request(
                provider,
                token,
                "POST",
                "users/@me/channels",
                json={"recipient_id": recipient},
            )
            target = opened.get("id")
            require(
                opened.get("type") == 1
                and bool(target)
                and [r.get("id") for r in opened.get("recipients", [])] == [recipient],
                "SOURCE_ACCESS_FAILED",
                422,
            )
        self.verify_destination_token(provider, token, target)
        account, protected = self.verify(provider, token)
        return {
            "account": account,
            "protected": {**protected, "dm_target": target},
            "target_ref": target,
        }

    def verify_identity(self, provider: str, token: str) -> str:
        require(
            provider in {"slack", "discord"} and 0 < len(token) <= 4096,
            "VALIDATION_ERROR",
            422,
        )
        body = self.request(
            provider,
            token,
            "POST" if provider == "slack" else "GET",
            "auth.test" if provider == "slack" else "users/@me",
        )
        require(
            bool(body.get("user_id" if provider == "slack" else "id"))
            and (provider == "slack" or body.get("bot") is True),
            "SOURCE_ACCESS_FAILED",
            422,
        )
        return (
            str(body.get("team_id", ""))
            + ":"
            + str(body.get("user_id", body.get("id")))
        )

    def verify(self, provider: str, token: str) -> tuple[str, dict[str, str]]:
        return self.verify_identity(provider, token), self.protect(token)

    def verify_destination(self, integration: dict, target: str) -> None:
        bound_target = integration["encrypted_credentials"].get("dm_target")
        require(
            bound_target is None or bound_target == target, "SOURCE_ACCESS_FAILED", 422
        )
        provider = integration["provider"]
        token = self.token(integration)
        self.verify_destination_token(provider, token, target)

    def verify_destination_token(self, provider: str, token: str, target: str) -> None:
        if provider == "slack":
            require(
                bool(re.fullmatch(r"[CGD][A-Z0-9]{2,40}", target)),
                "VALIDATION_ERROR",
                422,
            )
            ch = self.request(
                provider, token, "GET", "conversations.info", params={"channel": target}
            )["channel"]
            require(
                not ch.get("is_archived")
                and (
                    ch.get("is_im")
                    or ch.get("is_mpim")
                    or (ch.get("is_private") and ch.get("is_member"))
                ),
                "SOURCE_ACCESS_FAILED",
                422,
            )
        else:
            require(
                bool(re.fullmatch(r"[0-9]{15,22}", target)), "VALIDATION_ERROR", 422
            )
            ch = self.request(provider, token, "GET", f"channels/{target}")
            # Guild 채널의 유효 권한 계산은 검증 전 활성화하지 않는다. DM만 허용.
            require(ch.get("type") == 1, "SOURCE_ACCESS_FAILED", 422)

    def send(self, integration: dict, target: str, text: str) -> str:
        self.verify_destination(integration, target)
        provider = integration["provider"]
        token = self.token(integration)
        image = public_mascot(self.config.public_mascot_url)
        if provider == "slack":
            payload = {
                "channel": target,
                "text": text,
                "unfurl_links": False,
                "unfurl_media": False,
            }
            if image:
                payload["blocks"] = [
                    {"type": "section", "text": {"type": "plain_text", "text": text}},
                    {"type": "image", "image_url": image, "alt_text": "해줘 알림"},
                ]
            r = self.request(
                provider, token, "POST", "chat.postMessage", send=True, json=payload
            )
            return self.message_reference(r, "ts")
        payload = {"content": text, "allowed_mentions": {"parse": []}}
        if image:
            payload["embeds"] = [{"image": {"url": image}}]
        r = self.request(
            provider,
            token,
            "POST",
            f"channels/{target}/messages",
            send=True,
            json=payload,
        )
        return self.message_reference(r, "id")

    @staticmethod
    def message_reference(response: dict, key: str) -> str:
        reference = response.get(key)
        if not isinstance(reference, str) or not reference:
            raise AppError(
                "RESULT_UNKNOWN", 409, external_result="unknown", owner="backend"
            )
        return reference

    def revoke(self, provider: str, protected: dict) -> str:
        # A Discord bot credential is not a user OAuth grant. Resetting it
        # would affect other installations; local disconnect is the boundary.
        if provider != "slack":
            return "not_supported"
        import httpx2

        token = self.token({"encrypted_credentials": protected})
        try:
            response = httpx2.request(
                "POST",
                "https://slack.com/api/auth.revoke",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
        except Exception:
            raise AppError("INTEGRATION_UNAVAILABLE", 503, retryable=True) from None
        if response.status_code == 429:
            raise rate_limit_error(response.headers)
        if response.status_code >= 500:
            raise AppError("INTEGRATION_UNAVAILABLE", 503, retryable=True)
        body = response.json()
        if response.status_code == 200 and (
            (body.get("ok") and body.get("revoked"))
            or body.get("error") in {"token_revoked", "invalid_auth"}
        ):
            return "revoked"
        raise AppError("SOURCE_ACCESS_FAILED", 422)
