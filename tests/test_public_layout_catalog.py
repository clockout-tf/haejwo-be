"""Every active public form can opt into its own frozen source layout."""

import json
from copy import deepcopy
from pathlib import Path

from app.core.contracts import digest
from app.core.template_payload import FLOW_VERIFICATION_METADATA, public_template_schema
from app.modules.report import public_print_layout
from app.modules.report.domain_calculations import PUBLIC_DOMAINS

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {"D01-01", "D01-03", "D02-01", "D04-06", "D12-01"}


def test_all_thirty_active_forms_have_source_layout_and_form_fingerprints():
    expected = set(PUBLIC_DOMAINS)
    assert len(expected) == 30
    assert set(public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES) == expected
    assert set(public_print_layout.PUBLIC_LAYOUT_FORM_HASHES) == expected
    assert not expected & EXCLUDED


def test_all_thirty_source_profiles_resolve_their_actual_declared_blocks():
    for key in PUBLIC_DOMAINS:
        definition = json.loads(
            (ROOT / "tests/fixtures/reports" / (key + "-definition.json")).read_text()
        )
        definition[FLOW_VERIFICATION_METADATA] = {
            "source_sha256": public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES[key],
            "definition_sha256": digest(public_template_schema(definition)),
        }
        original = deepcopy(definition)
        profile = public_print_layout.load_profile(definition)
        assert profile and profile["rows"], key
        assert definition == original, (
            "Loading a layout must not mutate a stored definition"
        )
        assert (
            public_print_layout.load_profile(
                {**definition, "owner": {"kind": "personal"}}
            )
            is None
        )
