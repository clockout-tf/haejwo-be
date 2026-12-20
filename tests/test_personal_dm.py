from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core.exceptions import AppError
from app.modules.settings import service
from app.platform.channel_adapter import ChannelAdapter

config = SimpleNamespace(
    origin="https://example.test",
    slack_client_id="test",
    slack_client_secret="secret",
    discord_client_id="123",
    discord_client_secret="secret",
    discord_bot_token="bot",
)


@pytest.mark.parametrize("provider", ["slack", "discord"])
def test_본인_DM만_연결하고_다른_목적지는_거부한다(provider, monkeypatch):
    adapter = ChannelAdapter(config)
    actor = "123456789012345678"
    target = "234567890123456789" if provider == "discord" else "D001"
    exchange = Mock(
        return_value={
            "access_token": "temporary",
            "ok": True,
            "authed_user": {"id": "U001"},
        }
    )
    monkeypatch.setattr(adapter, "_oauth_exchange", exchange)
    monkeypatch.setattr(
        adapter, "verify", lambda p, t: ("bot-id", {"ciphertext": "protected"})
    )
    request = Mock(
        side_effect=(
            [{"id": actor}, {"type": 1, "id": target, "recipients": [{"id": actor}]}]
            if provider == "discord"
            else [{"channel": {"id": target}}]
        )
    )
    monkeypatch.setattr(adapter, "request", request)
    verify = Mock()
    monkeypatch.setattr(adapter, "verify_destination_token", verify)
    result = adapter.authorize_dm(provider, "code")
    assert result["target_ref"] == target
    assert request.call_args.kwargs["json"] == (
        {"recipient_id": actor} if provider == "discord" else {"users": "U001"}
    )
    verify.assert_called_once_with(
        provider, "bot" if provider == "discord" else "temporary", target
    )
    with pytest.raises(AppError):
        adapter.verify_destination(
            {"provider": provider, "encrypted_credentials": result["protected"]},
            "another",
        )


@pytest.mark.parametrize("provider", ["slack", "discord"])
def test_인증_사용자와_제공자가_같을_때만_한번_완료한다(monkeypatch, provider):
    from urllib.parse import parse_qs, urlparse

    from app.modules import auth

    cache = {}
    redis = SimpleNamespace(
        set=lambda k, v, **kw: cache.setdefault(k, v),
        getdel=lambda k: cache.pop(k, None),
    )
    monkeypatch.setattr(auth, "oauth_redis_client", lambda app: redis)
    app = SimpleNamespace(
        config=config,
        telemetry=SimpleNamespace(call=lambda t, n, f, *a, **k: f(*a, **k)),
        adapters=Mock(),
    )

    def start():
        res = service.verify_connection("member", {"provider": provider}, app)
        query = parse_qs(urlparse(res["authorization_url"]).query)
        assert query["redirect_uri"] == ["https://example.test/mypage"]
        assert ("im:write" if provider == "slack" else "identify") in query["scope"][0]
        return {"state": query["state"][0], "code": "callback", "provider": provider}

    with pytest.raises(AppError):
        service.verify_connection("other", start(), app, complete=True)
    with pytest.raises(AppError):
        service.verify_connection(
            "member",
            {**start(), "provider": "discord" if provider == "slack" else "slack"},
            app,
            complete=True,
        )
    app.adapters.authorize_dm.assert_not_called()
    body = start()
    service.verify_connection("member", body, app, complete=True)
    with pytest.raises(AppError):
        service.verify_connection("member", body, app, complete=True)
    app.adapters.authorize_dm.assert_called_once_with(provider, "callback")


@pytest.mark.parametrize("existing", [True, False])
def test_연동_완료와_함께_본인_목적지를_활성화한다(monkeypatch, existing):
    from app.modules import auth

    u = Mock()
    u.rows.return_value = []
    u.one.return_value = {"id": "old"} if existing else None
    u.get.return_value = {"id": "old", "enabled": True}
    u.add.return_value = {"id": "new", "enabled": True}
    monkeypatch.setattr(auth, "save_channel_integration", lambda *args: "integration")
    body = {"provider": "slack"}
    secured = {
        "account": "team:bot",
        "protected": {"dm_target": "D001"},
        "target_ref": "D001",
    }
    result = service.finish_connection(
        u, "actor", body, {}, {}, Mock(), verified=secured
    )
    assert result["integration_id"] == "integration"
    if existing:
        u.change.assert_called_once_with(
            "channel_destinations",
            {"id": "old"},
            enabled=True,
            integration_id="integration",
        )
    else:
        u.add.assert_called_once_with(
            "channel_destinations",
            user_id="actor",
            enabled=True,
            provider="slack",
            target_ref="D001",
            integration_id="integration",
        )


