"""Update the BE image in the two Kustomize manifests used by deployment CI."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

TARGET_IMAGE = "ghcr.io/clockout-tf/haejwo-be"
IMAGE_FIELDS = {"name", "newName", "newTag", "digest"}
MANIFESTS = (
    Path("apps/haejwo-api/kustomization.yaml"),
    Path("apps/haejwo-workers/kustomization.yaml"),
)
IMAGE_SECTION_PATTERN = re.compile(r"images:[ \t]*(?:#.*)?")
ITEM_PATTERN = re.compile(
    r"(?P<indent> *)-[ \t]+(?P<key>[A-Za-z_][A-Za-z0-9_-]*):(?P<value>.*)"
)
FIELD_PATTERN = re.compile(
    r"(?P<indent> +)(?P<key>[A-Za-z_][A-Za-z0-9_-]*):(?P<value>.*)"
)


class ManifestError(ValueError):
    """The manifest does not use the supported Kustomize image-list format."""


@dataclass
class ImageItem:
    start_line: int
    fields: dict[str, tuple[int, bool, str]] = field(default_factory=dict)


def _line_body(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\n", "\r")):
        return line[:-1]
    return line


def _line_ending(line: str) -> str:
    body = _line_body(line)
    return line[len(body) :]


def _indent(line: str) -> int:
    whitespace = line[: len(line) - len(line.lstrip(" \t"))]
    if "\t" in whitespace:
        raise ManifestError("탭 들여쓰기는 지원하지 않음")
    return len(whitespace)


def _scalar_value(value: str, line_number: int) -> str:
    candidate = value.strip()
    if not candidate:
        raise ManifestError(f"{line_number}행: 한 줄 scalar 값이 필요함")

    if candidate[0] in {"'", '"'}:
        quote = candidate[0]
        closing_quote = candidate.find(quote, 1)
        if closing_quote < 0:
            raise ManifestError(f"{line_number}행: 닫히지 않은 따옴표")
        suffix = candidate[closing_quote + 1 :].strip()
        if suffix and not suffix.startswith("#"):
            raise ManifestError(f"{line_number}행: 지원하지 않는 scalar 형식")
        result = candidate[1:closing_quote]
    else:
        comment = re.search(r"[ \t]+#", candidate)
        result = candidate[: comment.start()] if comment else candidate
        result = result.strip()
        if not result or result[0] in "&*!|>[]{}":
            raise ManifestError(f"{line_number}행: 지원하지 않는 scalar 형식")

    if any(character in result for character in "\r\n"):
        raise ManifestError(f"{line_number}행: 여러 줄 scalar는 지원하지 않음")
    return result


def _add_field(
    item: ImageItem,
    key: str,
    raw_value: str,
    line_index: int,
    is_item_start: bool,
) -> None:
    if key not in IMAGE_FIELDS:
        raise ManifestError(f"지원하지 않는 이미지 필드: {key}")
    if key in item.fields:
        raise ManifestError(f"이미지 항목의 {key} 필드가 중복됨")
    item.fields[key] = (
        line_index,
        is_item_start,
        _scalar_value(raw_value, line_index + 1),
    )


def _images_bounds(lines: list[str]) -> tuple[int, int]:
    sections = [
        index
        for index, line in enumerate(lines)
        if IMAGE_SECTION_PATTERN.fullmatch(_line_body(line))
    ]
    if len(sections) != 1:
        raise ManifestError("images 블록이 없거나 중복됨")

    start = sections[0]
    end = len(lines)
    for index in range(start + 1, len(lines)):
        body = _line_body(lines[index])
        if not body.strip() or body.lstrip().startswith("#"):
            continue
        indentation = _indent(body)
        if indentation == 0 and not body.startswith("-"):
            end = index
            break
    return start, end


def _parse_image_items(content: str) -> tuple[list[str], list[ImageItem]]:
    """Parse a restricted block-list form, independent of field order.

    Image fields must be scalar values on one line with two-space indentation
    beneath each sequence item. Nested values and other YAML constructs fail
    before either manifest is written.
    """
    lines = content.splitlines(keepends=True)
    section_start, section_end = _images_bounds(lines)
    first_item_line = None
    list_indent = None

    for index in range(section_start + 1, section_end):
        body = _line_body(lines[index])
        if not body.strip() or body.lstrip().startswith("#"):
            continue
        match = ITEM_PATTERN.fullmatch(body)
        if match is None:
            raise ManifestError(f"{index + 1}행: 지원하지 않는 images 블록 구조")
        first_item_line = index
        list_indent = len(match.group("indent"))
        break

    if first_item_line is None or list_indent is None:
        return lines, []

    items: list[ImageItem] = []
    current: ImageItem | None = None
    field_indent = list_indent + 2

    for index in range(first_item_line, section_end):
        body = _line_body(lines[index])
        if not body.strip() or body.lstrip().startswith("#"):
            continue
        indentation = _indent(body)

        if indentation == list_indent:
            match = ITEM_PATTERN.fullmatch(body)
            if match is None:
                raise ManifestError(f"{index + 1}행: 지원하지 않는 이미지 항목 시작")
            if current is not None:
                items.append(current)
            current = ImageItem(index)
            _add_field(
                current,
                match.group("key"),
                match.group("value"),
                index,
                True,
            )
        elif indentation == field_indent and current is not None:
            match = FIELD_PATTERN.fullmatch(body)
            if match is None:
                raise ManifestError(f"{index + 1}행: 지원하지 않는 이미지 필드 형식")
            _add_field(
                current,
                match.group("key"),
                match.group("value"),
                index,
                False,
            )
        elif indentation > list_indent:
            match = FIELD_PATTERN.fullmatch(body)
            if match is not None:
                raise ManifestError(
                    f"{index + 1}행: {match.group('key')} 필드 들여쓰기를 지원하지 않음"
                )
            raise ManifestError(f"{index + 1}행: 중첩 구조는 지원하지 않음")
        else:
            raise ManifestError(f"{index + 1}행: 중첩되거나 잘못된 들여쓰기 구조")

    if current is not None:
        items.append(current)

    for item in items:
        if "name" not in item.fields:
            raise ManifestError(
                f"{item.start_line + 1}행: 이미지 항목에 name 필드가 없어 안전하게 구분할 수 없음"
            )
    return lines, items


def _replace_field(lines: list[str], item: ImageItem, key: str, value: str) -> None:
    line_index, is_item_start, _ = item.fields[key]
    line = lines[line_index]
    body = _line_body(line)
    ending = _line_ending(line)
    pattern = (
        rf"(?P<prefix> *-[ \t]+{key}:[ \t]*)(?P<value>.*)"
        if is_item_start
        else rf"(?P<prefix> +{key}:[ \t]*)(?P<value>.*)"
    )
    match = re.fullmatch(pattern, body)
    if match is None:
        raise ManifestError(f"{line_index + 1}행: {key} 필드 위치를 확인할 수 없음")

    raw_value = match.group("value")
    comment = re.search(r"[ \t]+(#.*)$", raw_value)
    suffix = f" {comment.group(1)}" if comment else ""
    lines[line_index] = f"{match.group('prefix')}{value}{suffix}{ending}"


def _target_item(content: str) -> tuple[list[str], ImageItem]:
    lines, items = _parse_image_items(content)
    targets = [item for item in items if item.fields["name"][2] == TARGET_IMAGE]
    if not targets:
        raise ManifestError(f"대상 이미지 누락: {TARGET_IMAGE}")
    if len(targets) != 1:
        raise ManifestError(f"대상 이미지 중복: {TARGET_IMAGE}")
    return lines, targets[0]


def _updated_manifest(content: str, tag: str, digest: str) -> str:
    lines, target = _target_item(content)
    for field_name in ("newTag", "digest"):
        if field_name not in target.fields:
            raise ManifestError(f"BE 이미지 항목의 {field_name} 필드가 없음")

    _replace_field(lines, target, "newTag", tag)
    _replace_field(lines, target, "digest", digest)
    updated = "".join(lines)

    _, verified_target = _target_item(updated)
    if (
        verified_target.fields["newTag"][2] != tag
        or verified_target.fields["digest"][2] != digest
    ):
        raise ManifestError("BE 이미지 항목의 TAG·DIGEST 재검증 실패")
    return updated


def main(arguments: list[str]) -> int:
    if len(arguments) != 2:
        raise SystemExit("사용법: update_infra_image_manifests.sh TAG DIGEST")
    tag, digest = arguments
    if any(ord(character) < 32 or character == "#" for character in tag + digest):
        raise SystemExit("TAG·DIGEST에 제어문자나 주석 문자를 사용할 수 없음")

    pending_writes: list[tuple[Path, str]] = []
    for path in MANIFESTS:
        try:
            with path.open(encoding="utf-8", newline="") as manifest:
                original = manifest.read()
            pending_writes.append((path, _updated_manifest(original, tag, digest)))
        except (OSError, ManifestError) as error:
            raise SystemExit(f"{path}: {error}") from None

    for path, updated in pending_writes:
        with path.open("w", encoding="utf-8", newline="") as manifest:
            manifest.write(updated)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
