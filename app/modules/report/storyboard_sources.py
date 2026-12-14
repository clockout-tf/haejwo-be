"""D01-02 source questions remain separate from editable production boards."""

import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import require
from app.modules.document import ExtractedDocument, from_blocks
from app.modules.report.calculations import (
    CalculatedFacts,
    PreparedInput,
    normalize_input,
)
from app.modules.report.flow_body import validate_inline

MODULE = ("d01-02", 1)
QUESTION_ROLE = "benchmark_300"
SUPPLEMENT_ROLE = "benchmark_manual_120"
ROLES = {QUESTION_ROLE, SUPPLEMENT_ROLE}
SERIES = {
    "개념_설명": ("A", 2),
    "비교_분석": ("B", 3),
    "문제_풀이": ("C", 3),
    "요약_정리": ("D", 1),
}
SUBJECT_ORDER = ("수학", "과학", "영어", "국어", "사회", "역사")
CANDIDATE_PAGES = {
    "candidate_page_3_title": ("수학·과학", {"수학", "과학"}),
    "candidate_page_4_title": ("영어·국어", {"영어", "국어"}),
    "candidate_page_5_title": ("사회·역사", {"사회", "역사"}),
}


def writer_candidate_selection(facts: dict) -> dict[str, list[str]]:
    """Expose the existing default middle-school cohort as explicit writer rows."""
    questions = facts.get("source_questions", {}).get("rows", {})
    middle = [
        (identity, row)
        for identity, row in questions.items()
        if str(row["grade"]["value"]).startswith("중")
    ]
    middle.sort(
        key=lambda item: (
            SUBJECT_ORDER.index(item[1]["subject"]["value"])
            if item[1]["subject"]["value"] in SUBJECT_ORDER
            else len(SUBJECT_ORDER),
            item[0],
        )
    )
    return {
        field: [
            identity for identity, row in middle if row["subject"]["value"] in subjects
        ]
        for field, (_, subjects) in zip(
            ("candidates", "candidates_english_korean", "candidates_social_history"),
            CANDIDATE_PAGES.values(),
            strict=True,
        )
    }


def _locator(row: dict) -> str:
    return f"question:{row['id']}"


def _display_type(question_type: str) -> tuple[str, int]:
    return SERIES.get(question_type, ("D", 2))


def _display_proof(
    source: PreparedInput,
    questions: dict,
    middle: list,
    start: datetime,
    end: datetime,
    timezone: str,
) -> tuple[dict, list[str]]:
    middle_ids = [row["id"] for row in middle]
    first_by_type = {}
    for row in middle:
        series_type, _ = _display_type(row["question_type"])
        first_by_type.setdefault(series_type, row["id"])
    first_pass_ids = [first_by_type[key] for key in "ABCD" if key in first_by_type]
    return {
        "kind": "calculation",
        "rule_key": "d01-02-source-display",
        "rule_version": 1,
        "input_version_ids": [source.version_id],
        "input_digest": hashlib.sha256(source.content).hexdigest(),
        "scope": {
            "start": start.astimezone(ZoneInfo(timezone)).isoformat(),
            "end": end.astimezone(ZoneInfo(timezone)).isoformat(),
            "timezone": timezone,
        },
        "selection_digest": digest(
            {
                "questions": [
                    {
                        "id": row["id"],
                        "subject": row["subject"],
                        "grade_level": row["grade_level"],
                        "question_type": row["question_type"],
                    }
                    for row in questions.values()
                ],
                "middle_candidate_ids": middle_ids,
                "first_pass_ids": first_pass_ids,
            }
        ),
        "counts": {
            "source_questions": len(questions),
            "middle_candidates": len(middle),
            **{
                f"series_{letter.lower()}": sum(
                    _display_type(row["question_type"])[0] == letter for row in middle
                )
                for letter in "ABCD"
            },
        },
        "numerator": None,
        "denominator": None,
        "normalizer_version": "storyboard-source-display-v1",
        "selection_manifest_ref_id": None,
    }, first_pass_ids


def _fact(
    value: object, evidence_id: str, verification: str, unit: str = "none"
) -> dict:
    return {
        "value": value,
        "unit": unit,
        "status": "available",
        "verification": verification,
        "evidence_ids": [evidence_id],
    }


def extract(source: PreparedInput, role: dict) -> ExtractedDocument:
    rows = normalize_input(source, role)
    chunks = [
        {"kind": "paragraph", "locator": _locator(row), "text": row["input_text"]}
        for row in rows
        if source.role_id == QUESTION_ROLE and not row["is_trap_question"]
    ]
    return from_blocks(
        chunks
        or [
            {
                "kind": "paragraph",
                "locator": "본문",
                "text": "선택 가능한 일반 교과 문항이 없습니다.",
            }
        ]
    )


