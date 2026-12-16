"""Every active public form can opt into its own frozen source layout."""

import json
from copy import deepcopy
from pathlib import Path

from app.core.contracts import digest
from app.core.template_payload import (
    FLOW_VERIFICATION_METADATA,
    approved_template_definition_payload,
    public_template_schema,
)
from app.modules.report import public_print_layout
from app.modules.report.domain_calculations import PUBLIC_DOMAINS
from app.use_cases.catalog_contract import (
    PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION,
    PUBLIC_CATALOG_TEMPLATE_KEYS,
    PUBLIC_CATALOG_V3_TEMPLATE_KEYS,
    catalog_manifest_supports_template,
)
from app.use_cases.default_catalog import _read_public_catalog

ROOT = Path(__file__).resolve().parents[1]
LAYOUT_DIRECTORY = ROOT / "app" / "use_cases" / "print_layouts"
EXCLUDED = {"D01-01", "D01-03", "D02-01", "D04-06", "D12-01"}


def test_all_thirty_active_forms_have_source_layout_and_form_fingerprints():
    expected = set(PUBLIC_DOMAINS)
    assert len(expected) == 30
    assert set(public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES) == expected
    assert set(public_print_layout.PUBLIC_LAYOUT_FORM_HASHES) == expected
    assert not expected & EXCLUDED


def test_catalog_releases_accept_only_their_approved_template_versions():
    version_1_manifest = PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[1]
    version_2_manifest = PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[2]
    version_3_manifest = PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[3]

    assert len(PUBLIC_CATALOG_TEMPLATE_KEYS) == 30
    assert len(PUBLIC_CATALOG_V3_TEMPLATE_KEYS) == 9
    assert PUBLIC_CATALOG_TEMPLATE_KEYS == set(PUBLIC_DOMAINS)
    for template_key in PUBLIC_CATALOG_TEMPLATE_KEYS:
        version_3 = 3 if template_key in PUBLIC_CATALOG_V3_TEMPLATE_KEYS else 2
        assert catalog_manifest_supports_template(version_1_manifest, template_key, 1)
        assert catalog_manifest_supports_template(version_2_manifest, template_key, 2)
        assert catalog_manifest_supports_template(
            version_3_manifest, template_key, version_3
        )
        assert not catalog_manifest_supports_template(
            version_2_manifest, template_key, 3
        )
        assert not catalog_manifest_supports_template(
            version_3_manifest,
            template_key,
            2 if version_3 == 3 else 3,
        )

    assert not catalog_manifest_supports_template("0" * 64, "D04-01", 3)
    assert not catalog_manifest_supports_template(version_3_manifest, "D99-99", 2)
    assert not catalog_manifest_supports_template(version_3_manifest, [], 2)
    assert not catalog_manifest_supports_template(version_3_manifest, "D04-01", True)
    assert catalog_manifest_supports_template(version_3_manifest, "D04-01", None)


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


def test_targeted_catalog_v3_profiles_load_without_replacing_v2_layouts():
    manifest_sha256, templates = _read_public_catalog()
    version_3 = [item for item in templates if item[2] == 3]
    assert len(version_3) == 9
    assert manifest_sha256 == PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[3]

    for definition, _, version, definition_sha256, source_sha256 in version_3:
        key = definition["template_key"]
        profile_data = json.loads(
            (LAYOUT_DIRECTORY / "versions/3" / f"{key}.json").read_text()
        )
        assert profile_data["definition_sha256"] == digest(
            public_template_schema(definition)
        )
        registered = {
            **definition,
            FLOW_VERIFICATION_METADATA: {
                "definition_sha256": definition_sha256,
                "public_definition_sha256": digest(public_template_schema(definition)),
                "source_sha256": source_sha256,
                "print_layout_sha256": digest(profile_data["print_layout"]),
                "catalog_manifest_sha256": manifest_sha256,
                "registration_source": "default_catalog",
            },
        }
        assert (
            public_print_layout.load_profile(registered, version=version)
            == (profile_data["print_layout"])
        )

    legacy_definition = next(
        definition
        for definition, *_ in version_3
        if definition["template_key"] == "D03-01"
    )
    legacy_profile = json.loads((LAYOUT_DIRECTORY / "restored/D03-01.json").read_text())
    legacy_definition[FLOW_VERIFICATION_METADATA] = {
        "definition_sha256": digest(
            approved_template_definition_payload(legacy_definition)
        ),
        "public_definition_sha256": digest(public_template_schema(legacy_definition)),
        "source_sha256": public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES["D03-01"],
        "print_layout_sha256": digest(legacy_profile["print_layout"]),
        "catalog_manifest_sha256": PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[2],
        "registration_source": "default_catalog",
    }
    assert (
        public_print_layout.load_profile(legacy_definition, version=2)
        == (legacy_profile["print_layout"])
    )


