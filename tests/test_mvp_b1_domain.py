"""문서 기밀 등급 정책 도메인 회귀."""

import pytest

from app.modules.classification import (
    PolicySnapshot,
    ResourceRef,
    authorize_policy,
    merge_policies,
)


def test_confirmed_l1_allows_external_processing():
    policy = PolicySnapshot("document", "doc-1", "L1", "confirmed")

    assert authorize_policy(policy, "user-1", "external_process")


def test_unconfirmed_l2_blocks_external_processing():
    policy = PolicySnapshot("document", "doc-1")

    assert not authorize_policy(policy, "user-1", "external_process")


def test_l3_blocks_external_processing_even_when_confirmed():
    policy = PolicySnapshot("document", "doc-1", "L3", "confirmed")

    assert not authorize_policy(policy, "user-1", "external_process")
    assert not authorize_policy(policy, "user-1", "export")


def test_merge_rejects_different_sole_viewers():
    inputs = (
        PolicySnapshot("document", "a", "L3", "confirmed", True, "user-a"),
        PolicySnapshot("recording", "b", "L3", "confirmed", True, "user-b"),
    )

    with pytest.raises(ValueError, match="단독 열람자"):
        merge_policies(inputs, resource=ResourceRef("report", "report-1"))
