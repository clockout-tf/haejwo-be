"""Verify private PDF policy lookup and output wiring."""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.core.template_payload import FLOW_VERIFICATION_METADATA, public_template_schema
from app.modules.report import server_print_layout
from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES
from app.modules.report.server_print_layout import PrintLayoutProfile, load_profile

ROOT = Path(__file__).resolve().parents[1]


def _verified_definition(template_key="D04-02"):
    definition = json.loads(
        (ROOT / f"tests/fixtures/reports/{template_key}-definition.json").read_text()
    )
    source_sha256 = PUBLIC_LAYOUT_SOURCE_HASHES[template_key]
    return {
        **definition,
        FLOW_VERIFICATION_METADATA: {
            "source_sha256": source_sha256,
            "definition_sha256": digest(public_template_schema(definition)),
        },
    }


def test_only_verified_public_profiles_are_looked_up(monkeypatch):
    monkeypatch.setattr(
        server_print_layout, "_LAYOUT_DIRECTORY", Path("/missing/private-layouts")
    )
    verified = _verified_definition()

    assert load_profile({**verified, "owner": {"kind": "personal"}}) is None
    assert load_profile({**verified, "template_key": "../D04-02"}) is None
    assert (
        load_profile(
            {**verified, FLOW_VERIFICATION_METADATA: {"source_sha256": "0" * 64}}
        )
        is None
    )
    with pytest.raises(AppError, match="INVALID_STATE"):
        load_profile(verified)


def test_invalid_registered_profile_fails_with_a_clean_application_error(
    tmp_path, monkeypatch
):
    definition = _verified_definition()
    source_sha256 = definition[FLOW_VERIFICATION_METADATA]["source_sha256"]
    layout_directory = tmp_path / "layouts"
    layout_directory.mkdir()
    (layout_directory / "D04-02.json").write_text(
        json.dumps(
            {
                "source_sha256": source_sha256,
                "hidden_columns": {"b_documents": ["missing-column"]},
            }
        )
    )
    monkeypatch.setattr(server_print_layout, "_LAYOUT_DIRECTORY", layout_directory)

    with pytest.raises(AppError, match="INVALID_STATE"):
        load_profile(definition)


def test_flow_output_snapshot_uses_the_verified_profile_during_pdf_render(monkeypatch):
    from app.modules.report import flow_pdf, service

    definition = _verified_definition()
    document = {
        "document_digest": "document-digest",
        "blocks": [],
        "print_layout": {"version": 1},
    }
    monkeypatch.setattr(
        service, "bind_flow_document", lambda *_args, **_kwargs: document
    )
    revision = {
        "id": "revision",
        "template_id": "template",
        "version_no": 2,
        "title": "Weekly investment",
        "body": {},
        "delivery_config": {"recipients": []},
        "owner_id": "owner",
        "owner_company_id": None,
        "expires_at": None,
    }
    original_revision = deepcopy(revision)
    snapshot = service._flow_output_snapshot(revision, "Author", definition, "review")
    assert isinstance(snapshot["print_profile"], PrintLayoutProfile)
    assert revision == original_revision
    expected_render_digest = digest(
        {
            "definition": definition["render_spec"],
            "renderer": "reportlab_reference_v4",
            "print_layout": document["print_layout"],
            "server_print_profile": snapshot["print_profile"].contract(),
        }
    )
    assert snapshot["render_spec_digest"] == expected_render_digest
    assert service._flow_render_spec_digest(
        definition, {"document_digest": "native-document"}, snapshot["print_profile"]
    ) == digest(
        {
            "definition": definition["render_spec"],
            "renderer": "reportlab_reference_v4",
            "server_print_profile": snapshot["print_profile"].contract(),
        }
    )
    assert snapshot["config_digest"] == service.flow_output_config_digest(
        revision, definition
    )
    assert snapshot["config_digest"] != digest(revision["delivery_config"])
    legacy_render_digest = digest(
        {
            "definition": definition["render_spec"],
            "renderer": "reportlab_reference_v2",
            "print_layout": document["print_layout"],
            "server_print_profile": snapshot["print_profile"].contract(),
        }
    )
    assert snapshot["config_digest"] != service._flow_output_config_digest(
        revision, document, legacy_render_digest, "review"
    )
    personal_snapshot = service._flow_output_snapshot(
        revision, "Author", definition, "personal_export"
    )
    assert personal_snapshot["config_digest"] == service._flow_output_config_digest(
        revision,
        document,
        personal_snapshot["render_spec_digest"],
        "personal_export",
    )
    assert personal_snapshot["config_digest"] != service._flow_output_config_digest(
        revision, document, legacy_render_digest, "personal_export"
    )

    observed = {}

    def render(_renderer, _title, _document, *, print_profile=None):
        observed["print_profile"] = print_profile
        return b"%PDF"

    monkeypatch.setattr(flow_pdf, "render", render)
    monkeypatch.setattr(service, "prepare_object", lambda _storage, data: data)
    app = SimpleNamespace(renderer=object(), storage=object())
    service.render_outputs(app, snapshot, snapshot["projections"])

    assert observed["print_profile"] == snapshot["print_profile"]


def test_unprofiled_flow_outputs_use_the_new_numeric_render_generation():
    from app.modules.report import service

    definition = {"render_spec": {"page": {"size": "A4"}}}
    document = {"document_digest": "document-digest", "blocks": []}

    assert service._flow_render_spec_digest(definition, document, None) == digest(
        {
            "definition": definition["render_spec"],
            "renderer": "reportlab_flow_v3",
        }
    )


