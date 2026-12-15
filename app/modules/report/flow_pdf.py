"""Render the text and tables of a verified BoundDocument into a private PDF."""

from io import BytesIO
from typing import Iterator

from reportlab.graphics.shapes import Circle, Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, LETTER
from reportlab.platypus import (
    BaseDocTemplate,
    Flowable,
    Frame,
    HRFlowable,
    KeepTogether,
    LongTable,
    NextPageTemplate,
    PageBreak,
    PageTemplate,
    SimpleDocTemplate,
    Spacer,
    TableStyle,
)

from app.core.exceptions import require
from app.modules.report.flow_charts import draw
from app.modules.report.flow_pdf_pages import CountingCanvas, PageDecorations
from app.modules.report.flow_pdf_regions import (
    ConnectedRegions,
    ParallelRegions,
    Region,
)
from app.modules.report.flow_pdf_repeat import render_repeat
from app.modules.report.flow_pdf_text import field_paragraphs, inline_paragraph
from app.modules.report.flow_pdf_text import paragraph as _paragraph
from app.modules.report.flow_print_layout import default_style
from app.modules.report.renderer import PdfRenderer
from app.modules.report.server_print_layout import (
    PrintLayoutProfile,
    project_printable_document,
)


class _SplittableKeepTogether(KeepTogether):
    """Split an oversized first item in the current frame instead of forcing a blank page."""

    def split(self, available_width, available_height):
        if getattr(self, "_wrapInfo", None) != (available_width, available_height):
            self.wrap(available_width, available_height)
        frame = getattr(self, "_frame", None)
        if frame is not None and self._H0 > frame._aH:
            return [self.NullActionFlowable(), *self._content]
        return super().split(available_width, available_height)


class _NoOrphanHeaderTable(LongTable):
    """Reject ReportLab's header plus empty split fragment at a page bottom."""

    def __init__(self, *args, suppress_split_top_rule=False, **kwargs):
        self._suppress_split_top_rule = suppress_split_top_rule
        super().__init__(*args, **kwargs)

    def split(self, available_width, available_height):
        pieces = super().split(available_width, available_height)
        header_count = self.repeatRows if isinstance(self.repeatRows, int) else 0
        if len(pieces) > 1 and header_count:
            first = pieces[0]._cellvalues
            original = self._cellvalues
            if (
                len(first) == header_count + 1
                and all(cell == () for cell in first[header_count])
                and any(cell != () for cell in original[header_count])
            ):
                return []
        if self._suppress_split_top_rule:
            for piece in pieces:
                piece._suppress_split_top_rule = True
            if len(pieces) > 1:
                continuation = pieces[1]
                first_body_row = (
                    continuation.repeatRows
                    if isinstance(continuation.repeatRows, int)
                    else 0
                )
                continuation._linecmds = [
                    command
                    for command in continuation._linecmds
                    if not (
                        command[0] == "LINEABOVE"
                        and command[1][1] == first_body_row
                        and command[2][1] == first_body_row
                    )
                ]
        return pieces


class _SplittableBubbleChart(Flowable):
    """Keep ordinary charts intact; split oversized selected-name lists in PDF."""

    def __init__(self, chart, graph, entries, renderer, width, page_height):
        super().__init__()
        self.chart, self.graph = chart, graph
        self.entries, self.renderer = entries, renderer
        self.width, self.height, self.page_height = width, chart.height, page_height

    def wrap(self, available_width, available_height):
        return self.width, self.height

    def split(self, available_width, available_height):
        if self.height <= self.page_height or self.graph.height > available_height:
            return []
        rows = []
        for value, color in self.entries:
            marker = Drawing(8, 8)
            marker.add(Circle(4, 4, 2.5, fillColor=color, strokeColor=None))
            rows.append(
                [
                    marker,
                    _paragraph(
                        self.renderer,
                        value,
                        {"font_size_pt": 7, "line_height": 1.4, "space_after_pt": 0},
                    ),
                ]
            )
        legend = LongTable(
            rows,
            colWidths=[12, self.width - 12],
            splitByRow=1,
            splitInRow=1,
            style=TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 1),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                ]
            ),
        )
        return [self.graph, legend]

    def draw(self):
        self.chart.drawOn(self.canv, 0, 0)


def _display_columns(columns: list[dict], policy: dict) -> list[dict]:
    positions = {column["id"]: index for index, column in enumerate(columns)}
    groups = [
        {
            **group,
            "column_ids": [key for key in group["column_ids"] if key in positions],
        }
        for group in policy.get("column_groups", ())
    ]
    groups = [group for group in groups if group["column_ids"]]
    assigned = {key for group in groups for key in group["column_ids"]}
    groups.extend(
        {**column, "column_ids": [column["id"]]}
        for column in columns
        if column["id"] not in assigned
    )
    return sorted(
        groups, key=lambda group: min(positions[key] for key in group["column_ids"])
    )


def _display_column_width(column: dict, cells: dict, row: str, default: float) -> float:
    widths = (
        cells[(row, key)]["style"].get("column_width_pct")
        for key in column["column_ids"]
    )
    return next(
        (width for width in widths if width is not None),
        column.get("width_pct", default),
    )


def _is_alternate_row(row_number: int, policy: dict) -> bool:
    start = 1 if policy.get("alternate_start", "even") == "odd" else 0
    return "alternate_background" in policy and row_number % 2 == start


