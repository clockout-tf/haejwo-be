"""Provider read time stays within the current worker attempt deadline."""

from types import SimpleNamespace

import pytest

from app.core import deadlines
from app.platform.openai_report import OpenAIReportAdapter


@pytest.mark.parametrize(("role", "maximum"), [("generation", 180), ("review", 90)])
@pytest.mark.parametrize("remaining_attempt", [None, 30])
@pytest.mark.parametrize("provider_status", ["completed", "incomplete"])
def test_ai_read_timeout_preserves_attempt_commit_headroom(
    monkeypatch, role, maximum, remaining_attempt, provider_status
):
    clients = []

    def client(**kwargs):
        clients.append(kwargs)
        return SimpleNamespace(
            responses=SimpleNamespace(
                create=lambda **_: SimpleNamespace(
                    output_text="{}",
                    status=provider_status,
                    usage=SimpleNamespace(input_tokens=1, output_tokens=1),
                    id="offline",
                )
            )
        )

    monkeypatch.setattr("openai.OpenAI", client)
    config = SimpleNamespace(
        generation_model="offline",
        review_model="offline",
        openai_api_key="offline-test",
        ai_context_limit=128000,
        review_ai_context_limit=128000,
        ai_input_price_microusd_per_million=1,
        ai_output_price_microusd_per_million=1,
        review_ai_input_price_microusd_per_million=1,
        review_ai_output_price_microusd_per_million=1,
    )
    token = deadlines.start(remaining_attempt) if remaining_attempt else None
    try:
        result = OpenAIReportAdapter(config)._call(
            "offline", {}, {}, "test", budget_role=role
        )
    finally:
        if token is not None:
            deadlines.reset(token)
    assert result.value == ({} if provider_status == "completed" else None)
    assert result.input_tokens == result.output_tokens == 1
    timeout = clients[0]["timeout"]
    assert timeout.connect <= 10
    assert clients[0]["max_retries"] == 0
    if remaining_attempt:
        assert 24 <= timeout.read <= remaining_attempt - 5
    else:
        assert timeout.read == maximum
