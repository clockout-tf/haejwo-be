"""D11 source values remain readable in their intended print regions."""

import json
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pdfplumber
import pytest

from app.core.template_payload import FLOW_PRINT_LAYOUT
from app.modules.report.bound_document import bind
from app.modules.report.flow_body import empty_layout
from app.modules.report.flow_pdf import render
from app.modules.report.flow_print_layout import validate_profile
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


@pytest.mark.parametrize("template_key", ["D11-01", "D11-03"])
def test_d11_print_preserves_facts_and_readable_source_data(template_key):
    root = Path(__file__).resolve().parents[1]
    definition = json.loads(
        (root / f"tests/fixtures/reports/{template_key}-definition.json").read_text()
    )
    profile = json.loads(
        (root / f"app/use_cases/print_layouts/{template_key}.json").read_text()
    )["print_layout"]
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    body = {"layout_patch": empty_layout(), "data": deepcopy(definition["sample_data"])}
    original = deepcopy(body)
    document = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=False,
    )
    pdf = render(PdfRenderer(*pdf_font_paths()), definition["title"], document)
    assert body == original
    with pdfplumber.open(BytesIO(pdf)) as output:
        first_page = output.pages[0].extract_text()
        if template_key == "D11-01":
            assert "일별 비용 추이" in first_page
            assert "일별 비용" in first_page
        else:
            assert "standard 스토리지" in first_page
            assert "Dev·Stage EC2·DB 가정률" in first_page
            assert "가정 적용 후 비용" in first_page
