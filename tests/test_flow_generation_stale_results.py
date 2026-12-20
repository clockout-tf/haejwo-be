"""PostgreSQL regressions for stale first drafts and review-only checks."""

import json
from copy import deepcopy
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.contracts import digest
from app.modules.report import service as report_service
from app.modules.workflow.jobs import success
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.workers import engine as worker_engine
from app.workers import processing
from tests.test_issue25_ai_pipeline import _prepared_run, _runtime


class _BlockingProvider:
    def __init__(self, provider):
        self.provider = provider
        self.response_ready = Event()
        self.release_response = Event()

    def generate(self, sources, template):
        self.response_ready.set()
        if not self.release_response.wait(timeout=15):
            raise TimeoutError("test did not release delayed generation")
        return self.provider.generate(sources, template).value

    def check(self, body, sources):
        return self.provider.check(body, sources).value


class _ReviewProvider:
    def __init__(self, provider):
        self.provider = provider

    def check(self, body, sources):
        return self.provider.check(body, sources).value


def test_지연된_최초_생성_응답은_저장된_사용자_편집을_덮어쓰지_않는다(
    postgres_database_url, tmp_path, monkeypatch
):
    runtime = _runtime(tmp_path, postgres_database_url, unknown_usage=False)
    metadata.create_all(runtime.engine)
    worker = None
    try:
        run_id, owner_id = _prepared_run(runtime)
        generation_provider = runtime.adapters.llm
        delayed_provider = _BlockingProvider(generation_provider)
        runtime.adapters = delayed_provider
        runtime.config.use_test_adapters = True

        with runtime.engine.begin() as connection:
            generation = UnitOfWork(connection).one(
                "jobs", run_id=run_id, kind="generate_report"
            )
        assert generation is not None

        captured = {}
        generation_finish_calls = []
        original_perform_call = processing.perform_call
        original_finish_call = processing.finish_call

        def capture_perform_call(job, prepared, app, **kwargs):
            captured.update(
                job=dict(job),
                prepared=deepcopy(prepared),
                generation_template=deepcopy(kwargs.get("generation_template")),
                generation_sources=deepcopy(kwargs.get("generation_sources")),
            )
            return original_perform_call(job, prepared, app, **kwargs)

        def count_generation_finish(u, job, app, prepared, result, **kwargs):
            if job["kind"] == "generate_report":
                generation_finish_calls.append(job["id"])
            return original_finish_call(u, job, app, prepared, result, **kwargs)

        monkeypatch.setattr(processing, "perform_call", capture_perform_call)
        monkeypatch.setattr(processing, "finish_call", count_generation_finish)
        outcome = {}

        def run_delayed_worker():
            outcome["result"] = worker_engine.execute(runtime, generation["id"])

        worker = Thread(target=run_delayed_worker)
        worker.start()
        assert delayed_provider.response_ready.wait(timeout=10)
        assert captured

        winning_response = generation_provider.generate(
            captured["generation_sources"]
            if captured["generation_sources"] is not None
            else captured["prepared"]["sources"],
            captured["generation_template"],
        ).value
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            revision_id = processing.finish_call(
                u,
                captured["job"],
                runtime,
                captured["prepared"],
                winning_response,
            )
            success(u, captured["job"], revision_id)

        with runtime.engine.begin() as connection:
            check_job = UnitOfWork(connection).one(
                "jobs", run_id=run_id, kind="check_report"
            )
        assert check_job is not None
        assert worker_engine.execute(runtime, check_job["id"])

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            revision = u.one("report_revisions", run_id=run_id)
            edit = report_service.start_edit(
                u,
                owner_id,
                {
                    "expected_revision_id": revision["id"],
                    "observed_review_id": None,
                },
                {"report_id": revision["report_id"]},
                {},
                runtime,
                approval_for_revision=lambda _u, _revision_id: None,
            )
            draft = {
                "title": "사용자가 저장한 제목",
                "body": deepcopy(revision["body"]),
                "delivery_config": revision["delivery_config"],
            }
            draft["body"]["sections"][0]["text"] = "사용자가 저장한 본문"
            saved = report_service.save_draft(
                u,
                owner_id,
                {
                    "expected_revision_id": revision["id"],
                    "expected_draft_version": edit["draft_version"],
                    "draft": draft,
                },
                {"edit_id": edit["id"]},
                {},
                runtime,
            )
            saved_draft = deepcopy(u.get("edit_sessions", edit["id"])["draft_body"])

        delayed_provider.release_response.set()
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert outcome["result"] is False
        assert generation_finish_calls == [generation["id"]]

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", generation["id"])["status"] == "succeeded"
            assert len(u.rows("report_revisions", run_id=run_id)) == 1
            current_edit = u.get("edit_sessions", edit["id"])
            assert current_edit["draft_version"] == saved["draft_version"]
            assert current_edit["draft_body"] == saved_draft
            assert current_edit["draft_body"]["title"] == "사용자가 저장한 제목"
            assert (
                current_edit["draft_body"]["body"]["sections"][0]["text"]
                == "사용자가 저장한 본문"
            )
    finally:
        if worker and worker.is_alive():
            delayed_provider.release_response.set()
            worker.join(timeout=15)
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