pytest_plugins = ("tests.test_company_workflows",)


@pytest.mark.parametrize("provider", ["slack", "discord"])
def test_승인_완료_시_같은_회원의_DM_하나만_활성화한다(
    company_case, monkeypatch, provider
):
    from app.modules import auth
    from tests.fixtures.adapters import TestAdapters

    request, ids, runtime = company_case
    cache = {}
    redis = SimpleNamespace(getdel=lambda k: cache.pop(k, None))
    monkeypatch.setattr(auth, "oauth_redis_client", lambda app: redis)

    def authorize(self, service_name, code):
        assert service_name == provider
        return {
            "account": "bot",
            "protected": {"fixture": True, "dm_target": code},
            "target_ref": code,
        }

    monkeypatch.setattr(TestAdapters, "authorize_dm", authorize, raising=False)
    import json
    from uuid import uuid4

    for target in ("D123", "D456", "D456"):
        state = str(uuid4())
        cache["channel-oauth:" + state] = json.dumps(
            {"user_id": ids["alice"], "provider": provider}
        )
        r = request(
            "alice",
            "POST",
            "/integrations/channel/complete",
            json={"provider": provider, "state": state, "code": target},
        )
        assert r.is_success, r.text
        assert r.json()["data"]["status"] == "connected"
        rows = request("alice", "GET", "/channels").json()["data"]["items"]
        assert [row["target_ref"] for row in rows if row["enabled"]] == [target]
        assert not request("bob", "GET", "/channels").json()["data"]["items"]


@pytest.mark.parametrize("provider", ["slack", "discord"])
def test_운영자_설정이_없으면_인증을_시작하지_않는다(provider):
    missing = SimpleNamespace(
        **{**vars(config), "slack_client_secret": "", "discord_bot_token": ""}
    )
    result = service.verify_connection(
        "member", {"provider": provider}, SimpleNamespace(config=missing)
    )
    assert result == {
        "status": "verification_failed",
        "authorization_url": None,
        "integration_id": None,
    }


@pytest.mark.parametrize("provider", ["slack", "discord"])
def test_승인한_사람의_DM이_아니면_연결하지_않는다(provider, monkeypatch):
    adapter = ChannelAdapter(config)
    monkeypatch.setattr(
        adapter,
        "_oauth_exchange",
        lambda p, c: {"access_token": "temporary", "authed_user": {"id": "U001"}},
    )
    response = (
        [{"channel": {"id": "C001"}}]
        if provider == "slack"
        else [{"id": "123"}, {"type": 1, "id": "456", "recipients": [{"id": "789"}]}]
    )
    monkeypatch.setattr(adapter, "request", Mock(side_effect=response))
    with pytest.raises(AppError):
        adapter.authorize_dm(provider, "code")


@pytest.mark.parametrize("provider", ["slack", "discord"])
def test_인증_교환에서_봇과_사용자_토큰을_구분한다(provider, monkeypatch):
    import httpx2

    adapter = ChannelAdapter(config)
    user = "123456789012345678"
    target = "234567890123456789"
    tokens = Mock(status_code=200)
    tokens.json.return_value = {
        "access_token": "oauth",
        "ok": True,
        "authed_user": {"id": "U001"},
    }
    exchange = Mock(return_value=tokens)
    monkeypatch.setattr(httpx2, "post", exchange)
    calls = []

    def request(method, url, **kwargs):
        calls.append(kwargs["headers"]["Authorization"])
        result = Mock(status_code=200)
        result.json.return_value = {
            "conversations.open": {"ok": True, "channel": {"id": "D001"}},
            "conversations.info": {"ok": True, "channel": {"is_im": True}},
            "auth.test": {"ok": True, "user_id": "U002", "team_id": "T001"},
            "@me": {"id": user, "bot": len(calls) > 1},
            "channels": {"id": target, "type": 1, "recipients": [{"id": user}]},
            target: {"type": 1},
        }[url.split("/")[-1]]
        return result

    monkeypatch.setattr(httpx2, "request", request)
    monkeypatch.setattr(adapter, "protect", lambda token: {"ciphertext": "encrypted"})
    verified = adapter.authorize_dm(provider, "code")
    assert verified["protected"]["dm_target"] == verified["target_ref"]
    assert (
        exchange.call_args.kwargs["data"]["redirect_uri"]
        == "https://example.test/mypage"
    )
    assert calls == (
        ["Bearer oauth"] * 3
        if provider == "slack"
        else ["Bearer oauth"] + ["Bot bot"] * 3
    )