def _append_table_rules(
    commands: list, policy: dict, *, data_rows: int, header_rows: int = 1
) -> None:
    if policy.get("top_rule", False):
        commands.append(
            (
                "LINEABOVE",
                (0, 0),
                (-1, 0),
                policy.get("border_width_pt", 0.35),
                colors.HexColor(policy.get("border_color", "#C7CBD1")),
            )
        )
    rule = policy.get("row_rule", "grid")
    if rule == "none" or (rule in {"bottom", "body_horizontal"} and not data_rows):
        return
    if rule == "body_horizontal":
        for row in range(header_rows, header_rows + data_rows):
            commands.append(
                (
                    "LINEBELOW",
                    (0, row),
                    (-1, row),
                    policy.get("border_width_pt", 0.35),
                    colors.HexColor(policy.get("border_color", "#C7CBD1")),
                )
            )
        return
    start = (0, -1) if rule == "bottom" else (0, 0)
    commands.append(
        (
            "GRID" if rule == "grid" else "LINEBELOW",
            start,
            (-1, -1),
            policy.get("border_width_pt", 0.35),
            colors.HexColor(policy.get("border_color", "#C7CBD1")),
        )
    )


def _horizontal_cell_padding(
    commands: list, position: tuple[int, int], style: dict
) -> None:
    padding = style.get("padding_x_pt", style.get("padding_pt"))
    if padding is not None:
        for side in ("LEFTPADDING", "RIGHTPADDING"):
            commands.append((side, position, position, padding))


def _cell_bottom_rule(commands: list, position: tuple[int, int], style: dict) -> None:
    if width := style.get("border_bottom_width_pt", 0):
        commands.append(
            (
                "LINEBELOW",
                position,
                position,
                width,
                colors.HexColor(style["border_bottom_color"]),
            )
        )


def _transpose_cell_style(
    commands: list, position: tuple[int, int], style: dict
) -> None:
    require(
        style.get("border_style", "solid") in {"solid", "none"}, "INVALID_CONTENT", 422
    )
    commands.append(
        ("VALIGN", position, position, style.get("vertical_align", "top").upper())
    )
    for side in ("LEFTPADDING", "RIGHTPADDING", "TOPPADDING", "BOTTOMPADDING"):
        commands.append((side, position, position, style.get("padding_pt", 4)))
    _horizontal_cell_padding(commands, position, style)
    if "background" in style:
        commands.append(
            ("BACKGROUND", position, position, colors.HexColor(style["background"]))
        )
    if {"border_width_pt", "border_style", "border_color"} & style.keys():
        commands.append(
            (
                "BOX",
                position,
                position,
                0
                if style.get("border_style") == "none"
                else style.get("border_width_pt", 0.35),
                colors.HexColor(style.get("border_color", "#C7CBD1")),
            )
        )
    _cell_bottom_rule(commands, position, style)


def _cell_paragraph(
    renderer: PdfRenderer,
    cell: dict,
    style: dict | None = None,
    *,
    heading: bool = False,
):
    text = cell["text"]
    if prefix := cell.get("fact_prefix"):
        text = prefix["text"] + text
    return _paragraph(
        renderer,
        text,
        cell["style"] if style is None else style,
        heading=heading,
    )