def test_v3_presentation_policies_cover_the_requested_template_fixes():
    def profile(key):
        return json.loads(
            (LAYOUT_DIRECTORY / "versions/3" / f"{key}.json").read_text()
        )["print_layout"]

    d03 = profile("D03-01")
    metric_guide_header = next(
        row["header_left_text"]
        for row in d03["rows"]
        if "source_p03_t0003" in row["regions"][0]["block_ids"]
    )
    assert metric_guide_header == "FINANCIAL ANALYTICS / METRIC GUIDE"
    assert d03["header_text"] == "FINANCIAL ANALYTICS / PERIOD REVIEW"
    assert d03["block_styles"]["source_p03_t0003"]["space_after_pt"] == 6
    assert d03["tables"]["annual_kpis"]["suppress_header"] is True
    shaded_ids = {
        "source_p03_t0006",
        "source_p03_t0007",
        "source_p03_t0010",
        "source_p03_t0011",
        "source_p03_t0012",
        "source_p03_t0015",
        "source_p03_t0016",
        "source_p03_t0019",
        "source_p03_t0020",
        "source_p03_t0023",
        "source_p03_t0024",
    }
    shaded_regions = [
        region
        for row in d03["rows"]
        for region in row["regions"]
        if set(region["block_ids"]) & shaded_ids
    ]
    assert len(shaded_regions) == 10
    assert {
        block_id for region in shaded_regions for block_id in region["block_ids"]
    } == shaded_ids
    assert all(
        region["background"] == "#F1F6F7" and region["padding_pt"] == 6.5
        for region in shaded_regions
    )

    for key in ("D04-01", "D04-02"):
        definition = json.loads(
            (ROOT / "app/data/default_catalog/public" / f"{key}.json").read_text()
        )
        count_block = "document_count" if key == "D04-01" else "b_document_count"
        assert (
            next(
                block["display_unit_label"]
                for block in definition["document_spec"]["blocks"]
                if block["id"] == count_block
            )
            == "건"
        )
    d04_01 = profile("D04-01")
    assert (
        d04_01["block_styles"]["source_p01_t0022"]["border_bottom_space_before_pt"] == 8
    )
    for key in ("D04-02", "D04-03", "D04-04", "D04-05"):
        first_separator = next(
            row["rule_before"]["space_after_pt"]
            for row in profile(key)["rows"]
            if "rule_before" in row
        )
        assert first_separator >= 8

    d06 = profile("D06-01")["charts"]
    for chart_id in ("chart_3_0", "chart_3_1"):
        assert d06[chart_id]["show_value_labels"] is True
        assert d06[chart_id]["highlight_max_policy"] == "first_positive"
        assert d06[chart_id]["highlight_max_color"] == "#006E70"

    d08 = profile("D08-03")
    cards = [
        region
        for row in d08["rows"]
        for region in row["regions"]
        if set(region["block_ids"]) & {"source_p01_t0008", "source_p01_t0021"}
    ]
    assert len(cards) == 2
    for field in (
        "background",
        "min_height_pt",
        "padding_pt",
        "corner_radius_pt",
        "left_rule_color",
        "left_rule_width_pt",
    ):
        assert cards[0][field] == cards[1][field]
    assert cards[0]["block_ids"] == ["source_p01_t0008", "summary_recommendation"]
    assert cards[1]["block_ids"] == ["source_p01_t0021", "detection_rule"]
    for field in ("space_after_pt", "foreground", "font_size_pt", "bold"):
        assert (
            d08["block_styles"]["source_p01_t0008"][field]
            == d08["block_styles"]["source_p01_t0021"][field]
        )
    for field in ("space_after_pt", "foreground", "font_size_pt", "line_height"):
        assert (
            d08["block_styles"]["summary_recommendation"][field]
            == d08["block_styles"]["detection_rule"][field]
        )

    assert profile("D11-01")["charts"]["service_composition"]["legend_inset_pt"] == 12


def test_d03_metric_definition_regions_keep_cell_background_and_padding():
    from app.modules.report.flow_pdf import _region_row
    from app.modules.report.renderer import PdfRenderer

    definition = json.loads(
        (ROOT / "app/data/default_catalog/public/D03-01.json").read_text()
    )
    profile = json.loads((LAYOUT_DIRECTORY / "versions/3/D03-01.json").read_text())[
        "print_layout"
    ]
    cell_ids = {"source_p03_t0006", "source_p03_t0007"}
    source_cells = [
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] in cell_ids
    ]
    assert len(source_cells) == 2
    assert all(block["kind"] == "fixed" for block in source_cells)
    blocks = {
        block["id"]: {**block, "title": "", "level": "paragraph", "style": {}}
        for block in source_cells
    }
    row = next(
        row
        for row in profile["rows"]
        if cell_ids
        & {block_id for region in row["regions"] for block_id in region["block_ids"]}
    )
    renderer = PdfRenderer(
        str(ROOT / "app/fonts/NotoSansKR-Regular.ttf"),
        str(ROOT / "app/fonts/NotoSansKR-Bold.ttf"),
    )

    rendered = list(_region_row(renderer, blocks, 450, profile, row))
    regions = rendered[0].regions

    assert len(regions) == 2
    assert all(region.background == "#F1F6F7" for region in regions)
    assert all(region.padding == 6.5 for region in regions)
    assert all(region.content_width < region.width for region in regions)
