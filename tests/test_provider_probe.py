"""실제 메시지 전송 없이 제공자 인증과 수신 대상을 검사한다."""

from scripts.probe_channels import probe_discord, probe_slack


class Provider:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def request(self, provider, credential, method, path, **kwargs):
        self.calls.append((provider, method, path))
        return self.result[path]


def test_슬랙_봇과_비공개_채널을_메시지_없이_검사한다():
    adapter = Provider(
        {
            "auth.test": {"user_id": "synthetic-user"},
            "conversations.info": {"channel": {"is_private": True, "is_member": True}},
        }
    )
    assert probe_slack(adapter, "synthetic-token", "C123") is True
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
    assert probe_slack(adapter, "synthetic-token", "C123") is False


def test_디스코드_봇과_일대일_DM만_허용한다():
    target = "123456789012345"
    adapter = Provider(
        {
            "users/@me": {"id": "synthetic-bot", "bot": True},
            f"channels/{target}": {"type": 1},
        }
    )
    assert probe_discord(adapter, "synthetic-token", target) is True
    assert adapter.calls == [
        ("discord", "GET", "users/@me"),
        ("discord", "GET", f"channels/{target}"),
    ]
    adapter.result[f"channels/{target}"] = {"type": 0}
    assert probe_discord(adapter, "synthetic-token", target) is False