@pytest.mark.parametrize("calculation_only", [False, True])
def test_재검수는_본문_제목과_계산_사실을_변경하지_않는다(
    postgres_database_url, tmp_path, calculation_only
):
    runtime = _runtime(tmp_path, postgres_database_url, unknown_usage=False)
    metadata.create_all(runtime.engine)
    try:
        run_id, owner_id = _prepared_run(runtime)
        provider = runtime.adapters.llm
        runtime.adapters = _ReviewProvider(provider)
        runtime.config.use_test_adapters = True
        definition = json.loads(
            (
                Path(__file__).parent / "fixtures" / "reports" / "personal_fixture.json"
            ).read_text()
        )
        definition["owner"] = {"kind": "user", "user_id": owner_id}
        facts = deepcopy(definition["sample_data"]["facts"])
        writer_result = {
            "values": [
                {
                    "field_id": "analysis",
                    "value_json": '"원자료를 기준으로 작성한 분석"',
                    "evidence_keys": [],
                },
                {
                    "field_id": "next_goal",
                    "value_json": "12",
                    "evidence_keys": [],
                },
            ]
        }

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            seeded_template = u.one(
                "report_templates", id=u.one("workflow_runs", id=run_id)["template_id"]
            )
            u.change(
                "report_templates", {"id": seeded_template["id"]}, schema=definition
            )
            run = u.get("workflow_runs", run_id)
            generation = u.one("jobs", run_id=run_id, kind="generate_report")
            generation["ai_adapter_selected"] = False
            refs = report_service.sources(u, run)
            provenance = {
                "sample": {
                    "kind": "direct",
                    "refs": [
                        {
                            key: ref[key]
                            for key in (
                                "kind",
                                "version_id",
                                "extraction_version",
                                "locator",
                            )
                        }
                    ],
                    "value_sha256": digest(ref["text"]),
                }
                for ref in refs[:1]
            }
            prepared = {
                "sources": refs,
                "template": {
                    "definition_format": "flow_v2",
                    "title": definition["title"],
                    "calculation_plan": {"mode": "domain"},
                    "render_spec": {"renderer_key": "fixture-flow-renderer"},
                },
                "template_definition": definition,
                "snapshot": {
                    "generation_model": runtime.config.generation_model,
                    "review_model": runtime.config.review_model,
                    "prompt_version": "2",
                },
            }
            calculated = SimpleNamespace(
                facts=facts,
                provenance=provenance,
                writer_locators=frozenset() if calculation_only else None,
            )
            revision_id = report_service.generate_job(
                u,
                generation,
                runtime,
                writer_result,
                prepared,
                calculated=calculated,
            )

            from app.modules.classification import input_resources

            generated = u.get("report_revisions", revision_id)
            assert input_resources(u, "report", generated["report_id"])
            if calculation_only:
                assert generated["source_refs"] == []
                assert u.one(
                    "classification_policies",
                    resource_type="report",
                    resource_id=generated["report_id"],
                )
                return

        provider.review_findings = [
            {
                "section_id": "analysis",
                "kind": "uncertain",
                "message": "분석 근거의 범위를 확인하세요.",
                "source_refs": [],
            }
        ]
        with runtime.engine.begin() as connection:
            initial_check = UnitOfWork(connection).one(
                "jobs", target_id=revision_id, kind="check_report"
            )
        assert initial_check is not None
        assert worker_engine.execute(runtime, initial_check["id"])

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            revision = u.get("report_revisions", revision_id)
            edit = report_service.start_edit(
                u,
                owner_id,
                {
                    "expected_revision_id": revision_id,
                    "observed_review_id": None,
                },
                {"report_id": revision["report_id"]},
                {},
                runtime,
                approval_for_revision=lambda _u, _revision_id: None,
            )
            edit_row = u.get("edit_sessions", edit["id"])
            draft = deepcopy(edit_row["draft_body"])
            draft["title"] = "사용자 수정 제목"
            draft["body"]["authored"]["analysis"] = "사용자가 수정한 분석"
            saved = report_service.save_draft(
                u,
                owner_id,
                {
                    "expected_revision_id": revision_id,
                    "expected_draft_version": edit["draft_version"],
                    "draft": draft,
                },
                {"edit_id": edit["id"]},
                {},
                runtime,
            )
            persisted_edit = deepcopy(u.get("edit_sessions", edit["id"]))
            before_revision = deepcopy(u.get("report_revisions", revision_id))
            recheck = register_job(
                u,
                "check_report",
                revision_id,
                owner_id,
                workflow_id=revision["workflow_id"],
                run_id=edit_row["run_id"],
                input_ref={
                    "section_ids": ["analysis"],
                    "edit_session_id": edit["id"],
                    "draft_version": saved["draft_version"],
                    "body_digest": digest(saved["draft"]["body"]),
                    "review_model": runtime.config.review_model,
                },
                effect_key=f"test-flow-recheck:{uuid4()}",
            )

        assert worker_engine.execute(runtime, recheck["id"])

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            after_revision = u.get("report_revisions", revision_id)
            after_edit = u.get("edit_sessions", edit["id"])
            check = u.one("report_checks", job_id=recheck["id"])
            assert check["kind"] == "recheck"
            assert check["status"] == "succeeded"
            assert check["findings"][0]["section_id"] == "analysis"
            assert after_revision["title"] == before_revision["title"]
            assert after_revision["body"] == before_revision["body"]
            assert after_revision["body"]["data"]["facts"] == facts
            assert after_edit["draft_body"] == persisted_edit["draft_body"]
            assert after_edit["draft_body"]["title"] == "사용자 수정 제목"
            assert (
                after_edit["draft_body"]["body"]["authored"]["analysis"]
                == "사용자가 수정한 분석"
            )
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()
