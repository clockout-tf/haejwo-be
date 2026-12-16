"""실제 PDF의 반복 바닥글, 페이지 수, 구획 및 인라인 배치를 검증한다."""

from copy import deepcopy
from io import BytesIO

import pdfplumber
import pytest
from pypdf import PdfReader

from app.core.exceptions import AppError
from app.modules.report.flow_pdf import render
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def text_block(key, text):
    return dict(id=key, kind="fixed", title="", text=text, style={}, level="body")


def document(blocks, **layout):
    return {
        "page": dict(
            size="A4",
            orientation="portrait",
            margin_pt=42,
            header="",
            footer="",
            page_numbers=True,
        ),
        "blocks": blocks,
        "print_layout": {
            "show_section_rule": False,
            "header_style": {"border_style": "none"},
            "footer_style": {"border_style": "none"},
            **layout,
        },
    }


def output(doc):
    original = deepcopy(doc)
    data = render(PdfRenderer(*pdf_font_paths()), "배치 검증", doc)
    assert doc == original
    return data


def test_짧은_고정_번호는_명시적_구획과_간격으로_제목에_나란히_배치한다():
    number = {**text_block("number", "01"), "style": {"font_size_pt": 9}}
    doc = document(
        [number, text_block("heading", "연간 운영 지표")],
        rows=[
            {
                "gap_pt": 13.51,
                "regions": [
                    {"width_pct": 2.2, "block_ids": ["number"]},
                    {"width_pct": 97.8, "block_ids": ["heading"]},
                ],
            }
        ],
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        words = pdf.pages[0].extract_words()
        label = next(word for word in words if word["text"] == "01")
        heading = next(word for word in words if word["text"] == "연간")
        assert heading["x0"] > label["x1"] + 12
        assert abs(heading["top"] - label["top"]) < 6
    assert doc["blocks"][0]["text"] == "01"


@pytest.mark.parametrize(
    "kind,text", [("fixed", "WIDE_UNBREAKABLE_LABEL"), ("field", "01")]
)
def test_좁은_구획은_들어가지_않는_고정_문구와_가변_필드를_거절한다(kind, text):
    block = {**text_block("number", text), "kind": kind}
    doc = document(
        [block, text_block("body", "본문")],
        rows=[
            {
                "regions": [
                    {"width_pct": 2, "block_ids": ["number"]},
                    {"width_pct": 98, "block_ids": ["body"]},
                ]
            }
        ],
    )
    with pytest.raises(AppError):
        output(doc)


def test_바닥글_블록은_본문에서_제거되고_모든_쪽_하단에_반복된다():
    doc = document(
        [
            text_block("body", "본문입니다.\n" * 130),
            text_block("footer", "원본 자료명"),
        ],
        footer_block_ids=["footer"],
    )
    data = output(doc)
    with pdfplumber.open(BytesIO(data)) as pdf:
        assert len(pdf.pages) >= 3
        for page in pdf.pages:
            words = page.extract_words()
            footer = next(word for word in words if word["text"] == "원본")
            assert footer["top"] > page.height * 0.9
            assert page.extract_text().count("원본 자료명") == 1


@pytest.mark.parametrize("also_in_body", [False, True])
def test_running_header_fact_only_repeats_in_body_when_explicitly_placed(also_in_body):
    rows = [{"regions": [{"width_pct": 100, "block_ids": ["body"]}]}]
    if also_in_body:
        rows[0]["regions"][0]["block_ids"].insert(0, "month")
    doc = document(
        [text_block("month", "2026-12"), text_block("body", "본문")],
        header_right_text="2026-12",
        header_right_block_ids=["month"],
        rows=rows,
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        assert pdf.pages[0].extract_text().count("2026-12") == 1 + also_in_body


def test_오른쪽_바닥글과_페이지_번호가_겹치지_않는다():
    data = output(
        document(
            [text_block("body", "본문")],
            footer_text="지출결의서 |",
            footer_align="right",
        )
    )
    with pdfplumber.open(BytesIO(data)) as pdf:
        page = pdf.pages[0]
        chars = [char for char in page.chars if char["top"] > page.height * 0.9]
        number = next(char for char in chars if char["text"] == "1")
        divider = next(char for char in chars if char["text"] == "|")
        assert divider["x1"] + 4 < number["x0"]


@pytest.mark.parametrize("size", [8, 8.2, 18])
def test_페이지_번호는_바닥글_글자_크기와_색을_따르고_출처와_겹치지_않는다(size):
    doc = document(
        [text_block("body", "본문입니다.\n" * 70)],
        footer_text="자료출처가긴이름입니다 " * 15,
        footer_style={"font_size_pt": size, "foreground": "#516575"},
        page_number_format="padded_page_total",
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        for page in pdf.pages:
            number_chars = [
                char for char in page.chars if char["text"] in "0123456789/"
            ]
            source_chars = [
                char
                for char in page.chars
                if char["text"] == "다"
                and char["non_stroking_color"]
                == pytest.approx((81 / 255, 101 / 255, 117 / 255), abs=1e-5)
            ]
            assert number_chars and source_chars
            assert all(
                char["size"] == pytest.approx(size, abs=0.01) for char in number_chars
            )
            assert all(
                char["non_stroking_color"]
                == pytest.approx((81 / 255, 101 / 255, 117 / 255), abs=1e-5)
                for char in number_chars
            )
            assert max(char["x1"] for char in source_chars) + 4 < min(
                char["x0"] for char in number_chars
            )


def test_모든_쪽의_구분선_아래에_출처와_두자리_번호를_표시한다():
    data = output(
        document(
            [text_block("body", "긴 본문\n" * 150)],
            footer_text="원본 자료명",
            page_number_format="padded_page",
        )
    )
    with pdfplumber.open(BytesIO(data)) as pdf:
        assert len(pdf.pages) >= 3
        for index, page in enumerate(pdf.pages, 1):
            footer_words = [
                word for word in page.extract_words() if word["top"] > page.height * 0.9
            ]
            number = next(
                word for word in footer_words if word["text"] == f"{index:02}"
            )
            source = next(word for word in footer_words if word["text"] == "원본")
            rule = next(
                line
                for line in page.lines
                if line["top"] > page.height * 0.9 and line["width"] > page.width * 0.8
            )
            assert source["x0"] < page.width / 2 < number["x0"]
            assert rule["bottom"] < min(source["top"], number["top"])
            assert not any(word["text"] == "/" for word in footer_words)
            number_chars = [
                char
                for char in page.chars
                if char["top"] > page.height * 0.9 and char["text"].isdigit()
            ]
            assert all(
                char["size"] == pytest.approx(8, abs=0.01) for char in number_chars
            )


@pytest.mark.parametrize("number_bold", [False, True])
def test_페이지_번호_서체는_출처와_독립적으로_보존된다(number_bold):
    data = output(
        document(
            [text_block("body", "긴 본문\n" * 120)],
            footer_text="원본 자료",
            footer_style={"font_size_pt": 8, "foreground": "#415970", "bold": False},
            page_number_style={
                "font_size_pt": 10,
                "foreground": "#536C7C",
                "bold": number_bold,
            },
        )
    )
    with pdfplumber.open(BytesIO(data)) as pdf:
        assert len(pdf.pages) > 1
        for page in pdf.pages:
            footer = [c for c in page.chars if c["top"] > page.height * 0.9]
            number = [c for c in footer if c["text"].isdigit()]
            source = [
                c
                for c in footer
                if c["text"] in "원본자료"
                and c["non_stroking_color"]
                == pytest.approx((65 / 255, 89 / 255, 112 / 255), abs=1e-5)
            ]
            assert number and source
            assert all(("Bold" in c["fontname"]) == number_bold for c in number)
            assert all(c["size"] == pytest.approx(10, abs=0.01) for c in number)
            assert all(
                c["non_stroking_color"]
                == pytest.approx((83 / 255, 108 / 255, 124 / 255), abs=1e-5)
                for c in number
            )
            assert all("Bold" not in c["fontname"] for c in source)
            assert all(c["size"] == pytest.approx(8, abs=0.01) for c in source)
            assert max(c["x1"] for c in source) + 4 < min(c["x0"] for c in number)


def test_새_절의_오른쪽_머리말은_넘친_쪽에도_유지된다():
    doc = document(
        [text_block("first", "첫 번째 절"), text_block("second", "두 번째 절\n" * 100)],
        header_text="BRAND",
        header_right_text="01 / SUMMARY",
        rows=[
            {"regions": [{"width_pct": 100, "block_ids": ["first"]}]},
            {
                "page_break_before": True,
                "header_right_text": "02 / DETAILS",
                "regions": [{"width_pct": 100, "block_ids": ["second"]}],
            },
        ],
    )
    pdf = PdfReader(BytesIO(output(doc)))
    assert "01 / SUMMARY" in pdf.pages[0].extract_text()
    assert len(pdf.pages) >= 3
    assert all("02 / DETAILS" in page.extract_text() for page in pdf.pages[1:])


def test_독립_텍스트_블록을_인라인으로_합쳐도_값과_서식을_유지한다():
    doc = document(
        [
            text_block("label", "기간: "),
            text_block("value", "2026-12-12"),
            text_block("suffix", " / 원자료"),
        ],
        rows=[
            {
                "regions": [
                    {
                        "width_pct": 100,
                        "flow": "inline",
                        "block_ids": ["label", "value", "suffix"],
                    }
                ]
            }
        ],
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        words = pdf.pages[0].extract_words()
        values = [
            word for word in words if word["text"] in {"기간:", "2026-12-12", "원자료"}
        ]
        assert len(values) == 3
        assert (
            max(word["top"] for word in values) - min(word["top"] for word in values)
            < 1
        )


def test_긴_바닥글은_자동_줄바꿈하고_본문과_겹치지_않는다():
    doc = document(
        [
            text_block("body", "본문입니다.\n" * 150),
            text_block("footer", "긴원자료파일이름.csv / " * 35),
        ],
        footer_block_ids=["footer"],
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        for page in pdf.pages:
            words = page.extract_words()
            body = [word for word in words if word["text"] == "본문입니다."]
            footer = [word for word in words if "긴원자료" in word["text"]]
            assert footer
            if body:
                assert max(word["bottom"] for word in body) + 6 < min(
                    word["top"] for word in footer
                )


def test_인라인_블록은_사용자_문자열을_마크업으로_해석하지_않고_길면_줄바꿈한다():
    text = '<font color="red">17.25 & 원문</font> '
    doc = document(
        [text_block("literal", text * 40)],
        rows=[
            {
                "regions": [
                    {"width_pct": 100, "flow": "inline", "block_ids": ["literal"]}
                ]
            }
        ],
    )
    data = output(doc)
    assert "<font" in PdfReader(BytesIO(data)).pages[0].extract_text()
    with pdfplumber.open(BytesIO(data)) as pdf:
        chars = [
            char for page in pdf.pages for char in page.chars if char["text"].strip()
        ]
        assert max(char["x1"] for char in chars) <= 595.3 - 41
        assert len({round(char["top"]) for char in chars}) > 5


def test_원본_키커_뒤의_제목은_지정한_행에서_한번만_표시한다():
    doc = document(
        [
            text_block("kicker", "01 DATA PROFILE"),
            {**text_block("title", "원본 분석 보고서"), "level": "heading"},
            text_block("body", "본문입니다"),
        ],
        title_block_id="title",
        rows=[
            {"regions": [{"width_pct": 100, "block_ids": ["kicker"]}]},
            {"regions": [{"width_pct": 100, "block_ids": ["title"]}]},
            {
                "regions": [{"width_pct": 100, "block_ids": ["body"]}],
                "rule_before": {"color": "#336699", "width_pt": 0.8},
            },
        ],
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        text = pdf.pages[0].extract_text()
        assert text.count("원본 분석 보고서") == 1
        assert (
            text.index("01 DATA PROFILE")
            < text.index("원본 분석 보고서")
            < text.index("본문입니다")
        )
        assert any(abs(line["linewidth"] - 0.8) < 0.01 for line in pdf.pages[0].lines)


def test_구분선_뒤_선택_간격은_뒤따르는_내용에만_적용된다():
    def positions(gap):
        rule = {"color": "#336699", "width_pt": 0.8}
        if gap is not None:
            rule["space_after_pt"] = gap
        doc = document(
            [text_block("before", "이전내용"), text_block("after", "다음내용")],
            rows=[
                {"regions": [{"width_pct": 100, "block_ids": ["before"]}]},
                {
                    "regions": [{"width_pct": 100, "block_ids": ["after"]}],
                    "rule_before": rule,
                },
            ],
        )
        with pdfplumber.open(BytesIO(output(doc))) as pdf:
            page = pdf.pages[0]
            words = {word["text"]: word for word in page.extract_words()}
            line = next(
                line for line in page.lines if abs(line["linewidth"] - 0.8) < 0.01
            )
            return words["이전내용"]["top"], line["top"], words["다음내용"]["top"]

    default = positions(None)
    assert positions(0) == pytest.approx(default, abs=0.01)
    shifted = positions(7.25)
    assert shifted[:2] == pytest.approx(default[:2], abs=0.01)
    assert shifted[2] - default[2] == pytest.approx(7.25, abs=0.01)


def test_머리글_선_뒤_간격은_모든_쪽의_본문_시작에만_적용된다():
    def positions(gap):
        style = {"border_color": "#336699"}
        if gap is not None:
            style["space_after_pt"] = gap
        doc = document(
            [text_block("one", "firstbody"), text_block("two", "secondbody")],
            header_text="REPORT",
            header_style=style,
            rows=[
                {"regions": [{"width_pct": 100, "block_ids": ["one"]}]},
                {
                    "page_break_before": True,
                    "regions": [{"width_pct": 100, "block_ids": ["two"]}],
                },
            ],
        )
        with pdfplumber.open(BytesIO(output(doc))) as pdf:
            return [
                (
                    next(
                        line["top"]
                        for line in page.lines
                        if line["stroking_color"]
                        == pytest.approx((0.2, 0.4, 0.6), abs=1e-5)
                    ),
                    next(
                        word["top"]
                        for word in page.extract_words()
                        if word["text"] in {"firstbody", "secondbody"}
                    ),
                )
                for page in pdf.pages
            ]

    original = positions(None)
    explicit_default = positions(9)
    for previous, current in zip(original, explicit_default, strict=True):
        assert current == pytest.approx(previous, abs=0.01)
    shifted = positions(21)
    assert len(original) == len(shifted) == 2
    for previous, current in zip(original, shifted, strict=True):
        assert current[0] == pytest.approx(previous[0], abs=0.01)
        assert current[1] - previous[1] == pytest.approx(12, abs=0.01)


def test_명시적_브랜드_서식은_머리글_선_서식과_함께_적용된다():
    doc = document(
        [text_block("body", "본문")],
        header_text="INVESTLENS   RESEARCH",
        header_brand_style={"font_size_pt": 11, "foreground": "#164C49", "bold": True},
        header_style={"border_color": "#C9D8D5", "border_width_pt": 0.6},
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        chars = pdf.pages[0].chars
        brand = next(char for char in chars if char["text"] == "I")
        suffix = next(
            char for char in chars if char["text"] == "R" and char["x0"] > brand["x1"]
        )
        assert brand["size"] == pytest.approx(11)
        assert "Bold" in brand["fontname"]
        assert brand["non_stroking_color"] == pytest.approx(
            (22 / 255, 76 / 255, 73 / 255), abs=1e-5
        )
        assert suffix["size"] == pytest.approx(8)


def test_오른쪽_머리글이_있으면_기존_브랜드_미분리_동작을_유지한다():
    doc = document(
        [text_block("body", "본문")],
        header_text="INVESTLENS   RESEARCH",
        header_right_text="REPORT",
        header_brand_style={"font_size_pt": 11, "bold": True},
        header_style={"border_color": "#C9D8D5"},
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        brand = next(char for char in pdf.pages[0].chars if char["text"] == "I")
        assert brand["size"] == pytest.approx(8)
        assert "Regular" in brand["fontname"]


@pytest.mark.parametrize("brand", [False, True])
def test_긴_머리글을_실제_폭으로_줄바꿈하고_페이지_안에_표시한다(brand):
    left = "긴머리글자료확인" * (13 if brand else 15)
    right = "오른쪽머리글확인" * 15
    doc = document(
        [text_block("body", "본문")],
        header_text=("INVESTLENS   " if brand else "") + left,
        header_right_text="" if brand else right,
        header_brand_style={"font_size_pt": 11, "bold": True},
        header_style={"border_color": "#336699", "background": "#EEF5F2"},
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        page = pdf.pages[0]
        text = "".join((page.extract_text() or "").split())
        assert text.count("긴") == (13 if brand else 15)
        if not brand:
            assert text.count("오") == 15
        assert all(0 <= c["top"] and c["bottom"] <= page.height for c in page.chars)
        rule = next(
            line
            for line in page.lines
            if line["stroking_color"] == pytest.approx((0.2, 0.4, 0.6), abs=1e-5)
        )
        header_chars = [c for c in page.chars if c["text"] in "긴머리글자료확인오른쪽"]
        assert max(c["bottom"] for c in header_chars) < rule["top"]
        left_chars = [c for c in header_chars if brand or c["x0"] < page.width / 2]
        left_text = "".join(
            c["text"]
            for c in sorted(left_chars, key=lambda c: (round(c["top"], 1), c["x0"]))
        )
        assert left_text == left
        if not brand:
            right_chars = [c for c in header_chars if c["x0"] >= page.width / 2]
            right_text = "".join(
                c["text"]
                for c in sorted(
                    right_chars, key=lambda c: (round(c["top"], 1), c["x0"])
                )
            )
            assert right_text == right
        assert any(
            rect["top"] <= min(c["top"] for c in header_chars)
            and rect["bottom"] >= max(c["bottom"] for c in header_chars)
            for rect in page.rects
        )


def test_페이지별_긴_머리글은_해당_페이지에만_본문_공간을_확보한다():
    long_descriptor = "오른쪽머리글확인" * 15
    doc = document(
        [
            text_block("one", "firstbody"),
            text_block("two", "secondbody"),
            text_block("three", "thirdbody"),
        ],
        header_text="REPORT",
        header_right_text="SHORT",
        header_style={"border_color": "#336699"},
        rows=[
            {"regions": [{"width_pct": 100, "block_ids": ["one"]}]},
            {
                "page_break_before": True,
                "header_right_text": long_descriptor,
                "regions": [{"width_pct": 100, "block_ids": ["two"]}],
            },
            {
                "page_break_before": True,
                "header_right_text": "SHORT",
                "regions": [{"width_pct": 100, "block_ids": ["three"]}],
            },
        ],
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        assert len(pdf.pages) == 3
        rules = [
            next(
                line["top"]
                for line in page.lines
                if line["stroking_color"] == pytest.approx((0.2, 0.4, 0.6), abs=1e-5)
            )
            for page in pdf.pages
        ]
        assert rules[2] == pytest.approx(rules[0], abs=0.01)
        assert rules[1] > rules[0]
        text = "".join((pdf.pages[1].extract_text() or "").split())
        assert text.count("오") == 15
        assert all(
            0 <= c["top"] and c["bottom"] <= page.height
            for page in pdf.pages
            for c in page.chars
        )


def test_폭보다_긴_브랜드도_서식을_유지하며_줄바꿈한다():
    doc = document(
        [text_block("body", "본문")],
        header_text="각" * 100 + "   suffix",
        header_brand_style={"font_size_pt": 11, "bold": True, "foreground": "#164C49"},
        header_style={"border_color": "#336699"},
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        page = pdf.pages[0]
        chars = page.chars
        assert sum(char["text"] == "각" for char in chars) == 100
        assert all(0 <= char["top"] and char["bottom"] <= page.height for char in chars)
        assert "Bold" in next(
            char["fontname"] for char in chars if char["text"] == "각"
        )
        assert "suffix" in page.extract_text()


def test_한_줄이라도_페이지_위쪽에_맞지_않는_큰_머리글은_내려간다():
    doc = document(
        [text_block("body", "본문")],
        header_text="LARGE",
        header_style={
            "font_size_pt": 30,
            "border_color": "#336699",
            "background": "#EEF5F2",
        },
    )
    doc["page"]["margin_pt"] = 15
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        page = pdf.pages[0]
        assert "LARGE" in page.extract_text()
        header = [char for char in page.chars if char["text"] in "LARGE"]
        assert header and all(
            0 <= char["top"] and char["bottom"] <= page.height for char in header
        )


def test_빈_선택_작성값도_원본_예약_영역의_높이를_유지한다():
    blank = {**text_block("editable", ""), "kind": "field", "required_display": False}
    doc = document(
        [text_block("start", "시작"), blank, text_block("next", "다음절")],
        block_layouts={"editable": {"min_height_pt": 180}},
    )
    with pdfplumber.open(BytesIO(output(doc))) as pdf:
        words = pdf.pages[0].extract_words()
        start = next(word for word in words if word["text"] == "시작")
        following = next(word for word in words if word["text"] == "다음절")
        assert following["top"] - start["bottom"] >= 180


def test_원본_예약_영역보다_긴_작성값은_자연스럽게_다음_쪽으로_분할된다():
    body = {
        **text_block("editable", "긴 작성 문장\n" * 140 + "마지막확인문구"),
        "kind": "field",
        "required_display": True,
    }
    doc = document([body], block_layouts={"editable": {"min_height_pt": 60}})
    pdf = PdfReader(BytesIO(output(doc)))
    assert len(pdf.pages) >= 3
    assert "마지막확인문구" in pdf.pages[-1].extract_text()
    assert sum(page.extract_text().count("마지막확인문구") for page in pdf.pages) == 1


def test_구획별_왼쪽_머리글은_가변_추가쪽에_상속되고_명시적으로_비울_수_있다():
    doc = document(
        [
            text_block("intro", "첫 구획"),
            text_block("guide", "가변 지표 설명\n" * 130),
            text_block("end", "마지막 구획"),
        ],
        header_text="PERIOD REVIEW",
        header_right_text="SOURCE DATA",
        rows=[
            {"regions": [{"width_pct": 100, "block_ids": ["intro"]}]},
            {
                "page_break_before": True,
                "header_left_text": "METRIC GUIDE",
                "regions": [{"width_pct": 100, "block_ids": ["guide"]}],
            },
            {
                "page_break_before": True,
                "header_left_text": "",
                "regions": [{"width_pct": 100, "block_ids": ["end"]}],
            },
        ],
    )
    pages = PdfReader(BytesIO(output(doc))).pages
    assert len(pages) >= 4
    texts = [page.extract_text() for page in pages]
    assert "PERIOD REVIEW" in texts[0] and "METRIC GUIDE" not in texts[0]
    assert all(
        "METRIC GUIDE" in text and "PERIOD REVIEW" not in text for text in texts[1:-1]
    )
    assert "METRIC GUIDE" not in texts[-1] and "PERIOD REVIEW" not in texts[-1]
    assert all("SOURCE DATA" in text for text in texts)
