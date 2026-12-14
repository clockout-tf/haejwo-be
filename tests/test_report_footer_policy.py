"""Every newly rendered page has a separated source and page number."""

from tests.test_flow_print_layout import _document, _render


def test_wrapped_source_and_page_numbers_stay_below_rule_on_every_page():
    document = _document(line_count=35, row_count=100)
    document["print_layout"].update(
        footer_text="SOURCESTART " + " ".join(["source-file"] * 18) + " SOURCEEND",
        footer_align="right",
        page_number_format="page_total",
        footer_style={"border_style": "none", "font_size_pt": 8},
    )
    with _render(document) as pdf:
        assert len(pdf.pages) >= 2
        for number, page in enumerate(pdf.pages, 1):
            words = page.extract_words()
            source = next(word for word in words if word["text"] == "SOURCESTART")
            end = next(word for word in words if word["text"] == "SOURCEEND")
            page_number = next(word for word in words if word["text"] == f"{number:02}")
            assert f"{number:02} / {len(pdf.pages):02}" in page.extract_text()
            footer_rules = [
                line for line in page.lines if line["width"] > 400 and line["top"] > 700
            ]
            assert len(footer_rules) == 1
            rule = footer_rules[0]["top"]
            assert source["x0"] < 70
            assert page_number["x0"] > 500
            assert source["top"] > rule and end["top"] > rule
            assert page_number["top"] > rule
            assert end["bottom"] < page.height - 5
            body_words = [
                word for word in words if word["text"].startswith(("row-", "text-"))
            ]
            assert all(word["bottom"] < rule for word in body_words)
