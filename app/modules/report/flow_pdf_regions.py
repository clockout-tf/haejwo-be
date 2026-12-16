"""Top-aligned PDF regions that can split independently across pages."""

from dataclasses import dataclass, replace
from math import isfinite

from reportlab.lib.colors import HexColor
from reportlab.platypus import Flowable, Spacer

from app.core.exceptions import require


@dataclass(frozen=True)
class Region:
    width: float
    content: tuple[Flowable, ...]
    padding: float = 0
    background: str | None = None
    minimum_height: float = 0
    border_color: str | None = None
    border_width: float = 0
    border_style: str = "solid"
    corner_radius: float = 0
    left_rule_color: str | None = None
    left_rule_width: float = 0
    flow: str = "stack"
    padding_x: float | None = None
    left_rule_height: float | None = None
    left_rule_top: float | None = None

    def __post_init__(self) -> None:
        require(
            self._valid_bounded_value(self.left_rule_height, 1, 700)
            and self._valid_bounded_value(self.left_rule_top, 0, 700),
            "INVALID_CONTENT",
            422,
            "좌측 강조선 높이와 위치를 확인하세요.",
        )

    @staticmethod
    def _valid_bounded_value(
        value: float | None, minimum: float, maximum: float
    ) -> bool:
        return value is None or (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and minimum <= value <= maximum
            and isfinite(value)
        )

    @property
    def content_width(self) -> float:
        horizontal_padding = self.padding if self.padding_x is None else self.padding_x
        return self.width - 2 * horizontal_padding


class ParallelRegions(Flowable):
    def __init__(
        self, regions: tuple[Region, ...], gap: float, connector: dict | None = None
    ):
        super().__init__()
        self.regions = regions
        self.gap = gap
        self.connector = connector

    def getKeepWithNext(self) -> bool:
        # ReportLab clears this flag after grouping. Respect it on split retries.
        if "keepWithNext" in self.__dict__:
            return bool(self.keepWithNext)
        return any(
            region.content and region.content[-1].getKeepWithNext()
            for region in self.regions
        )

    def _measure(self, region: Region, item: Flowable) -> float:
        _, height = item.wrapOn(self.canv, region.content_width, 1_000_000)
        return height

    @staticmethod
    def _defer_kept_prefix(prefix: list[Flowable]) -> None:
        """Move kept content and captions after a kept heading to the next region."""
        while prefix:
            index = len(prefix) - 1
            while index >= 0 and isinstance(prefix[index], Spacer):
                index -= 1
            if index < 0:
                return
            if getattr(prefix[index], "_flow_caption", False):
                while index >= 0:
                    while index >= 0 and isinstance(prefix[index], Spacer):
                        index -= 1
                    if index < 0 or not getattr(prefix[index], "_flow_caption", False):
                        break
                    index -= 1
                if index < 0 or not prefix[index].getKeepWithNext():
                    return
            elif not prefix[index].getKeepWithNext():
                return
            del prefix[index:]

    def wrap(self, available_width, available_height):
        self.width = sum(region.width for region in self.regions) + self.gap * (
            len(self.regions) - 1
        )
        self.height = max(
            max(
                region.minimum_height,
                sum(
                    self._measure(region, item) + item.getSpaceAfter()
                    for item in region.content
                )
                + 2 * region.padding,
            )
            for region in self.regions
        )
        return self.width, self.height

    def _split_region(self, region: Region, available_height: float):
        prefix = []
        remaining = available_height - 2 * region.padding
        for index, item in enumerate(region.content):
            item_available = remaining - item.getSpaceAfter()
            height = self._measure(region, item)
            if height <= item_available:
                prefix.append(item)
                remaining -= height + item.getSpaceAfter()
                continue
            pieces = (
                item.splitOn(self.canv, region.content_width, item_available)
                if item_available > 0
                else []
            )
            if (
                len(pieces) >= 2
                and self._measure(region, pieces[0]) + pieces[0].getSpaceAfter()
                <= remaining
            ):
                return tuple([*prefix, pieces[0]]), (
                    *pieces[1:],
                    *region.content[index + 1 :],
                )
            self._defer_kept_prefix(prefix)
            return tuple(prefix), region.content[len(prefix) :]
        return tuple(prefix), ()

    def split(self, available_width, available_height):
        top, bottom = [], []
        for region in self.regions:
            head, tail = self._split_region(region, available_height)
            top.append(
                replace(
                    region,
                    content=head,
                    minimum_height=min(region.minimum_height, available_height),
                )
            )
            bottom.append(
                replace(
                    region,
                    content=tail,
                    minimum_height=0,
                    background=region.background if tail else None,
                )
            )
        if not any(region.content for region in top):
            return []
        if not any(region.content for region in bottom):
            return [ParallelRegions(tuple(top), self.gap)]
        return [
            ParallelRegions(tuple(top), self.gap),
            ParallelRegions(tuple(bottom), self.gap),
        ]

    def draw(self):
        x = 0
        for region in self.regions:
            self.canv.saveState()
            if region.background:
                self.canv.setFillColor(HexColor(region.background))
                self._rounded_rect(x, region, stroke=0, fill=1)
            if region.border_width > 0 and region.border_style != "none":
                self.canv.setStrokeColor(HexColor(region.border_color or "#C7CBD1"))
                self.canv.setLineWidth(region.border_width)
                dash = {"dashed": [3, 2], "dotted": [1, 2]}.get(region.border_style)
                self.canv.setDash(dash or [])
                inset = region.border_width / 2
                self._rounded_rect(
                    x + inset,
                    region,
                    stroke=1,
                    fill=0,
                    inset=inset,
                )
            if region.left_rule_width > 0:
                self.canv.setFillColor(
                    HexColor(region.left_rule_color or region.border_color or "#455369")
                )
                inset = region.border_width / 2
                available_height = max(0, self.height - 2 * inset)
                if region.left_rule_height is None:
                    rule_y = inset
                    rule_height = available_height
                else:
                    top_offset = min(region.left_rule_top or 0, available_height)
                    rule_height = min(
                        region.left_rule_height,
                        max(0, available_height - top_offset),
                    )
                    rule_y = inset + available_height - top_offset - rule_height
                self.canv.rect(
                    x + inset,
                    rule_y,
                    region.left_rule_width,
                    rule_height,
                    stroke=0,
                    fill=1,
                )
            horizontal_padding = (
                region.padding if region.padding_x is None else region.padding_x
            )
            y = self.height - region.padding
            for item in region.content:
                y -= self._measure(region, item)
                item.drawOn(self.canv, x + horizontal_padding, y)
                y -= item.getSpaceAfter()
            self.canv.restoreState()
            x += region.width + self.gap
        if self.connector and all(region.content for region in self.regions):
            self.canv.saveState()
            self.canv.setStrokeColor(HexColor(self.connector["color"]))
            self.canv.setLineWidth(self.connector["width_pt"])
            x = 0
            for region in self.regions[:-1]:
                x += region.width
                self.canv.line(x, self.height / 2, x + self.gap, self.height / 2)
                x += self.gap
            self.canv.restoreState()

    def _rounded_rect(self, x, region, *, stroke, fill, inset=0):
        width, height = region.width - 2 * inset, self.height - 2 * inset
        radius = min(region.corner_radius, width / 2, height / 2)
        if radius:
            self.canv.roundRect(
                x,
                inset,
                width,
                height,
                radius,
                stroke=stroke,
                fill=fill,
            )
        else:
            self.canv.rect(
                x,
                inset,
                width,
                height,
                stroke=stroke,
                fill=fill,
            )


