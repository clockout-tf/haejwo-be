"""편집 임시 저장(save_draft)의 민감정보 검사 시험(haejwo-be#243, PR #258 리뷰 P1). 값은 모두 가상 값이다."""

import copy

import pytest

from app.core.exceptions import AppError
from app.modules.report import sensitive_guard
from app.platform.database.store import UnitOfWork
from tests.test_report_edit_conflicts import review_http_case  # noqa: F401
from tests.test_report_sensitive_guard import CARD, EMAIL, PHONE, flow

# HTTP: 일반 본문 임시 저장


def _edit(runtime, seeded) -> dict:
    with runtime.engine.begin() as connection:
        return UnitOfWork(connection).get("edit_sessions", seeded["edit_id"])


def _save(post, seeded, edit: dict, text: str, key: str, *, title: str | None = None):
    draft = copy.deepcopy(edit["draft_body"])
    draft["body"]["sections"][0]["text"] = text
    if title is not None:
        draft["title"] = title
    return post(
        "owner",
        f"/api/v1/edits/{seeded['edit_id']}/draft",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_draft_version": edit["draft_version"],
            "draft": draft,
        },
        key,
        method="PUT",
    )


def test_임시_저장에_높은_등급이_있으면_저장하지_않는다(review_http_case):  # noqa: F811
    runtime, seeded, _, _, post = review_http_case
    before = _edit(runtime, seeded)

    res = _save(post, seeded, before, f"결제 카드 {CARD}", "draft-high")

    assert res.status_code == 422
    error = res.json()["error"]
    assert error["code"] == "SENSITIVE_DATA_BLOCKED"
    assert CARD not in res.text
    after = _edit(runtime, seeded)
    assert after["draft_version"] == before["draft_version"]
    assert after["draft_body"] == before["draft_body"]


def test_임시_저장_제목의_높은_등급도_저장하지_않는다(review_http_case):  # noqa: F811
    runtime, seeded, _, _, post = review_http_case
    before = _edit(runtime, seeded)

    res = _save(post, seeded, before, "본문", "draft-title", title=f"카드 {CARD}")

    assert res.status_code == 422
    assert res.json()["error"]["code"] == "SENSITIVE_DATA_BLOCKED"
    assert _edit(runtime, seeded)["draft_version"] == before["draft_version"]


def test_임시_저장의_그_외_등급은_마스킹해서_저장한다(review_http_case):  # noqa: F811
    runtime, seeded, _, _, post = review_http_case
    before = _edit(runtime, seeded)

    res = _save(post, seeded, before, f"담당 {PHONE}, 메일 {EMAIL}", "draft-mask")

    assert res.status_code == 200, res.json()
    after = _edit(runtime, seeded)
    assert after["draft_version"] == before["draft_version"] + 1
    text = after["draft_body"]["body"]["sections"][0]["text"]
    assert text == "담당 [전화번호], 메일 [이메일]"
    assert PHONE not in res.text and EMAIL not in res.text


def test_임시_저장_중_탐지_모듈이_실패하면_503으로_멈춘다(review_http_case):  # noqa: F811
    runtime, seeded, _, _, post = review_http_case
    before = _edit(runtime, seeded)

    def broken(_blocks):
        raise RuntimeError("detector down")

    # 전체 실행에서 monkeypatch 복원이 되지 않은 일이 있어 직접 되돌린다.
    original = sensitive_guard.scan_blocks
    sensitive_guard.scan_blocks = broken
    try:
        res = _save(post, seeded, before, "정상 본문", "draft-down")
    finally:
        sensitive_guard.scan_blocks = original

    assert res.status_code == 503
    assert res.json()["error"]["code"] == "SENSITIVE_CHECK_UNAVAILABLE"
    after = _edit(runtime, seeded)
    assert after["draft_version"] == before["draft_version"]


# 단위: 흐름형 임시본


def _flow_draft(text: str) -> dict:
    return {
        "body_format": "template_data_v2",
        "authored": {"summary": text},
        "authored_evidence": {"summary": ["e_keep"]},
        "layout_patch": {"tables": [], "block_order": [], "hidden_block_ids": []},
        "followups": [],
    }


def test_흐름형_임시본은_작성_글만_마스킹하고_근거_id는_그대로_둔다():
    draft = _flow_draft(f"담당 {PHONE}")
    merged = flow({"summary": draft["authored"]["summary"]})

    masked, title = sensitive_guard.guard_draft(merged, draft, "보고서")

    assert masked["authored"] == {"summary": "담당 [전화번호]"}
    assert masked["authored_evidence"] == {"summary": ["e_keep"]}
    assert masked["layout_patch"] == draft["layout_patch"]
    assert title == "보고서"


def test_흐름형_임시본의_높은_등급은_저장하지_않는다():
    draft = _flow_draft(f"카드 {CARD}")
    merged = flow({"summary": draft["authored"]["summary"]})

    with pytest.raises(AppError) as exc:
        sensitive_guard.guard_draft(merged, draft, "보고서")

    assert exc.value.info["code"] == "SENSITIVE_DATA_BLOCKED"
    assert CARD not in str(exc.value.info)
