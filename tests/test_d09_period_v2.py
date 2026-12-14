from datetime import datetime

import polars as pl
import pytest

from app.modules.report.public_calculations.bindings import locked_fields
from app.modules.report.public_calculations.calculation import definition_binding
from app.modules.report.public_calculations.learning_display import (
    _select_programming_rows,
)
from app.modules.report.public_calculations.learning_exhibition import (
    _learning,
    _sort_demand_changes,
)


def learning_report(
    anchor,
    version=2,
    extra=None,
    template="D09-01",
    first_start="2024-12-01 00:00:00",
    second_start="2025-01-01 00:00:00",
    requested_end=datetime(2025, 2, 1),
):
    logs = [
        ("l0", first_start, "u0", "c0", "course_start", 0),
        ("l1", second_start, "u1", "c1", "course_start", 0),
        ("l2", anchor, "u0", "c0", "progress", 10),
    ]
    if extra:
        logs.append(extra)
    tables = {
        "learning_logs_clean": pl.DataFrame(
            logs,
            schema=[
                "log_id",
                "event_time",
                "user_id",
                "content_id",
                "event_name",
                "progress_status",
            ],
            orient="row",
        ),
        "learning_users": pl.DataFrame(
            {"user_id": ["u0", "u1"], "join_date": ["2024-11-01"] * 2}
        ),
        "learning_contents": pl.DataFrame(
            {
                "content_id": ["c0", "c1"],
                "content_type": ["video"] * 2,
                "difficulty": ["basic"] * 2,
                "track_name": ["a", "b"],
            }
        ),
    }
    return _learning(
        template,
        tables,
        {"_rule_version": version, "_requested_end": requested_end},
    )["layout_facts"]


def test_thirty_days_is_inclusive_at_the_second():
    assert learning_report("2025-01-30 23:59:59")["suspected_basis"] == "1 / 1건"
    assert learning_report("2025-01-31 00:00:00")["suspected_basis"] == "2 / 2건"


def test_progress_summary_uses_enrollment_unit_for_v2_and_keeps_v1():
    current = learning_report("2025-01-31 00:00:00")
    legacy = learning_report("2025-01-31 00:00:00", version=1)
    assert (
        current["progress_note"]
        == "중단 의심 2건 중 0~20% 미만 2건(100%)로 최다입니다."
    )
    assert (
        legacy["progress_note"] == "중단 의심 2개 중 20% 미만 2개(100%)로 최다입니다."
    )


def test_progress_summary_retains_no_observation_message():
    report = learning_report(
        "2025-01-01 12:00:00",
        first_start="2024-12-31 00:00:00",
        requested_end=datetime(2025, 1, 2),
    )
    assert report["progress_note"] == "중단 의심이 관측되지 않았습니다."


def test_plan_topics_come_from_the_selected_observed_content():
    report = learning_report("2025-01-31 00:00:00")
    assert report["plans"]
    plan = report["plans"][0]
    assert (plan["content_id"], plan["track"], plan["content_type"]) == (
        "c1",
        "b",
        "영상",
    )
    assert plan["basis"].startswith("c1 · 2024-12 0건 → 2025-01 1건")


@pytest.mark.parametrize(
    ("version", "labels"),
    [
        (1, ["20% 미만", "20~50%", "50~80%", "80% 이상"]),
        (2, ["0~20% 미만", "20~50% 미만", "50~80% 미만", "80% 이상"]),
    ],
)
def test_progress_boundaries_keep_counts_and_versioned_labels(version, labels):
    logs = []
    users = []
    for index, progress in enumerate((19, 20, 21, 49, 50, 51, 79, 80, 81)):
        user = f"u{index}"
        users.append((user, "2024-12-01"))
        logs.extend(
            [
                (
                    f"start-{index}",
                    "2025-01-01 10:00:00",
                    user,
                    "c0",
                    "course_start",
                    0,
                ),
                (
                    f"progress-{index}",
                    "2025-01-02 10:00:00",
                    user,
                    "c0",
                    "progress",
                    progress,
                ),
            ]
        )
    users.append(("anchor", "2024-12-01"))
    logs.append(("anchor", "2025-02-15 10:00:00", "anchor", "c0", "course_start", 0))
    tables = {
        "learning_logs_clean": pl.DataFrame(
            logs,
            schema=[
                "log_id",
                "event_time",
                "user_id",
                "content_id",
                "event_name",
                "progress_status",
            ],
            orient="row",
        ),
        "learning_users": pl.DataFrame(
            users, schema=["user_id", "join_date"], orient="row"
        ),
        "learning_contents": pl.DataFrame(
            {
                "content_id": ["c0"],
                "content_type": ["video"],
                "difficulty": ["basic"],
                "track_name": ["a"],
            }
        ),
    }
    report = _learning(
        "D09-01",
        tables,
        {"_rule_version": version, "_requested_end": datetime(2025, 3, 1)},
    )
    section = next(
        item for item in report["sections"] if item["id"] == "suspected-progress"
    )
    rows = section["tables"][0]["rows"]
    assert [row["label"] for row in rows] == labels
    assert [row["count"] for row in rows] == [1, 3, 3, 2]


