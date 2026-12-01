"""실제 메시지 전송 없이 제공자 인증과 수신 대상을 검사한다."""

from typing import Any

import pytest

from app.core.channel_adapter import ChannelAdapter
from app.core.config import Config
from app.core.exceptions import AppError
from scripts.probe_channels import probe_channel


class Provider(ChannelAdapter):
    def __init__(self, result: dict[str, dict[str, Any]]) -> None:
        super().__init__(Config(_env_file=None, _secrets_dir=None))
        self.result = result
        self.calls: list[tuple[str, str, str]] = []

    def request(
        self,
        provider: str,
        token: str,
        method: str,
        path: str,
        *,
        send: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append((provider, method, path))
        return self.result[path]


def test_슬랙_봇과_비공개_채널을_메시지_없이_검사한다():
    adapter = Provider(
        {
            "auth.test": {"user_id": "synthetic-user"},
            "conversations.info": {"channel": {"is_private": True, "is_member": True}},
        }
    )
    assert probe_channel(adapter, "slack", "synthetic-token", "C123") is True
    assert adapter.calls == [
        ("slack", "POST", "auth.test"),
        ("slack", "GET", "conversations.info"),
    ]


def test_슬랙_공개_채널은_현재_정책에서_거부된다():
    adapter = Provider(
        {
            "auth.test": {"user_id": "synthetic-user"},
            "conversations.info": {"channel": {"is_private": False, "is_member": True}},
        }
    )
    assert probe_channel(adapter, "slack", "synthetic-token", "C123") is False


def test_디스코드_봇과_일대일_DM만_허용한다():
    target = "123456789012345"
    adapter = Provider(
        {
            "users/@me": {"id": "synthetic-bot", "bot": True},
            f"channels/{target}": {"type": 1},
        }
    )
    assert probe_channel(adapter, "discord", "synthetic-token", target) is True
    assert adapter.calls == [
        ("discord", "GET", "users/@me"),
        ("discord", "GET", f"channels/{target}"),
    ]
    adapter.result[f"channels/{target}"] = {"type": 0}
    assert probe_channel(adapter, "discord", "synthetic-token", target) is False


@pytest.mark.parametrize(
    ("provider", "target", "identity"),
    [
        ("slack", "C123", {"user_id": "synthetic-user"}),
        ("discord", "123456789012345", {"id": "synthetic", "bot": True}),
    ],
)
def test_직접_검사는_제품의_목적지_검증_결과를_따른다(
    monkeypatch, provider, target, identity
):
    adapter = ChannelAdapter(Config(_env_file=None, _secrets_dir=None))

    def request(_provider, _token, _method, path, **_kwargs):
        if path == "conversations.info":
            return {"channel": {"is_private": True, "is_member": True}}
        if path.startswith("channels/"):
            return {"type": 1}
        return identity

    monkeypatch.setattr(adapter, "request", request)

    def deny(actual_provider, actual_token, actual_target):
        assert (actual_provider, actual_token, actual_target) == (
            provider,
            "synthetic-token",
            target,
        )
        raise AppError("SOURCE_ACCESS_FAILED", 422)

    monkeypatch.setattr(adapter, "verify_destination_token", deny, raising=False)
    assert probe_channel(adapter, provider, "synthetic-token", target) is False
