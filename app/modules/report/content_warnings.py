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
    urls = []
    for match in URL_PATTERN.findall(value):
        url = match.rstrip(".,;:!?'”’")
        # 한국어 문장에 붙은 조사는 URL의 일부가 아니다.
        url = re.sub(r"(?<=[A-Za-z0-9/_#?=&%-])[을를이가은는와과도에로]$", "", url)
        urls.append(url)
    return urls


def _url_key(url: str) -> tuple | None:
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError, UnicodeError:
        return None
    if not hostname:
        return None
    return (
        parts.scheme.casefold(),
        parts.username,
        parts.password,
        hostname.casefold(),
        port,
        parts.path,
        parts.query,
        parts.fragment,
    )


def _normalized_with_urls(value: str) -> str:
    parts = []
    position = 0
    for match in URL_PATTERN.finditer(value):
        raw_url = match.group(0)
        url = raw_url.rstrip(".,;:!?'”’")
        url = re.sub(r"(?<=[A-Za-z0-9/_#?=&%-])[을를이가은는와과도에로]$", "", url)
        if not url:
            continue
        end = match.start() + len(url)
        parts.append(_normalize(value[position : match.start()]))
        parts.append(f"\x00{_url_key(url) or ('invalid', url)!r}\x00")
        position = end
    parts.append(_normalize(value[position:]))
    return "".join(parts)


def _contains_url(text: str, expected: str) -> bool:
    expected_key = _url_key(expected)
    return expected_key is not None and any(
        _url_key(url) == expected_key for url in _urls(text)
    )


def _domain_allowed(url: str, allowed_domains: set[str]) -> bool:
    try:
        hostname = (urlsplit(url).hostname or "").casefold().rstrip(".")
    except ValueError, UnicodeError:
        return False
    return any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in allowed_domains
    )


def parse_allowed_domains(value: str) -> set[str]:
    return {
        domain.strip().casefold().lstrip(".").rstrip(".")
        for domain in value.split(",")
        if domain.strip()
    }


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

    항목이 인용한 원문에 URL이 있으면 새 링크로 보지 않는다. 다만 AI를 향한
    명시적 지시의 일부인 링크는 원문에 이미 있어도 계속 경고한다.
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
        cited_sources = [
            source for source in source_texts if _reference_key(source) in cited_keys
        ]
        source_urls = {
            key
            for source in cited_sources
            for url in _urls(source["text"])
            if (key := _url_key(url)) is not None
        }
        source_keys = {_reference_key(source) for source in cited_sources}
        cited_directives = [
            (source, instruction)
            for source, instruction in directive_sources
            if _reference_key(source) in source_keys
        ]
        normalized_body = _normalized_with_urls(text)
        quoted_instructions = [
            (source, instruction)
            for source, instruction in directive_sources
            if _normalized_with_urls(instruction) in normalized_body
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
                _contains_url(instruction, url) for _, instruction in cited_directives
            )
            url_key = _url_key(url)
            source_match = url_key is not None and url_key in source_urls
            if source_match and not introduced_by_instruction:
                continue
            if (
                not source_match
                and _domain_allowed(url, allowed_domains)
                and not introduced_by_instruction
            ):
                continue
            matching_sources = [
                _source_ref(source)
                for source, instruction in cited_directives
                if _contains_url(instruction, url)
            ]
            warnings.append(
                {
                    "section_id": section_id,
                    "kind": "link_warning",
                    "message": f"보고서에 확인이 필요한 외부 링크가 있습니다: {url}",
                    "source_refs": matching_sources,
                }
            )
    from app.modules.report.sensitive_guard import warning_findings

    # sec#6: 민감정보 경고도 같은 통로로 검토 화면과 검수 기록에 실린다.
    warnings.extend(warning_findings(body))
    return warnings