def test_axis_labels_follow_actual_months_and_missing_comparison():
    cross_year = learning_report("2025-01-31 00:00:00")
    assert (
        cross_year["demand_axis_label"]
        == "2025년 1월 - 2024년 12월 수강 시작 비중 (%p)"
    )
    assert cross_year["starts_header"] == "2024.12→2025.01 시작"
    assert "비교월 2025-01" in cross_year["scatter_caption"]
    assert (
        "30일 관측가능 코호트 시작월 2024-12, 2025-01" in cross_year["scatter_caption"]
    )
    assert "전체 중단 의심률 100.0% (2/2건)" in cross_year["scatter_caption"]
    assert cross_year["demand_caption"] == (
        "학습자 단위 재표집 400회·고정 난수·95% 백분위 구간. 다중비교 보정 전."
    )
    same_year = learning_report(
        "2025-02-15 00:00:00",
        first_start="2025-01-01 00:00:00",
        second_start="2025-02-01 00:00:00",
        requested_end=datetime(2025, 3, 1),
    )
    assert same_year["demand_axis_label"] == "2월 - 1월 수강 시작 비중 (%p)"
    assert same_year["starts_header"] == "1→2월 시작"
    assert "비교월 2025-02" in same_year["scatter_caption"]
    assert "30일 관측가능 코호트 시작월 2025-01" in same_year["scatter_caption"]
    single = learning_report("2025-01-31 00:00:00", first_start="2025-01-01 00:00:00")
    assert single["demand_axis_label"] is None and single["starts_header"] is None
    assert "비교월 미관측" in single["scatter_caption"]
    assert "30일 관측가능 코호트 시작월 2025-01" in single["scatter_caption"]
    assert "demand_axis_label" not in learning_report("2025-01-31 00:00:00", version=1)
    legacy_caption = learning_report("2025-01-31 00:00:00", version=1)[
        "scatter_caption"
    ]
    assert legacy_caption == (
        "분야·유형 2개 · 점 크기=비교 월 시작 수 · 전체 중단 의심률 100%"
    )

    changed_months = learning_report(
        "2025-04-30 00:00:00",
        first_start="2025-02-01 00:00:00",
        second_start="2025-03-01 00:00:00",
        requested_end=datetime(2025, 5, 1),
    )
    assert "비교월 2025-03" in changed_months["scatter_caption"]
    assert (
        "30일 관측가능 코호트 시작월 2025-02, 2025-03"
        in changed_months["scatter_caption"]
    )


def test_scatter_caption_distinguishes_zero_rate_from_unobserved_cohorts():
    zero_rate = learning_report(
        "2025-01-31 00:00:00",
        first_start="2025-01-01 00:00:00",
        second_start="2025-01-30 00:00:00",
        extra=(
            "complete",
            "2025-01-15 00:00:00",
            "u0",
            "c0",
            "course_complete",
            100,
        ),
    )
    assert "전체 중단 의심률 0.0% (0/1건)" in zero_rate["scatter_caption"]

    no_cohort = learning_report(
        "2025-01-31 00:00:00",
        first_start="2025-01-30 00:00:00",
        second_start="2025-01-30 00:00:00",
    )
    assert "30일 관측가능 코호트 미관측" in no_cohort["scatter_caption"]
    assert "전체 중단 의심률 미관측 (0/0건)" in no_cohort["scatter_caption"]


def test_method_caption_is_exposed_as_optional_locked_fact():
    report = learning_report("2025-01-31 00:00:00")
    mapping = definition_binding("D09-01")["fields"]
    assert mapping["demand_method_basis"] == {
        "kind": "path",
        "keys": ["layout_facts", "demand_caption"],
    }
    facts = locked_fields(
        {
            "fields": [
                {
                    "field_id": "demand_method_basis",
                    "origin": "facts",
                    "value_type": "text",
                    "unit": "none",
                }
            ]
        },
        mapping,
        {"sections": [], "layout_facts": report},
        {"default": "proof"},
    )
    assert facts["demand_method_basis"]["value"] == report["demand_caption"]
    assert facts["demand_method_basis"]["status"] == "available"


