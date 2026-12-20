"""보고서 생성·검수·편집·복원·승인·전달 지점에서 민감정보 탐지를 적용한다(haejwo-be#243).

처리 기준은 haejwo-sec#6 결정을 따른다. 높은 등급은 SENSITIVE_DATA_BLOCKED(422)로
멈추고, 그 외 등급은 마스킹해 저장하며, 확신도 낮은 후보는 통과시키지 않고 검토 화면
경고(sensitive_warning)로 넘긴다. 탐지 자체가 실패하면 SENSITIVE_CHECK_UNAVAILABLE(503)로
멈춘다(fail-closed). 로그와 오류에는 종류·건수·블록 id·처리·규칙 버전·사건 분류만 남긴다.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from typing import Any

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.report import flow_body, flow_generation
from app.modules.report.sensitive_data import (
    BLOCK,
    MASK,
    MASK_LABELS,
    RULE_VERSION,
    WARN,
    mask_text,
    scan_blocks,
)

BLOCKED = "SENSITIVE_DATA_BLOCKED"
UNAVAILABLE = "SENSITIVE_CHECK_UNAVAILABLE"
LOG = logging.getLogger("haejwo")

KIND_LABELS = {
    "resident_id": "주민등록번호",
    "foreigner_id": "외국인등록번호",
    "passport": "여권번호",
    "driver_license": "운전면허번호",
    "card_number": "카드번호",
    "account_number": "계좌번호",
    "password": "비밀번호",
    "api_key": "API 키",
    "scan_limit": "검사 한도 초과",
    "phone": "전화번호",
    "email": "이메일",
    "address_detail": "상세 주소",
}

# 해시·식별자·출처 위치는 사람이 쓴 글이 아니라서 검사·마스킹하지 않는다.
_MACHINE_KEY = re.compile(r"(sha256|digest|(^|_)ids?|^refs|^locator)$")
_GENERATED_ROW_ID = re.compile(r"r_(?:[0-9a-f]{32}|[0-9a-f]{64})\Z")
_VALUE_HASH_KEYS = ("snapshot_sha256", "value_sha256")


def body_blocks(body: dict, *, provenance: bool = False) -> list[tuple[str, str]]:
    """검토 화면과 같은 블록 id 로 본문 글자를 모은다. facts 는 필드 id 로 묶는다."""
    view = flow_generation.review_view(body)
    blocks = []
    for item in view.get("sections", []) + view.get("followups", []):
        values = [
            item.get(key)
            for key in (
                "title",
                "text",
                "description",
                "deadline_candidate",
                "condition_candidate",
                "conditions",
            )
        ]
        for table in item.get("tables", []):
            values.extend(table.get("headers", []))
            values.extend(cell for row in table.get("rows", []) for cell in row)
        text = "\n".join(v for v in values if isinstance(v, str))
        blocks.append((item.get("id", item.get("action_key", "")), text))
    for field, item in (view.get("facts") or {}).items():
        blocks.append((field, "\n".join(_strings(item))))
    if provenance and flow_body.is_flow(body):
        for evidence_id, proof in body["data"]["provenance"].items():
            blocks.append((f"provenance:{evidence_id}", "\n".join(_strings(proof))))
    return blocks


def detect(blocks: list[tuple[str, str]], *, point: str) -> list[dict]:
    """탐지만 한다. 탐지 모듈이 실패하면 통과시키지 않는다(fail-closed)."""
    try:
        return scan_blocks(blocks)
    except Exception as exc:
        LOG.error(
            "sensitive_data point=%s outcome=detector_failure category=control_failure"
            " exception=%s rule_version=%s",
            point,
            type(exc).__name__,
            RULE_VERSION,
        )
        raise AppError(
            UNAVAILABLE,
            503,
            "민감정보 검사를 사용할 수 없어 작업을 보류했습니다.",
            owner="operator",
            retryable=False,
        ) from None


def scan(
    blocks: list[tuple[str, str]],
    *,
    point: str,
    attack: bool = False,
    stop: frozenset[str] = frozenset({BLOCK}),
) -> list[dict]:
    """탐지하고 기록한 뒤, stop 에 든 처리가 하나라도 있으면 멈춘다."""
    findings = detect(blocks, point=point)
    # sec#6: 기본은 실수 추정, 같은 원문에서 AI 지시문 경고가 함께 나오면 공격 시도 추정.
    category = "attack_suspected" if attack else "mistake_suspected"
    for f in findings:
        LOG.warning(
            "sensitive_data point=%s block_id=%s kind=%s count=%d action=%s"
            " category=%s rule_version=%s",
            point,
            f["block_id"],
            f["kind"],
            f["count"],
            f["action"],
            category,
            f["rule_version"],
        )
    stopped = sorted({f["kind"] for f in findings if f["action"] in stop})
    if stopped:
        kinds = ", ".join(KIND_LABELS[k] for k in stopped)
        raise AppError(
            BLOCKED,
            422,
            f"보호가 필요한 정보(종류: {kinds})가 있어 진행하지 않았습니다. 원문을 확인해 주세요.",
        )
    return findings


def has_directive(sources: Iterable[dict]) -> bool:
    """원문에 AI 지시문이 있는지 본다(instruction_warning 과 같은 기준)."""
    from app.modules.report.content_warnings import DIRECTIVE_PATTERN

    return any(
        isinstance(s.get("text"), str) and DIRECTIVE_PATTERN.search(s["text"])
        for s in sources
    )


def guard_sources(sources: list[dict], *, point: str) -> None:
    """외부 AI 로 보내기 전 원문 블록을 검사한다. 그 외 등급은 측정 전까지 원문 그대로 보낸다."""
    scan(
        [
            (f"source:{i}", s["text"])
            for i, s in enumerate(sources)
            if isinstance(s.get("text"), str)
        ],
        point=point,
        attack=has_directive(sources),
    )


def guard_body(
    body: dict, title: str, *, point: str, attack: bool = False
) -> tuple[dict, str]:
    """높은 등급이면 멈추고, 아니면 그 외 등급을 마스킹한 본문과 제목을 돌려준다."""
    scan(
        [("title", title), *body_blocks(body, provenance=True)],
        point=point,
        attack=attack,
    )
    return mask_body(body), mask_text(title)


def guard_draft(body: dict, draft_body: dict, title: str) -> tuple[dict, str]:
    """편집 임시 저장. 병합한 본문으로 검사하고, 임시본 모양 그대로 마스킹해 돌려준다.

    흐름형 임시본에는 facts·근거 기록이 없어 근거 id 를 다시 만들지 않는다(commit 때 guard_body 가 한다).
    """
    scan([("title", title), *body_blocks(body, provenance=True)], point="draft")
    if flow_body.is_flow(draft_body):
        masked = {
            **draft_body,
            "authored": _map(draft_body["authored"], mask_text),
            "followups": [_mask_item(f) for f in draft_body["followups"]],
        }
    else:
        masked = mask_body(draft_body)
    return masked, mask_text(title)


def guard_approval(revision: dict) -> None:
    """검사 전에 저장된 버전에 높은 등급 값이 남아 있으면 승인을 막는다.

    sec#6 에 없던 새 결정(2026-12-16): 열람은 경고로만 보여 주고 승인·전달은 차단한다.
    """
    scan(
        [("title", revision["title"]), *body_blocks(revision["body"], provenance=True)],
        point="approve",
    )


def warning_snapshot(revision: dict) -> dict:
    """현재 Revision의 WARN 종류·건수만 안전한 확인 요약으로 돌려준다."""
    findings = detect(
        [("title", revision["title"]), *body_blocks(revision["body"], provenance=True)],
        point="review_acknowledgement",
    )
    counts: dict[str, int] = {}
    for finding in findings:
        if finding["action"] == WARN:
            kind = finding["kind"]
            counts[kind] = counts.get(kind, 0) + finding["count"]
    summary = [{"kind": kind, "count": count} for kind, count in sorted(counts.items())]
    rule_version = findings[0]["rule_version"] if findings else RULE_VERSION
    return {
        "warning_summary": summary,
        "warning_set_digest": (
            digest({"warning_summary": summary, "rule_version": rule_version})
            if summary
            else None
        ),
        "rule_version": rule_version,
        "has_block": any(finding["action"] == BLOCK for finding in findings),
    }


def guard_delivery(revision: dict, *, point: str, allow_warning: bool = False) -> None:
    """차단·마스킹 보호를 유지하고 승인된 현재 WARN 확인만 허용한다."""
    stops = {BLOCK, MASK}
    if not allow_warning:
        stops.add(WARN)
    scan(
        [("title", revision["title"]), *body_blocks(revision["body"], provenance=True)],
        point=point,
        stop=frozenset(stops),
    )


def guard_findings(findings: list[dict], *, attack: bool) -> list[dict]:
    """AI 검수 결과의 메시지를 저장 전에 검사한다. 높은 등급이면 멈추고 그 외는 마스킹한다.

    message 가 문자열이 아닌 항목은 그대로 넘겨 이어지는 형식 검증이 VALIDATION_ERROR 를 내게 한다.
    """

    def text(f: Any) -> str | None:
        message = f.get("message") if isinstance(f, dict) else None
        return message if isinstance(message, str) else None

    scan(
        [
            (f"finding:{i}", message)
            for i, f in enumerate(findings)
            if (message := text(f)) is not None
        ],
        point="check",
        attack=attack,
    )
    return [
        {**f, "message": mask_text(message)} if (message := text(f)) is not None else f
        for f in findings
    ]


def warning_findings(body: dict) -> list[dict]:
    """검토 화면 경고(sensitive_warning)를 만든다.

    확신도 낮은 후보, 이미 마스킹된 자리, 그리고 검사 전에 저장된 버전에 남은 값을 알린다.
    """
    findings = []
    view = flow_generation.review_view(body)
    facts = (view.get("facts") or {}).keys()
    blocks = body_blocks(body)
    detected = detect(blocks, point="review")
    for block_id, text in blocks:
        kinds = {f["kind"] for f in detected if f["block_id"] == block_id}
        kinds |= {k for k, label in MASK_LABELS.items() if label in text}
        if not kinds:
            continue
        labels = ", ".join(KIND_LABELS[k] for k in sorted(kinds))
        finding = {
            "section_id": block_id,
            "kind": "sensitive_warning",
            "message": f"보호가 필요할 수 있는 정보(종류: {labels})가 있습니다. 전달 전에 확인해 주세요.",
            "source_refs": [],
        }
        if block_id in facts:
            finding["field_id"] = block_id
        findings.append(finding)
    return findings


def mask_body(body: dict) -> dict:
    if flow_body.is_flow(body):
        return {
            **body,
            "data": _mask_data(body["data"]),
            "followups": [_mask_item(f) for f in body["followups"]],
        }
    return {
        **body,
        "sections": [_mask_item(s) for s in body.get("sections", [])],
        "followups": [_mask_item(f) for f in body.get("followups", [])],
    }


def _mask_data(data: dict) -> dict:
    """authored·facts·provenance 를 마스킹하고, 바뀐 값의 근거 해시와 근거 id 를 다시 계산한다."""
    old_facts, old_proofs = data["facts"], data["provenance"]
    facts = _mask_tree(old_facts)
    proofs = {key: _mask_tree(proof) for key, proof in old_proofs.items()}
    for old, new in _fact_pairs(old_facts, facts):
        if old == new:
            continue
        for evidence_id in new.get("evidence_ids", []):
            proof = proofs.get(evidence_id)
            if proof is None:
                _unrecoverable("근거 기록 없음")
            for key in _VALUE_HASH_KEYS:
                if key not in proof:
                    continue
                before, after = digest(old.get("value")), digest(new.get("value"))
                # 여러 사실이 한 근거를 같이 쓰면 앞에서 이미 바꿨을 수 있다.
                if proof[key] not in {before, after}:
                    _unrecoverable("값 해시가 값에서 나오지 않음")
                proof[key] = after
    renamed = _rename_evidence(old_proofs, proofs)
    authored = {key: _mask_authored(value) for key, value in data["authored"].items()}
    data = {**data, "authored": authored, "facts": facts}
    data = {k: v for k, v in data.items() if k != "provenance"}
    data = _replace_ids(data, renamed)
    data["provenance"] = {
        renamed.get(key, key): _replace_ids(proof, renamed)
        for key, proof in proofs.items()
    }
    return data


def _rename_evidence(old_proofs: dict, proofs: dict) -> dict[str, str]:
    """내용에서 나온 근거 id(e_ + 해시)만 새 내용으로 다시 만든다. 서로 참조하면 고정점까지 반복한다."""
    derived = {key for key, proof in old_proofs.items() if key == "e_" + digest(proof)}
    renamed: dict[str, str] = {}
    for _ in range(len(proofs) + 1):
        changed = False
        for key in derived:
            new_id = "e_" + digest(_replace_ids(proofs[key], renamed))
            if renamed.get(key, key) != new_id:
                renamed[key] = new_id
                changed = True
        if not changed:
            return {k: v for k, v in renamed.items() if k != v}
    _unrecoverable("근거 id 가 고정되지 않음")
    return {}


def _unrecoverable(reason: str) -> None:
    LOG.error(
        "sensitive_data point=generate outcome=hash_recompute_failed reason=%s"
        " rule_version=%s",
        reason,
        RULE_VERSION,
    )
    raise AppError(
        BLOCKED,
        422,
        "보호가 필요한 정보를 가린 뒤 근거 기록을 맞출 수 없어 진행하지 않았습니다. 원문을 확인해 주세요.",
    )


def _fact_pairs(old: dict, new: dict) -> Iterable[tuple[dict, dict]]:
    for field, item in old.items():
        if "rows" in item:
            for row_id, row in item["rows"].items():
                for column, cell in row.items():
                    yield cell, new[field]["rows"][row_id][column]
        elif "value" in item:
            yield item, new[field]


_ITEM_TEXT_KEYS = (
    "title",
    "text",
    "description",
    "deadline_candidate",
    "condition_candidate",
    "conditions",
)


def _mask_item(item: dict) -> dict:
    masked = {
        k: mask_text(v) if k in _ITEM_TEXT_KEYS and isinstance(v, str) else v
        for k, v in item.items()
    }
    if "tables" in item:
        masked["tables"] = [
            {
                **t,
                "headers": _map(t.get("headers", []), mask_text),
                "rows": _map(t.get("rows", []), mask_text),
            }
            for t in item["tables"]
        ]
    return masked


def _mask_tree(value: Any) -> Any:
    """해시·id 키는 건드리지 않고 나머지 글자만 마스킹한다."""
    if isinstance(value, dict):
        return {
            k: _mask_row_order(v, value["rows"])
            if k == "order" and isinstance(value.get("rows"), dict)
            else v
            if _MACHINE_KEY.search(k)
            else _mask_tree(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask_tree(v) for v in value]
    return mask_text(value) if isinstance(value, str) else value


def _generated_row_key(key: object, rows: dict) -> bool:
    return (
        isinstance(key, str) and key in rows and bool(_GENERATED_ROW_ID.fullmatch(key))
    )


def _mask_row_order(order: Any, rows: dict) -> Any:
    if not isinstance(order, list):
        return _map(order, mask_text)
    return [
        key if _generated_row_key(key, rows) else _map(key, mask_text) for key in order
    ]


def _mask_authored(value: Any) -> Any:
    if (
        isinstance(value, dict)
        and isinstance(value.get("rows"), dict)
        and "order" in value
    ):
        return {
            **_map(value, mask_text),
            "order": _mask_row_order(value["order"], value["rows"]),
        }
    return _map(value, mask_text)


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for k, v in value.items():
            if (
                k == "order"
                and isinstance(v, list)
                and isinstance(value.get("rows"), dict)
            ):
                for key in v:
                    if not _generated_row_key(key, value["rows"]):
                        yield from _strings(key)
            elif not _MACHINE_KEY.search(k):
                yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, str):
        yield value


def _replace_ids(value: Any, renamed: dict[str, str]) -> Any:
    if not renamed:
        return value
    return _map(value, lambda s: renamed.get(s, s), keys=True)


def _map(value: Any, fn: Callable[[str], str], *, keys: bool = False) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [_map(v, fn, keys=keys) for v in value]
    if isinstance(value, dict):
        return {
            (fn(k) if keys else k): _map(v, fn, keys=keys) for k, v in value.items()
        }
    return value
