"""보고서 블록에서 보호가 필요한 값을 찾는다(VUL-01, haejwo-be#243).

탐지는 세 층으로 나눈다. 정규식은 후보만 찾고, 검증식과 주변 문맥 점수로
확신도를 정한다. 결과에는 원본 값과 앞뒤 문맥을 넣지 않는다.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

RULE_VERSION = "vul01-r1"
MAX_SCAN_CHARS = 100_000

HIGH = "high"
OTHER = "other"
BLOCK = "block"
MASK = "mask"
WARN = "warn"

# 점수가 CONFIDENT_SCORE 이상이면 등급대로 처리하고, 그보다 낮지만 0보다 크면
# 통과시키지 않고 검토자 경고로 넘긴다.
CONFIDENT_SCORE = 3
CONTEXT_BONUS = 2
CONTEXT_PENALTY = 3
LEFT_CONTEXT_CHARS = 15
RIGHT_CONTEXT_CHARS = 8

SEVERITY = {
    "resident_id": HIGH,
    "foreigner_id": HIGH,
    "passport": HIGH,
    "driver_license": HIGH,
    "card_number": HIGH,
    "account_number": HIGH,
    "password": HIGH,
    "api_key": HIGH,
    "scan_limit": HIGH,
    "phone": OTHER,
    "email": OTHER,
    "address_detail": OTHER,
}
MASK_LABELS = {
    "phone": "[전화번호]",
    "email": "[이메일]",
    "address_detail": "[상세 주소]",
}

_SEP = r"[ \t\-.]"
DIGIT_RUN = re.compile(rf"(?<![0-9A-Za-z])\d(?:{_SEP}{{0,3}}\d){{9,18}}(?![0-9A-Za-z])")
MOBILE = re.compile(rf"(?<![0-9])01[016789]{_SEP}?\d{{3,4}}{_SEP}?\d{{4}}(?![0-9])")
LANDLINE = re.compile(
    rf"(?<![0-9])0(?:2|[3-6][1-5]|70){_SEP}?\d{{3,4}}{_SEP}?\d{{4}}(?![0-9])"
)
EMAIL = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+"
)
ADDRESS = re.compile(
    r"[가-힣0-9]{1,20}(?:로|길) ?\d{1,5}(?:-\d{1,5})?"
    r"(?: ?,? ?[0-9A-Za-z]{1,5}동)? ?,? ?\d{1,5}호"
)
ACCOUNT = re.compile(r"(?<![0-9])\d{2,6}-\d{2,6}-\d{2,8}(?:-\d{1,3})?(?![0-9])")
PLAIN_ACCOUNT = re.compile(r"(?<![0-9])\d{10,14}(?![0-9])")
PASSPORT = re.compile(
    r"(?<![0-9A-Za-z])[MSRODG](?:\d{8}|\d{3}[A-Z]\d{4})(?![0-9A-Za-z])"
)
DRIVER_LICENSE = re.compile(
    r"(?<![0-9])(?:1[1-9]|2[0-8])-?\d{2}-?\d{6}-?\d{2}(?![0-9])"
)
PASSWORD = re.compile(
    r"(?:비밀번호|패스워드|비번|암호|(?<![A-Za-z])(?:password|passwd|pwd|pw))"
    r" ?(?:[:=]|은|는)? ?([^\s,;]{4,64})",
    re.IGNORECASE,
)
API_KEY_PREFIXED = re.compile(
    r"sk-[A-Za-z0-9_-]{20,200}"
    r"|A(?:KIA|SIA)[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{36,200}"
    r"|github_pat_[A-Za-z0-9_]{20,200}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,200}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|eyJ[A-Za-z0-9_-]{10,500}\.[A-Za-z0-9_-]{10,500}\.[A-Za-z0-9_-]{10,500}"
    r"|-----BEGIN [A-Z ]{0,20}PRIVATE KEY-----"
)
API_KEY_LABELED = re.compile(
    r"(?:api ?[_-]?key|api ?키|access ?key|액세스 ?키|인증 ?키|client ?secret"
    r"|secret|시크릿|token|토큰) ?(?:[:=]|은|는)? ?([A-Za-z0-9_\-+/=.]{20,200})",
    re.IGNORECASE,
)

POSITIVE_CONTEXT = {
    "resident_id": ("주민", "등록번호", "생년", "rrn"),
    "foreigner_id": ("외국인", "등록번호", "주민"),
    "card_number": ("카드", "card", "신용", "체크", "결제", "amex", "visa", "jcb"),
    "account_number": (
        "계좌",
        "은행",
        "입금",
        "송금",
        "출금",
        "예금",
        "account",
        "국민",
        "신한",
        "우리",
        "하나",
        "농협",
        "기업",
        "카카오뱅크",
        "토스뱅크",
        "케이뱅크",
        "새마을",
        "우체국",
        "수협",
        "신협",
    ),
    "passport": ("여권", "passport"),
    "driver_license": ("운전", "면허"),
}
NEGATIVE_CONTEXT = (
    "사번",
    "직원번호",
    "사원번호",
    "주문번호",
    "송장",
    "운송장",
    "금액",
    "합계",
    "매출",
    "전표",
    "문서번호",
    "관리번호",
    "일련번호",
    "isbn",
)
ACCOUNT_WORDS = POSITIVE_CONTEXT["account_number"]
AMOUNT_AFTER = re.compile(r"^ ?(?:만|억|천|백)? ?(?:원|개|명|건|주|회)")
REDACTED_VALUE = re.compile(r"^[*xX•●]+$")
ASCII_ALNUM = re.compile(r"[A-Za-z0-9]")
RRN_WEIGHTS = (2, 3, 4, 5, 6, 7, 8, 9, 2, 3, 4, 5)
RRN_DIGITS = 13
CARD_MIN_DIGITS = 13
ACCOUNT_MIN_DIGITS = 10
ACCOUNT_MAX_DIGITS = 14


@dataclass(frozen=True)
class _Candidate:
    start: int
    end: int
    kind: str
    score: int


def scan_blocks(blocks: Iterable[tuple[str, str]]) -> list[dict]:
    """블록별 탐지 결과를 원본 값 없이 돌려준다.

    Args:
        blocks: (블록 id, 텍스트) 목록.

    Returns:
        블록·종류·처리별로 건수를 합친 결과. 각 항목은 block_id, kind,
        severity, action, count, rule_version 만 담는다.
    """
    findings = []
    for block_id, text in blocks:
        if len(text) > MAX_SCAN_CHARS:
            # 검사하지 못한 블록은 통과시키지 않는다(fail-closed).
            counts = Counter({("scan_limit", BLOCK): 1})
        else:
            counts = Counter(
                (candidate.kind, _action(candidate))
                for candidate in _select(_candidates(_normalize(text)[0]))
            )
        findings.extend(
            {
                "block_id": block_id,
                "kind": kind,
                "severity": SEVERITY[kind],
                "action": action,
                "count": count,
                "rule_version": RULE_VERSION,
            }
            for (kind, action), count in sorted(counts.items())
        )
    return findings


def mask_text(text: str) -> str:
    """마스킹 대상만 종류 이름으로 바꾼다. 원본 매핑은 남기지 않는다."""
    if len(text) > MAX_SCAN_CHARS:
        raise ValueError("검사 상한을 넘는 텍스트는 마스킹하지 않습니다.")
    normalized, origins = _normalize(text)
    spans = [
        (origins[candidate.start], origins[candidate.end - 1] + 1, candidate.kind)
        for candidate in _select(_candidates(normalized))
        if _action(candidate) == MASK
    ]
    for start, end, kind in sorted(spans, reverse=True):
        text = text[:start] + MASK_LABELS[kind] + text[end:]
    return text


def _normalize(text: str) -> tuple[str, list[int]]:
    """전각 문자를 바꾸고 보이지 않는 문자를 빼며, 원래 위치를 함께 기록한다."""
    chars: list[str] = []
    origins: list[int] = []
    for index, char in enumerate(text):
        if unicodedata.category(char) == "Cf":
            continue
        for normalized in unicodedata.normalize("NFKC", char):
            chars.append(normalized)
            origins.append(index)
    return "".join(chars), origins


def _action(candidate: _Candidate) -> str:
    if candidate.score < CONFIDENT_SCORE:
        return WARN
    return BLOCK if SEVERITY[candidate.kind] == HIGH else MASK


def _select(candidates: list[_Candidate]) -> list[_Candidate]:
    """겹치는 후보 중 점수가 높고 등급이 높은 것만 남긴다."""
    kept: list[_Candidate] = []
    ranked = sorted(
        (candidate for candidate in candidates if candidate.score > 0),
        key=lambda c: (-c.score, SEVERITY[c.kind] != HIGH, c.start - c.end),
    )
    for candidate in ranked:
        if all(
            candidate.end <= other.start or other.end <= candidate.start
            for other in kept
        ):
            kept.append(candidate)
    return sorted(kept, key=lambda c: c.start)


def _candidates(text: str) -> list[_Candidate]:
    lowered = text.lower()
    found: list[_Candidate] = []

    def context_score(kind: str, start: int, end: int) -> int:
        left = lowered[max(0, start - LEFT_CONTEXT_CHARS) : start]
        right = lowered[end : end + RIGHT_CONTEXT_CHARS]
        score = 0
        if any(word in left for word in POSITIVE_CONTEXT.get(kind, ())):
            score += CONTEXT_BONUS
        if any(word in left for word in NEGATIVE_CONTEXT) or AMOUNT_AFTER.match(right):
            score -= CONTEXT_PENALTY
        if kind != "account_number" and any(word in left for word in ACCOUNT_WORDS):
            score -= CONTEXT_PENALTY
        return score

    phone_spans = []
    for pattern in (MOBILE, LANDLINE):
        for match in pattern.finditer(text):
            phone_spans.append(match.span())
            found.append(_Candidate(*match.span(), "phone", CONFIDENT_SCORE))
    for match in EMAIL.finditer(text):
        found.append(_Candidate(*match.span(), "email", CONFIDENT_SCORE))
    for match in ADDRESS.finditer(text):
        found.append(_Candidate(*match.span(), "address_detail", CONFIDENT_SCORE))

    for match in DIGIT_RUN.finditer(text):
        start, end = match.span()
        digits = re.sub(r"\D", "", match.group())
        kind, score = _classify_digits(digits, match.group())
        if kind:
            found.append(
                _Candidate(start, end, kind, score + context_score(kind, start, end))
            )

    for pattern, base in ((ACCOUNT, 1), (PLAIN_ACCOUNT, 0)):
        for match in pattern.finditer(text):
            start, end = match.span()
            digits = re.sub(r"\D", "", match.group())
            if not ACCOUNT_MIN_DIGITS <= len(digits) <= ACCOUNT_MAX_DIGITS:
                continue
            if (start, end) in phone_spans:
                continue
            score = context_score("account_number", start, end)
            if score > 0:
                found.append(_Candidate(start, end, "account_number", base + score))

    for match in PASSPORT.finditer(text):
        start, end = match.span()
        found.append(
            _Candidate(
                start, end, "passport", 1 + context_score("passport", start, end)
            )
        )
    for match in DRIVER_LICENSE.finditer(text):
        start, end = match.span()
        base = 2 if match.group().count("-") == 3 else 0
        score = base + context_score("driver_license", start, end)
        found.append(_Candidate(start, end, "driver_license", score))

    for match in PASSWORD.finditer(text):
        value = match.group(1)
        if ASCII_ALNUM.search(value) and not REDACTED_VALUE.match(value):
            found.append(_Candidate(*match.span(1), "password", CONFIDENT_SCORE))
    for match in API_KEY_PREFIXED.finditer(text):
        found.append(_Candidate(*match.span(), "api_key", CONFIDENT_SCORE))
    for match in API_KEY_LABELED.finditer(text):
        value = match.group(1)
        if re.search(r"[A-Za-z]", value) and re.search(r"\d", value):
            found.append(_Candidate(*match.span(1), "api_key", CONFIDENT_SCORE))
    return found


def _classify_digits(digits: str, raw: str) -> tuple[str | None, int]:
    """숫자 묶음을 주민·외국인등록번호 또는 카드번호 후보로 나눈다."""
    if len(digits) == RRN_DIGITS and _is_resident_shape(digits):
        kind = "foreigner_id" if digits[6] in "5678" else "resident_id"
        score = 2
        if _resident_checksum(digits):
            score += 1
        if re.fullmatch(r"\d{6}[ \-.]{1,2}\d{7}", raw.replace(" - ", "-")):
            score += 1
        return kind, score
    if len(digits) >= CARD_MIN_DIGITS and _luhn(digits):
        return "card_number", CONFIDENT_SCORE
    if len(digits) >= CARD_MIN_DIGITS:
        return "card_number", 0
    return None, 0


def _is_resident_shape(digits: str) -> bool:
    month, day = int(digits[2:4]), int(digits[4:6])
    return 1 <= month <= 12 and 1 <= day <= 31 and digits[6] in "12345678"


def _resident_checksum(digits: str) -> bool:
    total = sum(int(d) * w for d, w in zip(digits, RRN_WEIGHTS, strict=False))
    return (11 - total % 11) % 10 == int(digits[12])


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0
