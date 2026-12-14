import polars as pl

from app.modules.report.public_calculations.performance_facts import rank_server_errors


def test_anomaly_error_rows_preserve_new_test_names_and_observed_zero_counts():
    import polars as pl

    from app.modules.report.public_calculations.performance_facts import (
        anomaly_test_error_rows,
    )

    rows = anomaly_test_error_rows(
        pl.DataFrame(
            {
                "test_name": [
                    "threshold_boundary_probe",
                    "cpu_prime_64k",
                    "cpu_prime_64k",
                ],
                "_error": [True, False, False],
            }
        )
    )

    assert rows == [
        {"test": "CPU", "errors": 0},
        {"test": "threshold_boundary_probe", "errors": 1},
    ]


def test_error_rank_uses_unrounded_rate_and_preserves_ties():
    frame = pl.DataFrame(
        {
            "test_name": ["cpu_prime_64k"] * 10000
            + ["fio_rand_read"] * 10001
            + ["fio_rand_write"] * 10000,
            "_error": [True]
            + [False] * 9999
            + [True]
            + [False] * 10000
            + [True]
            + [False] * 9999,
        }
    )
    rows = rank_server_errors(frame)
    assert [row["test"] for row in rows[:3]] == ["CPU", "디스크 쓰기", "디스크 읽기"]
    assert [round(row["rate"], 2) for row in rows[:3]] == [0.01, 0.01, 0.01]
    assert rows[0]["rate"] > rows[2]["rate"]
    assert all(row["rate"] is None for row in rows[3:])
    assert (rows[2]["errors"], rows[2]["total"]) == (1, 10001)
