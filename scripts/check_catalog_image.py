"""Verify that the runtime image contains approved catalog assets only."""

import json
import os
from hashlib import sha256
from pathlib import Path

from app.core.contracts import digest
from app.core.template_payload import approved_template_definition_payload

public_directory = Path("/app/app/data/default_catalog/public")
manifest = json.loads((public_directory / "catalog.json").read_text())
templates = manifest["templates"]
assert len(templates) == 30
expected_public_files = {"catalog.json"}
for template in templates:
    definition_path = public_directory / template["definition_file"]
    source_path = public_directory / template["source_file"]
    assert definition_path.is_file(), definition_path
    assert source_path.is_file(), source_path
    definition = json.loads(definition_path.read_text())
    assert (
        digest(approved_template_definition_payload(definition))
        == template["definition_sha256"]
    )
    assert sha256(source_path.read_bytes()).hexdigest() == template["source_sha256"]
    expected_public_files.update({definition_path.name, source_path.name})
assert {path.name for path in public_directory.iterdir() if path.is_file()} == (
    expected_public_files
)

native_directory = Path("/app/docs/approved_report_templates")
native_keys = {
    "weekly_report",
    "periodic_report",
    "meeting_minutes",
    "expense_approval",
}
assert {path.stem for path in (native_directory / "definitions").glob("*.json")} == (
    native_keys
)
assert {path.stem for path in native_directory.glob("*.md")} == {
    "01_weekly_report",
    "02_periodic_report",
    "03_meeting_minutes",
    "04_expense_approval",
}
assert {path.stem for path in native_directory.glob("*.docx")} == {
    "01_weekly_report",
    "02_periodic_report",
    "03_meeting_minutes",
    "04_expense_approval",
}

for relative_path in json.loads(os.environ["HAEJWO_DOCKER_CONTEXT_PROBES"]):
    assert not (Path("/app") / relative_path).exists(), relative_path
