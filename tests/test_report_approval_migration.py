"""기존 개인 보고서·승인본이 회사 소유권 이관에서도 변하지 않는지 확인한다."""

import importlib.util
import sys
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from reportlab.pdfgen import canvas

from app.core.contracts import digest
from app.core.template_payload import FLOW_VERIFICATION_METADATA, public_template_schema
from app.platform.database import store
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage, read_ref
from scripts.seed import seed


def _legacy_approval(u, ids, pdf):
    workflow = u.add("workflows", owner_id=ids["author"], start_key="legacy-approved")
    run = u.add(
        "workflow_runs",
        owner_id=ids["author"],
        workflow_id=workflow["id"],
        kind="manual",
        status="approved",
        template_id=ids["template"],
        settings_snapshot={},
        period_start=u.timestamp - timedelta(days=7),
        period_end=u.timestamp,
        state_version=1,
    )
    report = u.add(
        "reports",
        owner_id=ids["author"],
        workflow_id=workflow["id"],
        known_max_version=1,
        state_version=1,
    )
    revision = u.add(
        "report_revisions",
        owner_id=ids["author"],
        workflow_id=workflow["id"],
        run_id=run["id"],
        report_id=report["id"],
        version_no=1,
        title="기존 승인 보고서",
        body={"sections": [], "followups": []},
        template_id=ids["template"],
        source_refs=[],
        delivery_config={"recipients": [], "attachment_ref_ids": []},
        model_meta={"legacy": True},
        created_by=ids["author"],
    )
    u.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
    blob = u.add(
        "file_blobs",
        sha256=sha256(pdf).hexdigest(),
        size_bytes=len(pdf),
        object_key="legacy-approved.pdf",
        state="available",
    )
    ref = u.add(
        "file_refs",
        owner_id=ids["author"],
        blob_id=blob["id"],
        kind="report_output",
        resource_id=revision["id"],
        filename="legacy-approved.pdf",
        media_type="application/pdf",
    )
    output = u.add(
        "report_outputs",
        revision_id=revision["id"],
        audience_key="full",
        file_ref_id=ref["id"],
        config_digest=digest(revision["delivery_config"]),
        output_format="pdf",
        author_name="legacy author",
    )
    review = u.add(
        "review_requests",
        revision_id=revision["id"],
        workflow_id=workflow["id"],
        reviewer_id=ids["reviewer"],
        status="approved",
        assigned_at=u.timestamp,
        requested_at=u.timestamp,
        decided_at=u.timestamp,
        config_digest=output["config_digest"],
    )
    snapshot = {"body": revision["body"], "output_ids": [str(output["id"])]}
    approval = u.add(
        "approvals",
        review_request_id=review["id"],
        revision_id=revision["id"],
        reviewer_id=ids["reviewer"],
        approved_at=u.timestamp,
        snapshot=snapshot,
        snapshot_sha256=digest(snapshot),
    )
    approved_file = u.add(
        "approval_files",
        approval_id=approval["id"],
        file_ref_id=ref["id"],
        output_id=output["id"],
        audience_key="full",
        role="pdf",
        frozen_sha256=blob["sha256"],
        frozen_size=len(pdf),
    )
    return {
        name: {
            key: str(value) if isinstance(value, UUID) else value
            for key, value in u.get(name, row["id"]).items()
        }
        for name, row in (
            ("workflows", workflow),
            ("workflow_runs", run),
            ("reports", report),
            ("report_revisions", revision),
            ("file_blobs", blob),
            ("file_refs", ref),
            ("report_outputs", output),
            ("review_requests", review),
            ("approvals", approval),
            ("approval_files", approved_file),
        )
    }


def test_0019_기존_보고서와_승인_PDF는_전체_DB_이관에서_원문과_해시를_보존한다(
    postgres_database_url, monkeypatch, tmp_path
):
    engine = create_engine(postgres_database_url)
    source = Path(__file__).parent / "fixtures/migration_0012/schema.py"
    spec = importlib.util.spec_from_file_location("approval_legacy_schema", source)
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    config = AlembicConfig("alembic.ini")
    output = BytesIO()
    document = canvas.Canvas(output, invariant=True)
    document.drawString(50, 750, "Legacy approved report")
    document.save()
    pdf = output.getvalue()
    storage = LocalStorage(tmp_path)
    storage.put("legacy-approved.pdf", pdf)
    try:
        with monkeypatch.context() as historical:
            historical.setitem(sys.modules, "app.platform.database.schema", legacy)
            historical.setattr(store, "metadata", legacy.metadata)
            command.upgrade(config, "0012_document_tracking_success")
        command.upgrade(config, "0019_workflow_preference_index")
        tables = sa.MetaData()
        tables.reflect(bind=engine)
        with monkeypatch.context() as historical:
            historical.setattr(store, "metadata", tables)
            ids = seed(engine)
            with engine.begin() as connection:
                u = UnitOfWork(connection)
                original = _legacy_approval(u, ids, pdf)
                assert read_ref(u, storage, original["file_refs"]) == pdf
        command.upgrade(config, "0039_poc_owner_not_null")
        with engine.begin() as connection:
            templates = sa.Table(
                "report_templates", sa.MetaData(), autoload_with=connection
            )
            template = (
                connection.execute(
                    sa.select(templates).where(templates.c.id == ids["template"])
                )
                .mappings()
                .one()
            )
            legacy_metadata = {
                "definition_sha256": "a" * 64,
                "source_sha256": "b" * 64,
                "cases": [{"id": "fixture", "source_sha256": "b" * 64}],
            }
            legacy_schema = dict(template["schema"])
            legacy_schema["_flow_poc_verification"] = legacy_metadata
            old_private_keys = {
                "x-docx-mapping",
                "x-report-body-schema",
                "x-report-approval-schema",
                "x-user-authored-sections",
                "_flow_poc_verification",
                "_flow_print_layout",
            }
            old_public_schema = {
                key: value
                for key, value in legacy_schema.items()
                if key not in old_private_keys
            }
            before_template = {
                key: str(value) if isinstance(value, UUID) else value
                for key, value in template.items()
            }
            before_template["schema"] = legacy_schema
            connection.execute(
                sa.update(templates)
                .where(templates.c.id == ids["template"])
                .values({"schema": legacy_schema})
            )
        command.upgrade(config, "head")
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            for name, previous in original.items():
                current = u.get(name, previous["id"])
                assert {key: current[key] for key in previous} == previous, name
            approval = u.get("approvals", original["approvals"]["id"])
            assert digest(approval["snapshot"]) == approval["snapshot_sha256"]
            assert approval["ownership_kind"] == "user"
            assert approval["ownership_user_id"] == ids["author"]
            ref = u.get("file_refs", original["file_refs"]["id"])
            assert read_ref(u, storage, ref) == pdf
            migrated_template = u.get("report_templates", ids["template"])
            migrated_schema = migrated_template["schema"]
            assert migrated_schema[FLOW_VERIFICATION_METADATA] == legacy_metadata
            assert "_flow_poc_verification" not in migrated_schema
            assert digest(public_template_schema(migrated_schema)) == digest(
                old_public_schema
            )
            assert {
                key: value
                for key, value in migrated_template.items()
                if key != "schema"
            } == {
                key: value for key, value in before_template.items() if key != "schema"
            }
        assert (
            sha256(storage.read("legacy-approved.pdf")).hexdigest()
            == original["file_blobs"]["sha256"]
        )
    finally:
        engine.dispose()
