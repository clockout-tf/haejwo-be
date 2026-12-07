"""보고서 생성과 검수 결과의 공통 계약."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.core.generation_prompt import (
    CURRENT_GENERATION_PROMPT_VERSION,
    GenerationPromptVersion,
)

if TYPE_CHECKING:
    from app.core.ai_budget import AIConfig, PricingSnapshot

JsonObject = dict[str, object]
Source = JsonObject


@dataclass(frozen=True)
class AIResponse:
    value: object
    input_tokens: int | None = None
    output_tokens: int | None = None
    provider_id: str | None = None


class ReportGenerator(Protocol):
    def generate(
        self,
        sources: list[Source],
        template: JsonObject,
        *,
        prompt_version: GenerationPromptVersion = CURRENT_GENERATION_PROMPT_VERSION,
        on_request_started: Callable[[], None] | None = None,
    ) -> AIResponse: ...

    def estimate_generation(
        self,
        config: AIConfig,
        sources: list[Source],
        template: JsonObject,
        *,
        prompt_version: GenerationPromptVersion = CURRENT_GENERATION_PROMPT_VERSION,
    ) -> tuple[int, int, PricingSnapshot]: ...


class ReportInspector(Protocol):
    def check(
        self,
        body: JsonObject,
        sources: list[Source],
        *,
        on_request_started: Callable[[], None] | None = None,
    ) -> AIResponse: ...

    def estimate_review(
        self, config: AIConfig, body: JsonObject, sources: list[Source]
    ) -> tuple[int, int, PricingSnapshot]: ...
