"""AWS나 메시지 발송 없이 Slack·Discord 연결 설정을 확인한다."""

import re
from pathlib import Path

from app.core.channel_adapter import ChannelAdapter
from app.core.config import Config


def probe_slack(adapter: ChannelAdapter, token: str, target: str) -> bool:
    """Slack 봇 인증과 허용된 비공개 목적지의 접근을 확인한다."""
    if not token or not re.fullmatch(r"[CGD][A-Z0-9]{2,40}", target):
        return False
    identity = adapter.request("slack", token, "POST", "auth.test")
    if not identity.get("user_id"):
        return False
    channel = adapter.request(
        "slack", token, "GET", "conversations.info", params={"channel": target}
    )["channel"]
    return bool(
        not channel.get("is_archived")
        and (
            channel.get("is_im")
            or channel.get("is_mpim")
            or (channel.get("is_private") and channel.get("is_member"))
        )
    )


def probe_discord(adapter: ChannelAdapter, token: str, target: str) -> bool:
    """Discord 봇 인증과 접근 가능한 1:1 DM을 확인한다."""
    if not token or not re.fullmatch(r"[0-9]{15,22}", target):
        return False
    identity = adapter.request("discord", token, "GET", "users/@me")
    if not identity.get("id") or identity.get("bot") is not True:
        return False
    channel = adapter.request("discord", token, "GET", f"channels/{target}")
    return channel.get("type") == 1


def main() -> int:
    directory = Path("/run/secrets")
    adapter = ChannelAdapter(Config(_env_file=None, _secrets_dir=None))
    success = True
    for provider, check in (("Slack", probe_slack), ("Discord", probe_discord)):
        try:
            prefix = provider.lower()
            token = (directory / f"{prefix}_bot_token").read_text().strip()
            target = (directory / f"{prefix}_target_id").read_text().strip()
            verified = check(adapter, token, target)
        except Exception:
            # 제공자 응답과 예외에 토큰 또는 대상 식별자가 포함될 수 있다.
            verified = False
        print(f"{provider} 인증·대상 검사: {'통과' if verified else '실패'}")
        success &= verified
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