def test_new_flow_pdf_job_key_avoids_completed_old_renderer_job(monkeypatch):
    from app.modules.report import service

    revision = {
        "id": "revision",
        "report_id": "report",
        "template_id": "template",
        "workflow_id": "workflow",
        "run_id": "run",
        "body": {"body_format": "template_data_v2"},
        "delivery_config": {"recipients": []},
        "owner_company_id": "company",
    }
    definition = {"render_spec": {}}
    old_completed_job_key = "prepare_pdf:revision:assignee-8"
    captured = {}

    class Store:
        def get(self, table, row_id):
            assert (table, row_id) == ("reports", "report")
            return {"latest_revision_id": "revision"}

    monkeypatch.setattr(service, "revision_access", lambda *_args, **_kwargs: revision)
    monkeypatch.setattr(service, "validate_recipients", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        service, "require_internal_company_review", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        service, "require_independent_review", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        service,
        "require_internal_flow_review",
        lambda *_args, **_kwargs: definition,
    )
    monkeypatch.setattr(
        service,
        "run_by_id",
        lambda *_args: {
            "owner_company_id": "company",
            "assignment_epoch": 8,
        },
    )
    monkeypatch.setattr(
        service,
        "flow_output_config_digest",
        lambda _revision, _definition, *, purpose: f"{purpose}-renderer-v3",
    )

    def register_job(*_args, effect_key=None, **_kwargs):
        assert effect_key != old_completed_job_key
        captured["effect_key"] = effect_key
        return {"id": "new-job", "status": "pending"}

    monkeypatch.setattr(service, "register_job", register_job)
    app = SimpleNamespace(
        config=SimpleNamespace(
            max_report_recipients=5,
            app_env="test",
            use_test_adapters=True,
        )
    )

    result = service.prepare_outputs(
        Store(),
        "author",
        {"expected_revision_id": "revision"},
        {"revision_id": "revision"},
        {},
        app,
    )

    assert result == {"job_id": "new-job", "status": "pending"}
    assert captured["effect_key"] == (
        "prepare_pdf:revision:review:review-renderer-v3:assignee-8"
    )


def test_flow_output_listing_hides_old_renderers_without_deleting_rows(monkeypatch):
    from app.modules.report import service

    revision = {
        "id": "revision",
        "body": {"body_format": "template_data_v2"},
    }
    stored_rows = [
        {"id": "old-review", "config_digest": "review-v2"},
        {"id": "current-review", "config_digest": "review-v3"},
        {"id": "old-personal", "config_digest": "personal_export-v2"},
        {"id": "current-personal", "config_digest": "personal_export-v3"},
    ]

    class OutputStore:
        def rows(self, table, **filters):
            assert (table, filters) == (
                "report_outputs",
                {"revision_id": "revision"},
            )
            return list(stored_rows)

    monkeypatch.setattr(service, "revision_access", lambda *_args, **_kwargs: revision)
    monkeypatch.setattr(service, "flow_definition", lambda *_args: {})
    monkeypatch.setattr(
        service,
        "flow_output_config_digest",
        lambda _revision, _definition, *, purpose: f"{purpose}-v3",
    )
    monkeypatch.setattr(service, "output_dto", lambda _u, row: row)
    monkeypatch.setattr(service, "page", lambda rows, _query: {"items": rows})

    result = service.list_outputs(
        OutputStore(),
        "author",
        {},
        {"revision_id": "revision"},
        {},
        SimpleNamespace(),
    )

    assert [row["id"] for row in result["items"]] == [
        "current-review",
        "current-personal",
    ]
    assert [row["id"] for row in stored_rows] == [
        "old-review",
        "current-review",
        "old-personal",
        "current-personal",
    ]


def test_existing_pending_review_keeps_its_linked_renderer_output(monkeypatch):
    from app.modules.review import service as review_service

    old_output = {
        "id": "existing-output",
        "file_ref_id": "frozen-file-ref",
        "config_digest": "old-output-cache-key",
        "render_spec_digest": "old-renderer",
    }

    class LinkedOutputStore:
        def rows(self, table, **filters):
            assert table == "review_request_outputs"
            assert filters == {"review_request_id": "existing-review"}
            return [{"output_id": old_output["id"]}]

    monkeypatch.setattr(
        review_service,
        "output_by_id",
        lambda _store, output_id: old_output if output_id == old_output["id"] else None,
    )

    assert review_service.output_rows(
        LinkedOutputStore(), {"id": "existing-review"}
    ) == [old_output]

    revision = {
        "id": "revision",
        "report_id": "report",
        "run_id": "run",
        "owner_id": "owner",
        "template_id": None,
        "delivery_config": {"recipients": []},
    }
    request = {
        "id": "existing-review",
        "status": "pending",
        "config_digest": digest(revision["delivery_config"]),
    }
    report = {"latest_revision_id": "revision"}
    monkeypatch.setattr(
        review_service,
        "review_access",
        lambda *_args, **_kwargs: (request, revision, report),
    )
    monkeypatch.setattr(review_service, "dirty", lambda *_args: False)
    monkeypatch.setattr(review_service, "active_slot_for_run", lambda *_args: True)
    monkeypatch.setattr(
        review_service,
        "run_by_id",
        lambda *_args: {"status": "review_pending"},
    )
    monkeypatch.setattr(review_service, "check_config", lambda *_args, **_kwargs: None)

    approved_context = review_service.approval_context(
        LinkedOutputStore(),
        "reviewer",
        {
            "expected_revision_id": "revision",
            "expected_config_digest": request["config_digest"],
        },
        {"review_id": "existing-review"},
        SimpleNamespace(),
        lock=False,
    )

    assert approved_context[3] == [old_output]
