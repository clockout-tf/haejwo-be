"""AWS나 메시지 발송 없이 Slack·Discord 연결 설정을 확인한다."""

from pathlib import Path

from app.core.config import Config
from app.core.exceptions import AppError
from app.platform.channel_adapter import ChannelAdapter


def probe_channel(
    adapter: ChannelAdapter, provider: str, token: str, target: str
) -> bool:
    """실제 채널 연결과 동일한 인증·목적지 규칙을 확인한다."""
    try:
        adapter.verify_identity(provider, token)
        adapter.verify_destination_token(provider, token, target)
    except AppError:
        return False
    return True


def main() -> int:
    directory = Path("/run/secrets")
    adapter = ChannelAdapter(Config(_env_file=None, _secrets_dir=None))
    success = True
    for provider in ("slack", "discord"):
        try:
            token = (directory / f"{provider}_bot_token").read_text().strip()
            target = (directory / f"{provider}_target_id").read_text().strip()
            verified = probe_channel(adapter, provider, token, target)
        except Exception:
            # 제공자 응답과 예외에 토큰 또는 대상 식별자가 포함될 수 있다.
            verified = False
        print(
            f"{provider.capitalize()} 인증·대상 검사: {'통과' if verified else '실패'}"
        )
        success &= verified
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