class ConnectedRegions(Flowable):
    """Draw a vertical link only when both adjacent rows fit on one page."""

    def __init__(
        self,
        upper: ParallelRegions,
        lower: ParallelRegions,
        gap: float,
        connector: dict,
    ):
        super().__init__()
        self.upper, self.lower, self.gap, self.connector = upper, lower, gap, connector

    def wrap(self, available_width, available_height):
        upper_width, upper_height = self.upper.wrapOn(
            self.canv, available_width, available_height
        )
        lower_width, lower_height = self.lower.wrapOn(
            self.canv, available_width, available_height
        )
        self.width = max(upper_width, lower_width)
        self.height = upper_height + self.gap + lower_height
        return self.width, self.height

    def split(self, available_width, available_height):
        # Independent fragments deliberately have no vertical connector.
        _, upper_height = self.upper.wrapOn(
            self.canv, available_width, available_height
        )
        upper = (
            [self.upper]
            if upper_height <= available_height
            else self.upper.splitOn(self.canv, available_width, available_height)
        )
        return [*upper, Spacer(1, self.gap), self.lower] if upper else []

    def draw(self):
        lower_x = (self.width - self.lower.width) / 2
        upper_x = (self.width - self.upper.width) / 2
        self.lower.drawOn(self.canv, lower_x, 0)
        self.upper.drawOn(self.canv, upper_x, self.lower.height + self.gap)
        self.canv.saveState()
        self.canv.setStrokeColor(HexColor(self.connector["color"]))
        self.canv.setLineWidth(self.connector["width_pt"])
        self.canv.line(
            self.width / 2,
            self.lower.height,
            self.width / 2,
            self.lower.height + self.gap,
        )
        self.canv.restoreState()