def _transpose_tables(
    renderer: PdfRenderer, block: dict, width: float, policy: dict
) -> list[LongTable]:
    """Render a row-oriented table sideways without changing its bound cells."""
    columns, rows = block["columns"], block["row_ids"]
    if not rows or not columns:
        return []
    header_id = policy["transpose_header_column"]
    header = next(column for column in columns if column["id"] == header_id)
    body_columns = [column for column in columns if column["id"] != header_id]
    cells = {(cell["row_id"], cell["column_id"]): cell for cell in block["cells"]}
    require(width >= 120, "INVALID_CONTENT", 422, "전치 표에 사용할 폭이 부족합니다.")
    label_width = min(100, width * 0.3)
    columns_per_table = max(1, int((width - label_width) // 65))
    tables = []
    for start in range(0, len(rows), columns_per_table):
        group = rows[start : start + columns_per_table]
        header_style = {**block["style"], **policy.get("header_style", {})}
        if "header_foreground" in policy:
            header_style["foreground"] = policy["header_foreground"]
        first_row = [_paragraph(renderer, header["title"], header_style, heading=True)]
        first_row.extend(
            _cell_paragraph(
                renderer,
                cells[(row, header_id)],
                {
                    **header_style,
                    **cells[(row, header_id)]["style"],
                    **policy.get("header_style", {}),
                    **(
                        {"foreground": policy["header_foreground"]}
                        if "header_foreground" in policy
                        else {}
                    ),
                },
                heading=True,
            )
            for row in group
        )
        data = [first_row]
        min_heights = [
            max(
                [
                    header_style.get("min_row_height_pt", 0),
                    *(
                        cells[(row, header_id)]["style"].get("min_row_height_pt", 0)
                        for row in group
                    ),
                ]
            )
        ]
        commands = [
            (
                "BACKGROUND",
                (0, 0),
                (-1, 0),
                colors.HexColor(policy.get("header_background", "#EDF1F5")),
            ),
        ]
        if "padding_x_pt" in header_style:
            _horizontal_cell_padding(commands, (0, 0), header_style)
            if "padding_pt" in header_style:
                for side in ("TOPPADDING", "BOTTOMPADDING"):
                    commands.append((side, (0, 0), (0, 0), header_style["padding_pt"]))
        _append_table_rules(commands, policy, data_rows=len(body_columns))
        for column_index, row in enumerate(group, 1):
            _transpose_cell_style(
                commands, (column_index, 0), cells[(row, header_id)]["style"]
            )
            resolved_header = {
                **header_style,
                **cells[(row, header_id)]["style"],
                **policy.get("header_style", {}),
            }
            if "padding_x_pt" in resolved_header:
                _horizontal_cell_padding(commands, (column_index, 0), resolved_header)
                if "padding_pt" in resolved_header:
                    for side in ("TOPPADDING", "BOTTOMPADDING"):
                        commands.append(
                            (
                                side,
                                (column_index, 0),
                                (column_index, 0),
                                resolved_header["padding_pt"],
                            )
                        )
        for row_index, column in enumerate(body_columns, 1):
            min_height = 0
            backgrounds = [
                cells[(row, column["id"])]["style"].get("background") for row in rows
            ]
            shared_background = (
                {"background": backgrounds[0]}
                if policy.get("transpose_inherit_column_background", False)
                and backgrounds
                and backgrounds[0]
                and len(set(backgrounds)) == 1
                else {}
            )
            row_label_style = {
                **block["style"],
                "bold": True,
                **shared_background,
                **policy.get("transpose_row_label_style", {}),
            }
            values = [
                _paragraph(
                    renderer,
                    column["title"],
                    row_label_style,
                )
            ]
            if "padding_x_pt" in block["style"]:
                _horizontal_cell_padding(commands, (0, row_index), block["style"])
            if _is_alternate_row(row_index, policy):
                commands.append(
                    (
                        "BACKGROUND",
                        (0, row_index),
                        (-1, row_index),
                        colors.HexColor(policy["alternate_background"]),
                    )
                )
            if policy.get(
                "transpose_inherit_column_background", False
            ) and row_label_style.get("background"):
                commands.append(
                    (
                        "BACKGROUND",
                        (0, row_index),
                        (0, row_index),
                        colors.HexColor(row_label_style["background"]),
                    )
                )
            for column_index, row in enumerate(group, 1):
                cell = cells[(row, column["id"])]
                style = cell["style"]
                values.append(_cell_paragraph(renderer, cell, style))
                min_height = max(min_height, style.get("min_row_height_pt", 0))
                _transpose_cell_style(commands, (column_index, row_index), style)
            data.append(values)
            min_heights.append(min_height)
        tables.append(
            _NoOrphanHeaderTable(
                data,
                colWidths=[
                    label_width,
                    *([(width - label_width) / len(group)] * len(group)),
                ],
                repeatRows=1,
                splitByRow=1,
                splitInRow=1,
                minRowHeights=min_heights,
                style=TableStyle(commands),
                suppress_split_top_rule=policy.get("row_rule") == "body_horizontal",
                spaceAfter=(
                    policy.get("space_after_pt", 8)
                    if start + len(group) == len(rows)
                    else 8
                ),
            )
        )
    return tables


def _table(
    renderer: PdfRenderer, block: dict, width: float, policy: dict
) -> LongTable | list[LongTable] | None:
    if policy.get("transpose_header_column"):
        return _transpose_tables(renderer, block, width, policy) or None
    columns, rows = _display_columns(block["columns"], policy), block["row_ids"]
    if not columns or not rows:
        return None
    cells = {(cell["row_id"], cell["column_id"]): cell for cell in block["cells"]}
    base = block["style"]
    show_header = not policy.get("suppress_header", False)
    header_rows = int(show_header)
    reference_widths = policy.get("column_widths_pct", {})
    widths = [
        _display_column_width(
            column,
            cells,
            rows[0],
            reference_widths.get(column["id"], 100 / len(columns)),
        )
        for column in columns
    ]
    total = sum(widths)
    data = []
    min_heights = []
    commands = []
    if show_header:
        header_style = policy.get("header_style", {})
        data.append(
            [
                _paragraph(
                    renderer,
                    column["title"],
                    {
                        **base,
                        **header_style,
                        **(
                            {"foreground": policy["header_foreground"]}
                            if "header_foreground" in policy
                            else {}
                        ),
                        **(
                            {"text_align": policy["header_alignments"][column["id"]]}
                            if column["id"] in policy.get("header_alignments", {})
                            else {}
                        ),
                    },
                    heading=True,
                )
                for column in columns
            ]
        )
        min_heights.append(header_style.get("min_row_height_pt", 0))
        if "vertical_align" in header_style:
            commands.append(
                ("VALIGN", (0, 0), (-1, 0), header_style["vertical_align"].upper())
            )
        commands.append(
            (
                "BACKGROUND",
                (0, 0),
                (-1, 0),
                colors.HexColor(policy.get("header_background", "#EDF1F5")),
            )
        )
        header_padding = {**base, **header_style}
        if "padding_x_pt" in header_padding:
            padding = header_padding["padding_x_pt"]
            for side in ("LEFTPADDING", "RIGHTPADDING"):
                commands.append((side, (0, 0), (-1, 0), padding))
            if "padding_pt" in header_padding:
                for side in ("TOPPADDING", "BOTTOMPADDING"):
                    commands.append(
                        (side, (0, 0), (-1, 0), header_padding["padding_pt"])
                    )
    _append_table_rules(commands, policy, data_rows=len(rows), header_rows=header_rows)
    for row_index, row in enumerate(rows):
        row_no = row_index + 1
        table_row = row_index + header_rows
        values = []
        min_height = 0
        if _is_alternate_row(row_no, policy):
            commands.append(
                (
                    "BACKGROUND",
                    (0, table_row),
                    (-1, table_row),
                    colors.HexColor(policy["alternate_background"]),
                )
            )
        for col_no, column in enumerate(columns):
            members = [cells[(row, key)] for key in column["column_ids"]]
            style = members[0]["style"]
            require(
                style.get("border_style", "solid") in {"solid", "none"},
                "INVALID_CONTENT",
                422,
                "점선과 파선은 개인 PDF에서 검증되지 않았습니다.",
            )
            if len(members) == 1:
                values.append(_cell_paragraph(renderer, members[0], style))
            else:
                values.append(
                    [
                        _cell_paragraph(renderer, cell)
                        for cell in members
                        if cell["text"] or cell.get("fact_prefix")
                    ]
                    or ""
                )
            position = (col_no, table_row)
            commands.append(
                (
                    "VALIGN",
                    position,
                    position,
                    style.get("vertical_align", "top").upper(),
                )
            )
            for side in ("LEFTPADDING", "RIGHTPADDING", "TOPPADDING", "BOTTOMPADDING"):
                commands.append((side, position, position, style.get("padding_pt", 4)))
            _horizontal_cell_padding(commands, position, style)
            if "background" in style:
                commands.append(
                    (
                        "BACKGROUND",
                        position,
                        position,
                        colors.HexColor(style["background"]),
                    )
                )
            if (
                "border_width_pt" in style
                or "border_style" in style
                or "border_color" in style
            ):
                commands.append(
                    (
                        "BOX",
                        position,
                        position,
                        0
                        if style.get("border_style") == "none"
                        else style.get("border_width_pt", 0.35),
                        colors.HexColor(style.get("border_color", "#C7CBD1")),
                    )
                )
            _cell_bottom_rule(commands, position, style)
            min_height = max(min_height, style.get("min_row_height_pt", 0))
        data.append(values)
        min_heights.append(min_height)
    for separator in block.get("row_separators", []):
        require(separator["row_id"] in rows, "INVALID_CONTENT", 422)
        row = rows.index(separator["row_id"]) + header_rows
        commands.append(
            (
                "LINEABOVE",
                (0, row),
                (-1, row),
                separator["width_pt"],
                colors.HexColor(separator["color"]),
            )
        )
    return _NoOrphanHeaderTable(
        data,
        colWidths=[width * column_width / total for column_width in widths],
        repeatRows=int(block["repeat_header"] and show_header),
        splitByRow=1,
        splitInRow=1,
        minRowHeights=min_heights,
        style=TableStyle(commands),
        suppress_split_top_rule=policy.get("row_rule") == "body_horizontal",
        spaceAfter=(
            0 if policy.get("_has_continuation") else policy.get("space_after_pt", 8)
        ),
    )


def _story(
    renderer: PdfRenderer, blocks: list[dict], width: float, profile: dict | None = None
) -> Iterator:
    profile = profile or {}
    base_style = default_style(profile)
    original_styles = profile.get("block_styles", {})
    for index, block in enumerate(blocks):
        if block.get("inline_separator"):
            continue
        if index + 1 < len(blocks) and blocks[index + 1].get("inline_separator"):
            segments = []
            for field in blocks[index:]:
                if segments and not field.get("inline_separator"):
                    break
                label = field["title"].rstrip()
                text = (label + " " if label else "") + field["text"]
                label_styles = profile.get("label_styles", {})
                if (
                    label
                    and field.get("label_placement") == "inline"
                    and field["id"] in label_styles
                ):
                    segments.extend(
                        [
                            {
                                **field,
                                "text": field.get("inline_separator", "") + label + " ",
                                "style": {
                                    **field["style"],
                                    **label_styles[field["id"]],
                                },
                            },
                            {**field, "text": field["text"]},
                        ]
                    )
                else:
                    segments.append(
                        {**field, "text": field.get("inline_separator", "") + text}
                    )
            yield inline_paragraph(renderer, segments, block["style"])
            continue
        kind = block["kind"]
        require(
            kind in {"fixed", "field", "table", "repeat", "chart"},
            "INVALID_CONTENT",
            422,
            "이 문서의 이미지 또는 출력 요소는 아직 지원되지 않습니다.",
        )
        if profile:
            overrides = original_styles.get(block["id"], {})
            block = {**block, "style": {**base_style, **overrides, **block["style"]}}
        title_policy = {}
        if kind == "table":
            title_policy = profile.get("tables", {}).get(block["id"], {})
        elif kind == "chart":
            title_policy = profile.get("charts", {}).get(block.get("id"), {})
        if (
            kind == "field"
            and not block["required_display"]
            and not block["text"]
            and block["id"] not in profile.get("block_layouts", {})
        ):
            if profile and block["id"] in original_styles and block["title"]:
                yield _paragraph(renderer, block["title"], block["style"], heading=True)
                yield Spacer(1, block["style"].get("space_after_pt", 5))
            continue
        if (
            kind == "field"
            and block.get("label_placement") == "inline"
            and block["title"]
        ):
            label_styles = profile.get("label_styles", {})
            if block["id"] in label_styles:
                block = {
                    **block,
                    "_inline_label": block["title"],
                    "_inline_label_style": label_styles[block["id"]],
                    "title": "",
                }
            else:
                block = {
                    **block,
                    "title": "",
                    "text": f"{block['title'].rstrip()} {block['text']}",
                }
        content = _block_content(renderer, block, width, profile)
        first = next(content, None)
        if first is None:
            continue
        if block["title"] and not title_policy.get("suppress_title"):
            label_style = {**block["style"], **title_policy.get("title_style", {})}
            if profile and kind == "field" and block["level"] == "metric":
                label_style = {
                    **label_style,
                    "font_size_pt": 8,
                    "foreground": profile.get("theme", {}).get("muted", "#455369"),
                    "bold": False,
                }
            label_style.update(
                (profile or {}).get("label_styles", {}).get(block.get("id"), {})
            )
            yield _paragraph(
                renderer,
                block["title"],
                label_style,
                heading=True,
                keep_with_next=True,
            )
        is_caption = block.get("level") == "caption"
        if is_caption:
            first._flow_caption = True
        yield first
        if is_caption:
            for item in content:
                item._flow_caption = True
                yield item
        else:
            yield from content


def _block_content(
    renderer: PdfRenderer, block: dict, width: float, profile: dict
) -> Iterator:
    kind = block["kind"]
    if kind in {"fixed", "field"}:
        heading = block["level"] == "heading"
        content = (
            field_paragraphs(
                renderer,
                block["text"],
                block["style"],
                heading=heading,
                label=block.get("_inline_label", ""),
                label_style=block.get("_inline_label_style"),
            )
            if kind == "field"
            else [
                _paragraph(
                    renderer,
                    block["text"],
                    block["style"],
                    heading=heading,
                    keep_with_next=heading,
                )
            ]
        )
        bottom_width = block["style"].get("border_bottom_width_pt", 0)
        if bottom_width:
            space_after_rule = 0
            for item in reversed(content):
                if hasattr(item, "style"):
                    space_after_rule = item.getSpaceAfter()
                    item.style.spaceAfter = 0
                    item.style.keepWithNext = True
                    break
                item.keepWithNext = True
            bottom_rule = HRFlowable(
                width="100%",
                thickness=bottom_width,
                color=colors.HexColor(block["style"]["border_bottom_color"]),
                spaceBefore=block["style"].get("border_bottom_space_before_pt", 0),
                spaceAfter=space_after_rule,
            )
            bottom_rule.keepWithNext = heading
            content.append(bottom_rule)
        reserved = profile.get("block_layouts", {}).get(block["id"])
        if reserved:
            yield ParallelRegions(
                (
                    Region(
                        width=width,
                        content=tuple(content),
                        minimum_height=reserved["min_height_pt"],
                    ),
                ),
                0,
            )
        else:
            yield from content
    elif kind == "table":
        table = _table(
            renderer, block, width, profile.get("tables", {}).get(block.get("id"), {})
        )
        if isinstance(table, list):
            yield from table
        elif table is not None:
            yield table
        elif block["empty_policy"] == "empty_message":
            yield _paragraph(renderer, "표시할 행이 없습니다.", block["style"])
    elif kind == "chart":
        chart_policy = profile.get("charts", {}).get(block.get("id"), {})
        chart = draw(block, width, chart_policy)
        if chart is not None:
            graph = getattr(chart, "_bubble_pdf_graph", None)
            page_height = profile.get("_frame_height_pt")
            if (
                graph is not None
                and page_height is not None
                and chart.height > page_height
            ):
                chart = _SplittableBubbleChart(
                    chart,
                    graph,
                    chart._bubble_pdf_entries,
                    renderer,
                    width,
                    page_height,
                )
            yield chart
        elif block["empty_policy"] == "empty_message":
            yield _paragraph(renderer, "표시할 관측값이 없습니다.", block["style"])
    elif kind == "repeat":
        yield from render_repeat(
            renderer, block, width, profile, _story, row_story_fn=_region_row
        )
        items = block.get("repeat_items")
        visible_items = items if items is not None else block.get("children", [])
        if visible_items and (space_after := block["style"].get("space_after_pt", 0)):
            yield Spacer(1, space_after)
    else:
        yield from _story(renderer, block["children"], width, profile)


def render(
    renderer: PdfRenderer,
    title: str,
    document: dict,
    *,
    print_profile: PrintLayoutProfile | None = None,
) -> bytes:
    document = project_printable_document(document, print_profile)
    if profile := document.get("print_layout"):
        return _render_original_layout(renderer, title, document, profile)
    page = document["page"]
    sizes = {"A4": A4, "Letter": LETTER}
    require(page["size"] in sizes, "INVALID_CONTENT", 422)
    paper = sizes[page["size"]]
    if page["orientation"] == "landscape":
        paper = paper[::-1]
    margin = page["margin_pt"]
    width = paper[0] - margin * 2 - 12
    output = BytesIO()
    pdf = SimpleDocTemplate(
        output,
        pagesize=paper,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
        title=title,
    )
    pdf.keepTogetherClass = _SplittableKeepTogether
    normal = {"font_size_pt": 8, "foreground": "#455369"}

    def decoration(canvas, _pdf):
        for text, point in (
            (page["header"], paper[1] - margin + 10),
            (page["footer"], margin / 2),
        ):
            if text:
                paragraph = _paragraph(renderer, text, normal)
                _, height = paragraph.wrap(width, margin)
                require(height <= margin / 2, "INVALID_CONTENT", 422)
                paragraph.drawOn(canvas, margin, point)
        if page["page_numbers"]:
            canvas.setFont("NotoSansKR", 8)
            canvas.drawRightString(
                paper[0] - margin, max(8, margin / 4), str(canvas.getPageNumber())
            )

    story = [
        _paragraph(renderer, title, {"font_size_pt": 18}, heading=True),
        Spacer(1, 6),
    ]
    story.extend(_story(renderer, document["blocks"], width))
    pdf.build(story, onFirstPage=decoration, onLaterPages=decoration)
    return output.getvalue()


def _region_story(
    renderer: PdfRenderer,
    blocks: list[dict],
    width: float,
    profile: dict,
    rule: HRFlowable,
    rendered_rows: list[tuple[dict, list]],
):
    by_id = {block["id"]: block for block in blocks}
    rows = profile.get("rows", ())
    before_panel = any(
        region.get("background") for row in rows for region in row["regions"]
    )
    show_section_rule = profile.get("show_section_rule", True)
    title_id = profile.get("title_block_id")
    title_in_flow = any(
        title_id in region["block_ids"] for row in rows for region in row["regions"]
    )
    rule_emitted = False
    if not before_panel and show_section_rule and not title_in_flow:
        yield rule
        rule_emitted = True
    remaining = set(by_id)
    for row in rows:
        remaining.difference_update(
            key for region in row["regions"] for key in region["block_ids"]
        )
    index = 0
    while index < len(rendered_rows):
        row, content = rendered_rows[index]
        child = rendered_rows[index + 1] if index + 1 < len(rendered_rows) else None
        connected = (
            child and child[0].get("connector", {}).get("direction") == "from_above"
        )
        grouped_rows = [row, child[0]] if connected else [row]
        if before_panel and any(
            region.get("background")
            for grouped in grouped_rows
            for region in grouped["regions"]
        ):
            if show_section_rule and not rule_emitted:
                yield rule
                rule_emitted = True
            before_panel = False
        if index and row.get("page_break_before"):
            yield NextPageTemplate(f"source-{index}")
            yield PageBreak()
        if space_before := row.get("space_before_pt", 0):
            yield Spacer(1, space_before)
        if separator := row.get("rule_before"):
            yield HRFlowable(
                width="100%",
                thickness=separator["width_pt"],
                color=colors.HexColor(separator["color"]),
                spaceAfter=separator.get("space_after_pt", 0),
            )
        if connected:
            child_row, child_content = child
            yield ConnectedRegions(
                content[0],
                child_content[0],
                child_row["space_before_pt"],
                child_row["connector"],
            )
            index += 1
        else:
            yield from content
        if (
            not before_panel
            and show_section_rule
            and not rule_emitted
            and title_in_flow
            and any(
                title_id in region["block_ids"]
                for grouped in grouped_rows
                for region in grouped["regions"]
            )
        ):
            yield rule
            rule_emitted = True
        index += 1
    yield from _story(
        renderer,
        [block for block in blocks if block["id"] in remaining],
        width,
        profile,
    )


def _region_row(
    renderer: PdfRenderer, blocks: dict, width: float, profile: dict, row: dict
):
    definitions = [
        region
        for region in row["regions"]
        if any(block_id in blocks for block_id in region["block_ids"])
    ]
    gap = row.get("gap_pt", 0)
    widths = width - gap * (len(definitions) - 1)
    total = sum(region["width_pct"] for region in definitions)
    regions = []
    for spec in definitions:
        region_width = (
            width * spec["width_pct"] / 100
            if row.get("connector", {}).get("direction") == "from_above"
            else widths * spec["width_pct"] / total
        )
        padding = spec.get("padding_pt", 0)
        padding_x = spec.get("padding_x_pt")
        horizontal_padding = padding if padding_x is None else padding_x
        available = region_width - 2 * horizontal_padding
        region_blocks = _styled_region_blocks(blocks, spec["block_ids"], profile)
        fixed_text_fits = (
            0 < available < 32
            and not spec.get("label")
            and all(block["kind"] == "fixed" for block in region_blocks)
            and all(
                _paragraph(renderer, block["text"], block["style"]).minWidth()
                <= available
                for block in region_blocks
            )
        )
        require(
            available >= 32 or fixed_text_fits,
            "INVALID_CONTENT",
            422,
            "인쇄 구획의 본문 폭이 너무 좁습니다.",
        )
        if "stack_regions" in spec:
            content = _stacked_region_content(
                renderer,
                blocks,
                profile,
                available,
                spec["stack_regions"],
                stack_gap=spec.get("stack_gap_pt", 0),
                parent_padding=padding,
            )
        elif spec.get("flow") == "inline":
            content = [
                inline_paragraph(
                    renderer,
                    region_blocks,
                    {
                        **default_style(profile),
                        **(
                            {"space_after_pt": spec["inline_space_after_pt"]}
                            if "inline_space_after_pt" in spec
                            else {}
                        ),
                    },
                )
            ]
        else:
            content = list(
                _region_content(
                    renderer,
                    region_blocks,
                    available,
                    {
                        **profile,
                        "_frame_height_pt": profile.get(
                            "_frame_height_pt", float("inf")
                        )
                        - 2 * padding,
                    },
                )
            )
        if not content:
            regions.append(Region(region_width, ()))
            continue
        if label := spec.get("label"):
            accent = profile.get("theme", {}).get("accent", "#455369")
            label_style = {"font_size_pt": 9, "foreground": accent}
            if spec.get("band"):
                label_style.update(background=accent, foreground="#FFFFFF")
            label_style.update(spec.get("label_style", {}))
            content.insert(
                0,
                _paragraph(
                    renderer, label, label_style, heading=True, keep_with_next=True
                ),
            )
        regions.append(
            Region(
                region_width,
                tuple(content),
                padding,
                spec.get("background"),
                spec.get("min_height_pt", 0),
                border_color=spec.get("border_color"),
                border_width=spec.get("border_width_pt", 0),
                border_style=spec.get("border_style", "solid"),
                corner_radius=spec.get("corner_radius_pt", 0),
                left_rule_color=spec.get("left_rule_color"),
                left_rule_width=spec.get("left_rule_width_pt", 0),
                flow=spec.get("flow", "stack"),
                padding_x=padding_x,
                left_rule_height=spec.get("left_rule_height_pt"),
                left_rule_top=spec.get("left_rule_top_pt"),
            )
        )
    if any(region.content for region in regions):
        connector = row.get("connector")
        rendered = ParallelRegions(
            tuple(regions),
            gap,
            connector if connector and connector["direction"] == "horizontal" else None,
        )
        if connector and connector["direction"] == "from_above":
            rendered.hAlign = "CENTER"
        yield rendered


def _styled_region_blocks(
    blocks: dict, block_ids: list[str], profile: dict
) -> list[dict]:
    base_style = default_style(profile)
    block_styles = profile.get("block_styles", {})
    return [
        {
            **blocks[block_id],
            "style": {
                **base_style,
                **block_styles.get(block_id, {}),
                **blocks[block_id].get("style", {}),
            },
        }
        for block_id in block_ids
        if block_id in blocks
    ]


def _stacked_region_content(
    renderer: PdfRenderer,
    blocks: dict,
    profile: dict,
    parent_content_width: float,
    stack_regions: list[dict],
    *,
    stack_gap: float,
    parent_padding: float,
) -> list[Flowable]:
    content = []
    parent_frame_height = profile.get("_frame_height_pt", float("inf"))
    for spec in stack_regions:
        region_blocks = _styled_region_blocks(blocks, spec["block_ids"], profile)
        if not region_blocks:
            continue

        padding = spec.get("padding_pt", 0)
        padding_x = spec.get("padding_x_pt")
        horizontal_padding = padding if padding_x is None else padding_x
        content_width = parent_content_width - 2 * horizontal_padding
        require(
            content_width >= 32,
            "INVALID_CONTENT",
            422,
            "인쇄 구획의 본문 폭이 너무 좁습니다.",
        )
        child_profile = {
            **profile,
            "_frame_height_pt": parent_frame_height - 2 * parent_padding - 2 * padding,
        }
        child_content = list(
            _region_content(renderer, region_blocks, content_width, child_profile)
        )
        if not child_content:
            continue

        if label := spec.get("label"):
            accent = profile.get("theme", {}).get("accent", "#455369")
            label_style = {"font_size_pt": 9, "foreground": accent}
            if spec.get("band"):
                label_style.update(background=accent, foreground="#FFFFFF")
            label_style.update(spec.get("label_style", {}))
            child_content.insert(
                0,
                _paragraph(
                    renderer,
                    label,
                    label_style,
                    heading=True,
                    keep_with_next=True,
                ),
            )

        if content and stack_gap:
            content.append(Spacer(1, stack_gap))
        child_region = Region(
            parent_content_width,
            tuple(child_content),
            padding,
            spec.get("background"),
            spec.get("min_height_pt", 0),
            border_color=spec.get("border_color"),
            border_width=spec.get("border_width_pt", 0),
            border_style=spec.get("border_style", "solid"),
            corner_radius=spec.get("corner_radius_pt", 0),
            left_rule_color=spec.get("left_rule_color"),
            left_rule_width=spec.get("left_rule_width_pt", 0),
            padding_x=padding_x,
            left_rule_height=spec.get("left_rule_height_pt"),
            left_rule_top=spec.get("left_rule_top_pt"),
        )
        content.append(ParallelRegions((child_region,), 0))
    return content


def _region_content(
    renderer: PdfRenderer, blocks: list[dict], width: float, profile: dict
) -> Iterator:
    yield from _story(renderer, blocks, width, profile)


def _continuation_table_policies(profile: dict, blocks: list[dict]) -> dict:
    policies = {key: dict(policy) for key, policy in profile.get("tables", {}).items()}
    by_id = {block["id"]: block for block in blocks if block["kind"] == "table"}
    inherited_style_keys = (
        "column_groups",
        "column_widths_pct",
        "header_alignments",
        "header_background",
        "header_foreground",
        "border_color",
        "alternate_background",
        "alternate_start",
        "border_width_pt",
        "row_rule",
    )
    for child_id, child_policy in policies.items():
        host_id = child_policy.get("continuation_of")
        if host_id is None:
            continue
        host = by_id.get(host_id)
        host_policy = policies.get(host_id, {})
        host_visible = bool(host and host.get("columns") and host.get("row_ids"))
        host_has_header = host_visible and not host_policy.get("suppress_header")
        if host_visible and "header_style" in host_policy:
            child_policy["header_style"] = {
                **host_policy["header_style"],
                **child_policy.get("header_style", {}),
            }
        if host_visible:
            for key in inherited_style_keys:
                if key not in child_policy and key in host_policy:
                    child_policy[key] = host_policy[key]
            host_policy["_has_continuation"] = True
        if child_policy.get("suppress_header") and not host_has_header:
            child_policy["suppress_header"] = False
        child_policy["_has_continuation"] = True
    return {**profile, "tables": policies}


def _section_rows(row: dict, by_id: dict) -> Iterator[tuple[dict, dict]]:
    """Start each explicitly headed repeat section on a fresh, expandable page."""
    regions = row["regions"]
    ids = regions[0]["block_ids"]
    block = by_id.get(ids[0], {}) if len(regions) == 1 and len(ids) == 1 else {}
    items = block.get("repeat_items", [])
    starts = [
        index
        for index, item in enumerate(items)
        if item["blocks"]
        and item["blocks"][0]["kind"] == "fixed"
        and item["blocks"][0]["level"] == "heading"
    ]
    if not starts or starts[0] != 0:
        yield row, by_id
        return
    for start, end in zip(starts, [*starts[1:], len(items)], strict=True):
        section = {**block, "repeat_items": items[start:end]}
        yield (
            (row if start == 0 else {**row, "page_break_before": True}),
            {ids[0]: section},
        )


def _render_original_layout(
    renderer: PdfRenderer, title: str, document: dict, profile: dict
) -> bytes:
    page, overrides = document["page"], profile.get("page", {})
    theme = profile.get("theme", {})
    default_paper = A4 if page["size"] == "A4" else LETTER
    if page["orientation"] == "landscape":
        default_paper = default_paper[::-1]
    paper = (
        overrides.get("width_pt", default_paper[0]),
        overrides.get("height_pt", default_paper[1]),
    )
    left, right, top, bottom = (
        overrides.get(f"margin_{side}_pt", page["margin_pt"])
        for side in ("left", "right", "top", "bottom")
    )
    width, height = paper[0] - left - right, paper[1] - top - bottom
    require(min(width, height) >= 100, "INVALID_CONTENT", 422)
    accent = theme.get("accent", "#202124")
    rules = colors.HexColor(accent)
    output = BytesIO()
    title_block_id = profile.get("title_block_id")
    title_block = next(
        (block for block in document["blocks"] if block["id"] == title_block_id),
        None,
    )
    display_title = (
        title_block["text"].strip()
        if title_block and title_block["text"].strip()
        else title
    )
    footer_ids = profile.get("footer_block_ids", ())
    title_in_flow = any(
        title_block_id in region["block_ids"]
        for row in profile.get("rows", ())
        for region in row["regions"]
    )
    footer_blocks = [
        block
        for key in footer_ids
        for block in document["blocks"]
        if block["id"] == key
    ]
    flow_ids = {
        key
        for row in profile.get("rows", ())
        for region in row["regions"]
        for key in region["block_ids"]
    }
    header_only_ids = set(profile.get("header_right_block_ids", ())) - flow_ids
    blocks = [
        block
        for block in document["blocks"]
        if (title_in_flow or block["id"] != title_block_id)
        and block["id"] not in footer_ids
        and block["id"] not in header_only_ids
    ]
    profile = _continuation_table_policies(profile, blocks)

    header = profile.get("header_text", page["header"])
    if (
        title_block
        and "header_text" not in profile
        and header.strip() in {title.strip(), display_title, page["header"].strip()}
    ):
        header = ""
    decorations = PageDecorations(
        renderer, page, profile, paper, left, right, top, bottom, header, footer_blocks
    )
    bottom = decorations.body_bottom
    header_gap = profile.get("header_style", {}).get("space_after_pt", 9)
    body_top = top + header_gap - 9
    height = paper[1] - body_top - bottom
    require(
        height >= 100,
        "INVALID_CONTENT",
        422,
        "바닥글을 제외한 본문 높이가 너무 작습니다.",
    )
    profile = {**profile, "_frame_height_pt": height}
    descriptor = profile.get("header_right_text", "")
    templates = []
    by_id = {block["id"]: block for block in blocks}
    rendered_rows = []
    active_descriptor = descriptor
    left_header = header
    active_left_header = header
    for source_row in profile.get("rows", ()):
        for row, elements in _section_rows(source_row, by_id):
            next_descriptor = row.get("header_right_text", descriptor)
            next_left_header = row.get("header_left_text", left_header)
            next_active = (
                next_descriptor
                if not rendered_rows or row.get("page_break_before")
                else active_descriptor
            )
            next_active_left = (
                next_left_header
                if not rendered_rows or row.get("page_break_before")
                else active_left_header
            )
            row_height = height - decorations.header_shift(
                next_active, next_active_left
            )
            require(
                row_height >= 100,
                "INVALID_CONTENT",
                422,
                "머리글을 제외한 본문 높이가 너무 작습니다.",
            )
            row_profile = {**profile, "_frame_height_pt": row_height}
            content = list(_region_row(renderer, elements, width, row_profile, row))
            if content:
                descriptor, active_descriptor = next_descriptor, next_active
                left_header, active_left_header = next_left_header, next_active_left
                rendered_rows.append((row, content))
    descriptor = profile.get("header_right_text", "")
    left_header = header
    for index, row in enumerate([row for row, _ in rendered_rows] or [{}]):
        descriptor = row.get("header_right_text", descriptor)
        left_header = row.get("header_left_text", left_header)
        if index == 0 or row.get("page_break_before"):
            frame_height = height - decorations.header_shift(descriptor, left_header)
            require(
                frame_height >= 100,
                "INVALID_CONTENT",
                422,
                "머리글을 제외한 본문 높이가 너무 작습니다.",
            )
            frame = Frame(
                left,
                bottom,
                width,
                frame_height,
                leftPadding=0,
                rightPadding=0,
                topPadding=0,
                bottomPadding=0,
            )
            templates.append(
                PageTemplate(
                    f"source-{index}",
                    [frame],
                    onPage=decorations.callback(descriptor, left_header),
                )
            )
    pdf = BaseDocTemplate(
        output, pagesize=paper, title=display_title, pageTemplates=templates
    )
    pdf.keepTogetherClass = _SplittableKeepTogether
    story = []
    if kicker := profile.get("kicker"):
        story.append(
            _paragraph(
                renderer,
                kicker,
                {"font_size_pt": 9, "foreground": accent},
                heading=True,
            )
        )
    display_title_style = {
        "font_size_pt": theme.get("title_size_pt", 18),
        "foreground": accent,
        "bold": True,
    }
    if title_block:
        display_title_style.update(title_block.get("style", {}))
    if not title_in_flow:
        story.append(
            _paragraph(
                renderer,
                display_title,
                display_title_style,
                heading=True,
            )
        )
    rule = HRFlowable(
        width="100%", thickness=0.7, color=rules, spaceBefore=4, spaceAfter=19
    )
    story.extend(_region_story(renderer, blocks, width, profile, rule, rendered_rows))
    pdf.build(story, canvasmaker=CountingCanvas)
    return output.getvalue()
