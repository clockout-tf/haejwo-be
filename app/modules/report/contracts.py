"""보고서 생성과 검수 결과의 공통 계약."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

JsonObject = dict[str, object]
Source = JsonObject


@dataclass(frozen=True)
class AIResponse:
    value: object
    input_tokens: int | None = None
    output_tokens: int | None = None
    provider_id: str | None = None


class ReportGenerator(Protocol):
    def generate(self, sources: list[Source], template: JsonObject) -> AIResponse: ...


class ReportInspector(Protocol):
    def check(self, body: JsonObject, sources: list[Source]) -> AIResponse: ...
