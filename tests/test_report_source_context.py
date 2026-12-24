import pytest

from app.modules.report.service import resource_run_ids


class ReportRunLookup:
    def __init__(self, revisions, reports):
        self.revisions = revisions
        self.reports = reports

    def revision_rows(self, *fields, **filters):
        assert fields == ("report_id", "run_id", "source_refs")
        assert filters == {"live": False}
        return self.revisions

    def get(self, table, row_id, *, lock=False):
        assert table == "reports"
        assert not lock
        return self.reports[row_id]


def test_개인과_팀_보고서의_옛_버전_참조가_모든_워크플로_run에_연결된다(monkeypatch):
    from app.modules import workflow

    reports = {
        "personal-report": {
            "workflow_id": "personal-workflow",
            "owner_id": "author",
            "owner_company_id": None,
            "work_context": {"kind": "personal"},
        },
        "team-report": {
            "workflow_id": "team-workflow",
            "owner_id": "author",
            "owner_company_id": None,
            "work_context": {"kind": "team", "org_id": "team-1"},
        },
    }
    revisions = [
        {
            "report_id": "personal-report",
            "run_id": "personal-run-old",
            "source_refs": [
                {"kind": "document", "version_id": "document-v1", "locator": "본문"}
            ],
        },
        {
            "report_id": "personal-report",
            "run_id": "personal-run-new",
            "source_refs": [
                {"kind": "document", "version_id": "document-v2", "locator": "본문"}
            ],
        },
        {
            "report_id": "team-report",
            "run_id": "team-run-old",
            "source_refs": [
                {"kind": "document", "version_id": "document-v1", "locator": "본문"}
            ],
        },
    ]
    unit_of_work = ReportRunLookup(revisions, reports)
    workflow_runs = {
        "personal-workflow": [
            {"id": "personal-run-old"},
            {"id": "personal-run-new"},
        ],
        "team-workflow": [{"id": "team-run-old"}],
    }
    calls = []

    def runs_for_workflow(u, workflow_id):
        assert u is unit_of_work
        calls.append(workflow_id)
        return workflow_runs[workflow_id]

    monkeypatch.setattr(workflow, "runs_for_workflow", runs_for_workflow)

    result = resource_run_ids(unit_of_work, "document", ["document-v1"])

    assert result == ("personal-run-new", "personal-run-old", "team-run-old")
    assert set(calls) == {"personal-workflow", "team-workflow"}


def test_전사_버전은_전사_참조와_연결된_run만_반환한다(monkeypatch):
    from app.modules import workflow

    unit_of_work = ReportRunLookup(
        [
            {
                "report_id": "transcript-report",
                "run_id": "transcript-run",
                "source_refs": [
                    {
                        "kind": "transcript",
                        "version_id": "transcript-v1",
                        "locator": "00:00:10",
                    }
                ],
            },
            {
                "report_id": "other-report",
                "run_id": "document-run",
                "source_refs": [
                    {
                        "kind": "document",
                        "version_id": "transcript-v1",
                        "locator": "본문",
                    }
                ],
            },
        ],
        {
            "transcript-report": {"workflow_id": "transcript-workflow"},
            "other-report": {"workflow_id": "document-workflow"},
        },
    )
    monkeypatch.setattr(
        workflow,
        "runs_for_workflow",
        lambda _u, workflow_id: (
            [{"id": "transcript-run"}]
            if workflow_id == "transcript-workflow"
            else [{"id": "document-run"}]
        ),
    )

    assert resource_run_ids(unit_of_work, "transcript", ["transcript-v1"]) == (
        "transcript-run",
    )


@pytest.mark.parametrize(
    "source_refs",
    [
        "",
        {"kind": "document", "version_id": "document-v1"},
        [None],
        [{"kind": "document"}],
        [{"kind": "document", "version_id": "document-v1", "locator": ""}],
        [{"kind": "recording", "version_id": "recording-v1", "locator": "0"}],
    ],
)
def test_잘못된_원본_참조는_개인_전용_판정을_실패로_닫는다(source_refs):
    unit_of_work = ReportRunLookup(
        [{"report_id": "report", "run_id": None, "source_refs": source_refs}],
        {"report": {"workflow_id": "workflow"}},
    )

    with pytest.raises(ValueError):
        resource_run_ids(unit_of_work, "document", ["document-v1"])


def test_보고서_revision의_누락된_run은_불완전한_이력으로_거부한다(monkeypatch):
    from app.modules import workflow

    unit_of_work = ReportRunLookup(
        [
            {
                "report_id": "report",
                "run_id": "missing-run",
                "source_refs": [
                    {
                        "kind": "document",
                        "version_id": "document-v1",
                        "locator": "본문",
                    }
                ],
            }
        ],
        {"report": {"workflow_id": "workflow"}},
    )
    monkeypatch.setattr(workflow, "runs_for_workflow", lambda *_: [])

    with pytest.raises(ValueError, match="워크플로 실행"):
        resource_run_ids(unit_of_work, "document", ["document-v1"])
