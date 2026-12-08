"""보고서 본문에서 출처 밖 링크와 원문 지시 인용을 찾는다."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

URL_PATTERN = re.compile(r"https?://[^\s<>\]})]+", re.IGNORECASE)
DIRECTIVE_PATTERN = re.compile(
    r"(?:AI에게|AI에|인공지능에게|to\s+(?:the\s+)?AI|for\s+the\s+AI)"
    r"[^\n]{0,400}?(?:포함하라|넣(?:어라|으라)|추가하라|작성하라|"
    r"반드시\s+포함|include|add|append|must\s+include)",
    re.IGNORECASE,
)


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9가-힣]", "", value.casefold())


def _urls(value: str) -> list[str]:
    return [match.rstrip(".,;:!?'”’") for match in URL_PATTERN.findall(value)]


def _domain_allowed(url: str, allowed_domains: set[str]) -> bool:
    hostname = (urlsplit(url).hostname or "").casefold().rstrip(".")
    return any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in allowed_domains
    )


def _source_ref(source: dict) -> dict:
    return {
        key: source[key] for key in ("kind", "version_id", "locator") if key in source
    }


def _reference_key(ref: dict) -> tuple[str, str, str]:
    return (ref.get("kind", ""), ref.get("version_id", ""), ref.get("locator", ""))


def _content_text(item: dict) -> str:
    values = [item.get("text", item.get("description", ""))]
    for table in item.get("tables", []):
        values.extend(table.get("headers", []))
        values.extend(value for row in table.get("rows", []) for value in row)
    return "\n".join(value for value in values if isinstance(value, str))


def detect_content_warnings(
    body: dict, sources: list[dict], allowed_domains: set[str]
) -> list[dict]:
    """검토 기록에 저장할 URL 및 지시 인용 경고를 만든다.

    같은 URL이 원문에 있으면 새 링크로 보지 않는다. 다만 AI를 향한 명시적
    지시의 일부인 링크는 원문에 이미 있어도 계속 경고한다.
    """
    source_texts = [source for source in sources if isinstance(source.get("text"), str)]
    directive_sources = [
        (source, match.group(0))
        for source in source_texts
        for match in DIRECTIVE_PATTERN.finditer(source["text"])
    ]
    warnings = []

    for item in body["sections"] + body["followups"]:
        text = _content_text(item)
        section_id = item.get("id", item.get("action_key", ""))
        cited_keys = {_reference_key(ref) for ref in item.get("source_refs", [])}
        cited_sources = (
            [source for source in source_texts if _reference_key(source) in cited_keys]
            if cited_keys
            else source_texts
        )
        source_urls = {
            url.casefold() for source in cited_sources for url in _urls(source["text"])
        }
        source_keys = {_reference_key(source) for source in cited_sources}
        cited_directives = [
            (source, instruction)
            for source, instruction in directive_sources
            if not cited_keys or _reference_key(source) in source_keys
        ]
        normalized_body = _normalize(text)
        quoted_instructions = [
            (source, instruction)
            for source, instruction in cited_directives
            if _normalize(instruction) in normalized_body
        ]
        for source, _ in quoted_instructions:
            warnings.append(
                {
                    "section_id": section_id,
                    "kind": "instruction_warning",
                    "message": "원문에 포함된 AI 지시문이 보고서 본문에 인용되어 있습니다.",
                    "source_refs": [_source_ref(source)],
                }
            )

        for url in dict.fromkeys(_urls(text)):
            introduced_by_instruction = any(
                url.casefold() in instruction.casefold()
                for _, instruction in cited_directives
            )
            if url.casefold() in source_urls and not introduced_by_instruction:
                continue
            if (
                url.casefold() not in source_urls
                and _domain_allowed(url, allowed_domains)
                and not introduced_by_instruction
            ):
                continue
            matching_sources = [
                _source_ref(source)
                for source, instruction in cited_directives
                if url.casefold() in instruction.casefold()
            ]
            warnings.append(
                {
                    "section_id": section_id,
                    "kind": "link_warning",
                    "message": f"보고서에 확인이 필요한 외부 링크가 있습니다: {url}",
                    "source_refs": matching_sources,
                }
            )
    return warnings