@pytest.mark.parametrize("template", ["D09-01", "D09-02"])
def test_v2_excludes_end_boundary_and_v1_keeps_old_behavior(template):
    anchor = "2025-01-30 23:59:59"
    future = ("l3", "2025-02-01 00:00:00", "u0", "c0", "progress", 20)
    assert learning_report(anchor, extra=future, template=template) == learning_report(
        anchor, template=template
    )
    assert (
        "2025.02.01"
        in learning_report(anchor, version=1, extra=future, template=template)["period"]
    )


def test_v2_rejects_no_observations_before_end():
    with pytest.raises(ValueError, match="요청 종료 이전"):
        _learning(
            "D09-01",
            {
                "learning_logs_clean": pl.DataFrame(
                    {
                        "log_id": ["a"],
                        "event_time": ["2025-02-01 00:00:00"],
                        "user_id": ["u"],
                        "content_id": ["c"],
                        "event_name": ["course_start"],
                        "progress_status": [0],
                    }
                )
            },
            {"_rule_version": 2, "_requested_end": datetime(2025, 2, 1)},
        )


def test_demand_order_uses_unrounded_share_and_stable_ties():
    rows = [
        {"label": "tie-first", "m0": 100000, "m1": 100001},
        {"label": "higher", "m0": 100000, "m1": 100002},
        {"label": "tie-second", "m0": 100000, "m1": 100001},
        {"label": "other", "m0": 700000, "m1": 699996},
    ]
    _sort_demand_changes(rows, "m1")
    assert [row["label"] for row in rows] == [
        "higher",
        "tie-first",
        "tie-second",
        "other",
    ]
    assert round(rows[0]["change"], 2) == round(rows[1]["change"], 2)


def test_programming_selection_preserves_ids_and_sorts_bottom_by_raw_change():
    rows = [
        {"id": "a", "change": 1.0, "direction": "a"},
        {"id": "b", "change": 0.5, "direction": "b"},
        {"id": "c", "change": 0.2, "direction": "c"},
        {"id": "unused", "change": 0.1, "direction": "unused"},
        {"id": "e", "change": -0.8831, "direction": "e"},
        {"id": "f", "change": -0.8841, "direction": "f"},
    ]
    current = _select_programming_rows(rows, version2=True)
    legacy = _select_programming_rows(rows, version2=False)
    assert [row["id"] for row in current] == ["a", "b", "c", "e", "f"]
    assert [row["id"] for row in legacy] == ["a", "b", "c", "f", "e"]
    assert {row["id"]: row["direction"] for row in current} == {
        row["id"]: row["direction"] for row in legacy
    }
    assert round(rows[-2]["change"], 2) == round(rows[-1]["change"], 2)


def test_programming_selection_keeps_existing_order_for_actual_ties():
    values = [("a", 3), ("b", 2), ("c", 1), ("d", 0), ("first", -1), ("second", -1)]
    rows = [{"id": identity, "change": value} for identity, value in values]
    assert [row["id"] for row in _select_programming_rows(rows, version2=True)] == [
        "a",
        "b",
        "c",
        "first",
        "second",
    ]


def test_revision_candidates_sort_equal_rates_by_cohort_then_content_id():
    logs = []
    users = []
    for content, count in (("c2", 30), ("c1", 30), ("c3", 31), ("c0", 29)):
        for index in range(count):
            user = f"{content}-u{index}"
            users.append((user, "2024-12-01"))
            logs.append(
                (
                    f"{user}-start",
                    "2025-01-01 10:00:00",
                    user,
                    content,
                    "course_start",
                    0,
                )
            )
    users.append(("anchor", "2024-12-01"))
    logs.append(("anchor", "2025-02-15 10:00:00", "anchor", "c3", "course_start", 0))
    schema = [
        "log_id",
        "event_time",
        "user_id",
        "content_id",
        "event_name",
        "progress_status",
    ]
    for ordered_logs in (logs, list(reversed(logs))):
        tables = {
            "learning_logs_clean": pl.DataFrame(
                ordered_logs, schema=schema, orient="row"
            ),
            "learning_users": pl.DataFrame(
                users, schema=["user_id", "join_date"], orient="row"
            ),
            "learning_contents": pl.DataFrame(
                {
                    "content_id": ["c2", "c1", "c3", "c0"],
                    "content_type": ["video"] * 4,
                    "difficulty": ["basic"] * 4,
                    "track_name": ["a"] * 4,
                }
            ),
        }
        report = _learning(
            "D09-01",
            tables,
            {"_rule_version": 2, "_requested_end": datetime(2025, 3, 1)},
        )
        candidates = report["layout_facts"]["candidates"]
        assert [row["id"] for row in candidates] == ["c3", "c1", "c2"]
        assert [row["cohort"] for row in candidates] == [31, 30, 30]
        assert all(row["rate"] == 100 for row in candidates)