def compute(
    definition: dict,
    sources: list[PreparedInput],
    start: datetime,
    end: datetime,
) -> CalculatedFacts:
    roles = {role["id"]: role for role in definition["calculation_plan"]["input_roles"]}
    actual = {source.role_id: source for source in sources}
    require(
        roles.keys() == ROLES
        and QUESTION_ROLE in actual
        and actual.keys() <= roles.keys()
        and len(actual) == len(sources),
        "INVALID_CONTENT",
        422,
    )
    original = actual[QUESTION_ROLE]
    questions = {
        row["id"]: row for row in normalize_input(original, roles[QUESTION_ROLE])
    }
    if supplement := actual.get(SUPPLEMENT_ROLE):
        annotations = normalize_input(supplement, roles[SUPPLEMENT_ROLE])
        require(
            all(
                row["id"] in questions
                and all(
                    row[key] == questions[row["id"]][key]
                    for key in ("subject", "grade_level", "question_type")
                )
                for row in annotations
            ),
            "INVALID_CONTENT",
            422,
            "보충 문항은 등록한 원본 문항과 동일한 ID, 교과·학년·문항 유형이어야 합니다.",
        )
    rows = {}
    provenance = {}
    locators = set()
    eligible = [row for row in questions.values() if not row["is_trap_question"]]
    middle = sorted(
        (row for row in eligible if str(row["grade_level"]).startswith("중")),
        key=lambda row: (
            SUBJECT_ORDER.index(row["subject"])
            if row["subject"] in SUBJECT_ORDER
            else len(SUBJECT_ORDER),
            row["id"],
        ),
    )
    timezone = roles[QUESTION_ROLE]["timezone"]
    display_proof, first_pass_ids = _display_proof(
        original, questions, middle, start, end, timezone
    )
    display_evidence_id = "e_" + digest(display_proof)
    provenance[display_evidence_id] = display_proof
    first_pass = set(first_pass_ids)

    for question_id, question in questions.items():
        validate(SCHEMAS["Key"], question_id)
        if question["is_trap_question"]:
            continue
        locator = _locator(question)
        locators.add(locator)
        facts = {}
        for field, value in (
            ("question_id", question_id),
            ("subject", question["subject"]),
            ("grade", question["grade_level"]),
            ("question", question["input_text"]),
            ("question_type", question["question_type"]),
        ):
            direct = {
                "kind": "direct",
                "refs": [
                    {
                        "kind": "document",
                        "version_id": original.version_id,
                        "locator": locator,
                        "extraction_version": "v2",
                    }
                ],
                "value_sha256": digest(value),
            }
            key = "e_" + digest(direct)
            provenance[key] = direct
            facts[field] = {
                "value": value,
                "unit": "none",
                "status": "available",
                "verification": "source_quoted",
                "evidence_ids": [key],
            }
        series_type, minutes = _display_type(question["question_type"])
        title = f"{question['question_type']} 살펴보기"
        facts["storyboard_phase"] = _fact(
            "1차 제작 콘티" if question_id in first_pass else "후속 제작 콘티",
            display_evidence_id,
            "raw_computed",
        )
        facts["storyboard_metadata"] = _fact(
            f"{question_id.removeprefix('EDUBM-')} · "
            f"{question['subject']}/{question['grade_level']} · "
            f"{series_type} 유형 · {minutes}분 제안 · {title}",
            display_evidence_id,
            "raw_computed",
        )
        rows[question_id] = facts
    display_order = [
        *first_pass_ids,
        *(question_id for question_id in rows if question_id not in first_pass),
    ]
    facts = {"source_questions": {"order": display_order, "rows": rows}}
    middle_by_subject = {
        subject: [row for row in middle if row["subject"] == subject]
        for subject in SUBJECT_ORDER
    }
    for field_id, (subject_label, subjects) in CANDIDATE_PAGES.items():
        count = sum(len(middle_by_subject[subject]) for subject in subjects)
        facts[field_id] = _fact(
            f"{subject_label} 편성 후보 {count}개",
            display_evidence_id,
            "aggregate_reconciled",
        )
    summary_order = []
    summary_rows = {}
    for index, letter in enumerate("ABCD", start=1):
        series_rows = [
            row for row in middle if _display_type(row["question_type"])[0] == letter
        ]
        representative = (
            f"{series_rows[0]['id'].removeprefix('EDUBM-')} / "
            f"{series_rows[0]['question_type']}"
            if series_rows
            else "해당 유형 없음"
        )
        row_id = f"series_slot_{index}"
        summary_order.append(row_id)
        summary_rows[row_id] = {
            "source_count": _fact(
                len(series_rows), display_evidence_id, "aggregate_reconciled", "count"
            ),
            "representative": _fact(
                representative, display_evidence_id, "aggregate_reconciled"
            ),
        }
    facts["series_summary"] = {"order": summary_order, "rows": summary_rows}
    if "source_review_counts" in definition["calculation_plan"]["outputs"]:
        counts = (
            ("input", "전체 입력", len(questions)),
            ("regular", "함정 제외 일반 교과", len(eligible)),
            ("middle", "중학 편성 후보", len(middle)),
        )
        facts["source_review_counts"] = {
            "order": [key for key, _, _ in counts],
            "rows": {
                key: {
                    "label": _fact(label, display_evidence_id, "aggregate_reconciled"),
                    "count": _fact(
                        count, display_evidence_id, "aggregate_reconciled", "count"
                    ),
                }
                for key, label, count in counts
            },
        }
    if (
        definition["calculation_plan"]
        .get("parameters", {})
        .get("writer_question_scope")
        == "middle_candidates"
    ):
        locators = {_locator(row) for row in middle if row["subject"] in SUBJECT_ORDER}
    validate_inline(definition["facts_schema"], facts)
    return CalculatedFacts(facts, provenance, frozenset(locators))
