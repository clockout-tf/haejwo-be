"""Render repeat blocks as optional source-styled, naturally flowing cards."""

from collections.abc import Callable, Iterator

from reportlab.lib import colors
from reportlab.platypus import Flowable, HRFlowable, Spacer

from app.core.exceptions import require
from app.modules.report.flow_pdf_regions import ParallelRegions, Region
from app.modules.report.renderer import PdfRenderer

StoryFactory = Callable[[PdfRenderer, list[dict], float, dict], Iterator[Flowable]]
RowStoryFactory = Callable[[PdfRenderer, dict, float, dict, dict], Iterator[Flowable]]


def _item_story(
    renderer: PdfRenderer,
    children: list[dict],
    width: float,
    profile: dict,
    rows: list[dict],
    story_fn: StoryFactory,
    row_story_fn: RowStoryFactory | None,
) -> Iterator[Flowable]:
    if not rows:
        yield from story_fn(renderer, children, width, profile)
        return
    require(row_story_fn is not None, "INVALID_CONTENT", 422)
    by_source = {child.get("source_block_id", child["id"]): child for child in children}
    assigned = set()
    for row in rows:
        if gap := row.get("space_before_pt", 0):
            yield Spacer(1, gap)
        yield from row_story_fn(renderer, by_source, width, profile, row)
        assigned.update(key for region in row["regions"] for key in region["block_ids"])
    yield from story_fn(
        renderer,
        [
            child
            for child in children
            if child.get("source_block_id", child["id"]) not in assigned
        ],
        width,
        profile,
    )


def render_repeat(
    renderer: PdfRenderer,
    block: dict,
    width: float,
    profile: dict,
    story_fn: StoryFactory,
    *,
    row_story_fn: RowStoryFactory | None = None,
) -> Iterator[Flowable]:
    """Render legacy repeats unchanged and styled repeats as split-capable cards."""
    repeat_items = block.get("repeat_items")
    if repeat_items is None:
        yield from story_fn(renderer, block["children"], width, profile)
        return

    card_style = profile.get("repeat_styles", {}).get(block["id"])
    if card_style is None:
        for index, item in enumerate(repeat_items):
            if index:
                yield Spacer(1, 8)
            yield from story_fn(renderer, item["blocks"], width, profile)
        return

    padding = card_style.get("padding_pt", 0)
    content_width = width - 2 * padding
    require(
        content_width >= 32,
        "INVALID_CONTENT",
        422,
        "인쇄 구획의 본문 폭이 너무 좁습니다.",
    )
    for index, item in enumerate(repeat_items):
        if index:
            gap = card_style.get("gap_pt", 0)
            if card_style.get("separator_color"):
                yield Spacer(1, gap / 2)
                yield HRFlowable(
                    width="100%",
                    thickness=card_style.get("separator_width_pt", 0.5),
                    color=colors.HexColor(card_style["separator_color"]),
                    spaceBefore=0,
                    spaceAfter=0,
                )
                yield Spacer(1, gap / 2)
            elif gap:
                yield Spacer(1, gap)

        content = tuple(
            _item_story(
                renderer,
                item["blocks"],
                content_width,
                profile,
                card_style.get("rows", []),
                story_fn,
                row_story_fn,
            )
        )
        yield ParallelRegions(
            (
                Region(
                    width=width,
                    content=content,
                    padding=padding,
                    background=card_style.get("background"),
                    minimum_height=card_style.get("min_height_pt", 0),
                    border_color=card_style.get("border_color"),
                    border_width=card_style.get("border_width_pt", 0),
                    border_style=card_style.get("border_style", "solid"),
                    corner_radius=card_style.get("corner_radius_pt", 0),
                    left_rule_color=card_style.get("left_rule_color"),
                    left_rule_width=card_style.get("left_rule_width_pt", 0),
                ),
            ),
            0,
        )
