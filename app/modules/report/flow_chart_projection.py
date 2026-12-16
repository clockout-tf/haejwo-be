"""Add the PDF-equivalent vector chart to an audience-projected document."""

from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A4, LETTER

from app.core.exceptions import require
from app.modules.report.chart_svg import drawing_to_svg
from app.modules.report.flow_charts import _uses_compact_inline_bars, draw


def attach_chart_svgs(document: dict, font_paths: tuple[str, str]) -> dict:
    """Attach ephemeral chart art without changing the bound document digest."""
    profile = document.get("print_layout", {})
    page_width = _page_content_width(document, profile)
    top_level_blocks = document["blocks"]
    for block, width in _walk_blocks(top_level_blocks, page_width, profile):
        policy = profile.get("charts", {}).get(block["id"], {})
        if (
            block["kind"] != "chart"
            or (
                block["chart_kind"] == "inline_bars"
                and policy.get("render_mode")
                not in {"horizontal_bar", "magnitude_track"}
                and not _uses_compact_inline_bars(block, policy)
            )
            or not block["points"]
        ):
            continue
        chart = draw(block, width, policy)
        if isinstance(chart, Drawing):
            block["chart_svg"] = drawing_to_svg(chart, font_paths)
    return document


def _walk_blocks(
    blocks: list[dict],
    content_width: float,
    profile: dict,
    rows: list[dict] | None = None,
):
    visible_ids = {block.get("source_block_id", block["id"]) for block in blocks}
    scoped_layout = {"rows": profile.get("rows", []) if rows is None else rows}
    for block in blocks:
        width = (
            _chart_width(
                block.get("source_block_id", block["id"]),
                content_width,
                scoped_layout,
                visible_ids,
            )
            if block["kind"] in {"chart", "repeat"}
            else content_width
        )
        yield block, width
        yield from _walk_blocks(block.get("children", []), width, profile, [])
        card = profile.get("repeat_styles", {}).get(block["id"], {})
        item_width = width - 2 * card.get("padding_pt", 0)
        for item in block.get("repeat_items", []):
            yield from _walk_blocks(
                item["blocks"], item_width, profile, card.get("rows", [])
            )


def _page_content_width(document: dict, profile: dict) -> float:
    page = document["page"]
    overrides = profile.get("page", {})
    sizes = {"A4": A4, "Letter": LETTER}
    require(page["size"] in sizes, "INVALID_CONTENT", 422)
    paper = sizes[page["size"]]
    if page["orientation"] == "landscape":
        paper = paper[::-1]
    paper_width = overrides.get("width_pt", paper[0])
    left_margin = overrides.get("margin_left_pt", page["margin_pt"])
    right_margin = overrides.get("margin_right_pt", page["margin_pt"])
    width = paper_width - left_margin - right_margin
    if not profile:
        width -= 12
    require(width > 0, "INVALID_CONTENT", 422)
    return width


def _chart_width(
    block_id: str,
    page_width: float,
    profile: dict,
    visible_ids: set[str],
) -> float:
    for row in profile.get("rows", []):
        regions = [
            region
            for region in row["regions"]
            if any(key in visible_ids for key in region["block_ids"])
        ]
        for region in regions:
            if block_id not in region["block_ids"]:
                continue
            gap = row.get("gap_pt", 0)
            row_width = page_width - gap * (len(regions) - 1)
            total_width = sum(item["width_pct"] for item in regions)
            width = row_width * region["width_pct"] / total_width
            padding_x = region.get("padding_x_pt", region.get("padding_pt", 0))
            width -= 2 * padding_x
            if "stack_regions" in region:
                child = next(
                    (
                        item
                        for item in region["stack_regions"]
                        if block_id in item["block_ids"]
                    ),
                    None,
                )
                require(child is not None, "INVALID_CONTENT", 422)
                child_padding_x = child.get("padding_x_pt", child.get("padding_pt", 0))
                width -= 2 * child_padding_x
            require(width >= 32, "INVALID_CONTENT", 422)
            return width
    return page_width
