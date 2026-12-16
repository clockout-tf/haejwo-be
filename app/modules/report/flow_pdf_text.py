"""검증된 Noto 텍스트와 독립 블록의 인라인 PDF 조판."""

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph, Spacer

from app.core.exceptions import require
from app.modules.report.renderer import PdfRenderer

ALIGN = {"left": TA_LEFT, "right": TA_RIGHT, "center": TA_CENTER, "justify": TA_JUSTIFY}


def paragraph(
    renderer: PdfRenderer,
    text: str,
    style: dict,
    *,
    heading: bool = False,
    keep_with_next: bool = False,
) -> Paragraph:
    font_size = style.get("font_size_pt", 12 if heading else 10)
    bold = style.get("bold", heading)
    require(
        not style.get("italic"),
        "INVALID_CONTENT",
        422,
        "출력에서 기울임 글꼴을 지원하지 않습니다.",
    )
    return renderer.paragraph(
        text,
        ParagraphStyle(
            "flow",
            fontName="NotoSansKRBold" if bold else "NotoSansKR",
            fontSize=font_size,
            leading=font_size * style.get("line_height", 1.35),
            spaceAfter=style.get("space_after_pt", 5),
            keepWithNext=keep_with_next,
            alignment=ALIGN[style.get("text_align", "left")],
            textColor=colors.HexColor(style.get("foreground", "#202124")),
            backColor=colors.HexColor(style["background"])
            if "background" in style
            else None,
            wordWrap="CJK",
        ),
    )


def field_paragraphs(
    renderer: PdfRenderer,
    text: str,
    style: dict,
    *,
    heading: bool = False,
    label: str = "",
    label_style: dict | None = None,
):
    """Add spacing only between explicitly separated nonempty paragraphs."""

    def make_paragraph(content: str, paragraph_style: dict, *, first: bool):
        if first and label_style is not None:
            result = inline_paragraph(
                renderer,
                [
                    {"text": label.rstrip() + " ", "style": label_style},
                    {"text": content, "style": paragraph_style},
                ],
                paragraph_style,
            )
            result.style.keepWithNext = heading
            return result
        return paragraph(
            renderer, content, paragraph_style, heading=heading, keep_with_next=heading
        )

    combined = f"{label.rstrip()} {text}" if label_style is not None else text
    gap = style.get("paragraph_gap_pt", 0)
    first_style = style.get("first_paragraph_style")
    parts = text.split("\n")
    combined_parts = combined.split("\n")
    if not first_style and (
        not gap or sum(bool(part.strip()) for part in combined_parts) < 2
    ):
        return [make_paragraph(text, style, first=True)]
    leading = style.get("font_size_pt", 12 if heading else 10) * style.get(
        "line_height", 1.35
    )
    result = []
    first_content = True
    for index, part in enumerate(parts):
        if not combined_parts[index].strip():
            if index < len(parts) - 1:
                result.append(Spacer(1, leading))
            continue
        has_next = any(item.strip() for item in combined_parts[index + 1 :])
        paragraph_style = {
            **style,
            **((first_style or {}) if first_content else {}),
            "space_after_pt": gap if has_next else style.get("space_after_pt", 5),
        }
        result.append(make_paragraph(part, paragraph_style, first=first_content))
        first_content = False
    return result


def inline_paragraph(
    renderer: PdfRenderer, blocks: list[dict], style: dict
) -> Paragraph:
    parts = []
    for block in blocks:
        segment = paragraph(
            renderer, block["text"], {**style, **block.get("style", {})}
        )
        markup = segment.text
        # Preserve explicitly authored separator spaces at block boundaries.
        text = block["text"]
        leading = len(text) - len(text.lstrip(" "))
        trailing = len(text) - len(text.rstrip(" "))
        if leading + trailing >= len(text):
            markup = "&#160;" * len(text)
        else:
            markup = "&#160;" * leading + markup.strip(" ") + "&#160;" * trailing
        segment_style = segment.style
        parts.append(
            f'<font name="{segment_style.fontName}" size="{segment_style.fontSize}" '
            f'color="{segment_style.textColor.hexval()}">{markup}</font>'
        )
    base = paragraph(renderer, "", style).style
    base.leading = max(
        [
            base.leading,
            *(
                paragraph(
                    renderer, "", {**style, **block.get("style", {})}
                ).style.leading
                for block in blocks
            ),
        ]
    )
    return Paragraph("".join(parts), base)
