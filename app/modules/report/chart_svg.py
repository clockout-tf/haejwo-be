"""Export the PDF chart Drawing as a font-independent vector image for the UI."""

from html import unescape
from xml.etree import ElementTree as ET

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.ttLib import TTFont
from reportlab.graphics import renderSVG
from reportlab.graphics.shapes import Drawing

from app.core.exceptions import require

SVG = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG)


def _style_values(text: str) -> dict[str, str]:
    return {
        key.strip(): value.strip()
        for part in text.split(";")
        if ":" in part
        for key, value in [part.split(":", 1)]
    }


def _append_glyphs(
    target: ET.Element,
    definitions: ET.Element,
    text: str,
    font: TTFont,
    family: str,
    references: dict[tuple[str, str], str],
) -> None:
    cmap, glyph_set = font.getBestCmap(), font.getGlyphSet()
    require(
        all(ord(character) in cmap for character in text),
        "INVALID_CONTENT",
        422,
        "차트의 출력 글꼴에서 지원하지 않는 문자가 있습니다.",
    )
    cursor = 0
    for character in text:
        glyph = cmap[ord(character)]
        key = family, glyph
        if key not in references:
            pen = SVGPathPen(glyph_set)
            glyph_set[glyph].draw(pen)
            identifier = "glyph" + str(len(references))
            references[key] = identifier
            ET.SubElement(
                definitions,
                f"{{{SVG}}}path",
                {"id": identifier, "d": pen.getCommands()},
            )
        ET.SubElement(
            target,
            f"{{{SVG}}}use",
            {"href": "#" + references[key], "transform": f"translate({cursor},0)"},
        )
        cursor += font["hmtx"].metrics[glyph][0]


def _outline_text(
    root: ET.Element, fonts: dict[str, TTFont], definitions: ET.Element
) -> list[str]:
    references: dict[tuple[str, str], str] = {}
    labels = []
    for parent in list(root.iter()):
        for node in list(parent):
            if node.tag != f"{{{SVG}}}text":
                continue
            style = _style_values(node.get("style", ""))
            family = style["font-family"]
            require(family in fonts, "INVALID_CONTENT", 422)
            font = fonts[family]
            # ReportLab escapes text before putting it in an XML text node.
            # Decode that one extra layer as literal glyphs, never as markup.
            text = unescape(node.text or "")
            labels.append(text)
            x, y = float(node.get("x")), float(node.get("y"))
            group = ET.Element(
                f"{{{SVG}}}g",
                {
                    "style": node.get("style", ""),
                    # ReportLab 5.1 truncates this SVG translation to an integer.
                    "transform": f"translate(0,{2 * y}) scale(1,-1)",
                },
            )
            scale = (
                float(style["font-size"].removesuffix("px")) / font["head"].unitsPerEm
            )
            baseline = ET.SubElement(
                group,
                f"{{{SVG}}}g",
                {"transform": f"translate({x},{y}) scale({scale},-{scale})"},
            )
            _append_glyphs(baseline, definitions, text, font, family, references)
            parent.insert(list(parent).index(node), group)
            parent.remove(node)
    return labels


def drawing_to_svg(drawing: Drawing, font_paths: tuple[str, str]) -> str:
    """Use the PDF's Noto outlines without modifying its Drawing or source values."""
    root = ET.fromstring(renderSVG.drawToString(drawing))
    root.set("viewBox", f"0 0 {drawing.width} {drawing.height}")
    definitions = ET.SubElement(root, f"{{{SVG}}}defs")
    with TTFont(font_paths[0]) as regular, TTFont(font_paths[1]) as bold:
        labels = _outline_text(
            root, {"NotoSansKR": regular, "NotoSansKRBold": bold}, definitions
        )
    root.find(f"{{{SVG}}}title").text = " / ".join(labels)
    content = ET.tostring(root, encoding="unicode")
    require(len(content) <= 2_000_000, "INVALID_CONTENT", 422)
    return content
