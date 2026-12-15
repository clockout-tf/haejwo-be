"""Update the BE image in the two Kustomize manifests used by deployment CI."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

TARGET_IMAGE = "ghcr.io/clockout-tf/haejwo-be"
IMAGE_FIELDS = {"name", "newName", "newTag", "digest"}
MANIFESTS = (
    Path("apps/haejwo-api/kustomization.yaml"),
    Path("apps/haejwo-workers/kustomization.yaml"),
)
TAG_PATTERN = re.compile(r"api-[0-9a-f]{12}-[0-9]+-[0-9]+")
DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")


class ManifestError(ValueError):
    """The manifest is invalid or does not use the supported Kustomize shape."""


def _parse_document(content: str, path: str) -> Node:
    try:
        events = list(yaml.parse(content, Loader=yaml.SafeLoader))
        if any(
            isinstance(event, AliasEvent) or getattr(event, "anchor", None) is not None
            for event in events
        ):
            raise ManifestError(f"{path}: YAML anchor·alias는 안전하게 갱신할 수 없음")
        documents = list(yaml.compose_all(content, Loader=yaml.SafeLoader))
    except yaml.YAMLError as error:
        raise ManifestError(f"{path}: YAML 문법 오류: {error}") from None

    if len(documents) != 1 or documents[0] is None:
        raise ManifestError(f"{path}: YAML 문서는 하나의 값이어야 함")
    return documents[0]


def _mapping_entries(node: Node, path: str, description: str) -> dict[str, Node]:
    if not isinstance(node, MappingNode):
        raise ManifestError(f"{path}: {description}은 YAML mapping이어야 함")

    entries: dict[str, Node] = {}
    for key_node, value_node in node.value:
        if (
            not isinstance(key_node, ScalarNode)
            or key_node.tag != "tag:yaml.org,2002:str"
        ):
            raise ManifestError(f"{path}: {description}의 키는 문자열이어야 함")
        key = key_node.value
        if key in entries:
            raise ManifestError(f"{path}: {description}의 {key} 키가 중복됨")
        entries[key] = value_node
    return entries


def _string_value(node: Node, path: str, description: str) -> str:
    if (
        not isinstance(node, ScalarNode)
        or node.tag != "tag:yaml.org,2002:str"
        or not node.value.strip()
        or node.style not in (None, "'", '"')
    ):
        raise ManifestError(
            f"{path}: {description}은 비어 있지 않은 한 줄 문자열이어야 함"
        )
    return node.value


def _image_items(content: str, path: str) -> list[dict[str, Node]]:
    document = _parse_document(content, path)
    root = _mapping_entries(document, path, "최상위 값")
    if "images" not in root:
        raise ManifestError(f"{path}: images 블록이 없음")
    images = root["images"]
    if not isinstance(images, SequenceNode):
        raise ManifestError(f"{path}: images 블록은 YAML sequence이어야 함")

    items: list[dict[str, Node]] = []
    for index, item_node in enumerate(images.value, start=1):
        description = f"images 항목 {index}"
        fields = _mapping_entries(item_node, path, description)
        unknown_fields = fields.keys() - IMAGE_FIELDS
        if unknown_fields:
            raise ManifestError(
                f"{path}: {description}의 지원하지 않는 필드: "
                f"{', '.join(sorted(unknown_fields))}"
            )
        if "name" not in fields:
            raise ManifestError(f"{path}: {description}에 name 필드가 없음")
        for field_name, value_node in fields.items():
            _string_value(value_node, path, f"{description}.{field_name}")
        items.append(fields)
    return items


def _target_fields(content: str, path: str) -> dict[str, Node]:
    targets = [
        fields
        for fields in _image_items(content, path)
        if _string_value(fields["name"], path, "images.name") == TARGET_IMAGE
    ]
    if not targets:
        raise ManifestError(f"{path}: 대상 이미지 누락: {TARGET_IMAGE}")
    if len(targets) != 1:
        raise ManifestError(f"{path}: 대상 이미지 중복: {TARGET_IMAGE}")
    target = targets[0]
    for field_name in ("newTag", "digest"):
        if field_name not in target:
            raise ManifestError(f"{path}: BE 이미지 항목의 {field_name} 필드가 없음")
    return target


def _replacement(value: str, style: str | None) -> str:
    if style == "'":
        return f"'{value}'"
    if style == '"':
        return f'"{value}"'
    return value


def _updated_manifest(content: str, tag: str, digest: str, path: str) -> str:
    fields = _target_fields(content, path)
    replacements: list[tuple[int, int, str]] = []
    for field_name, value in (("newTag", tag), ("digest", digest)):
        node = fields[field_name]
        assert isinstance(node, ScalarNode)
        replacements.append(
            (
                node.start_mark.index,
                node.end_mark.index,
                _replacement(value, node.style),
            )
        )

    updated = content
    for start, end, value in sorted(replacements, reverse=True):
        updated = updated[:start] + value + updated[end:]

    verified = _target_fields(updated, path)
    if (
        _string_value(verified["newTag"], path, "BE 이미지 newTag") != tag
        or _string_value(verified["digest"], path, "BE 이미지 digest") != digest
    ):
        raise ManifestError(f"{path}: BE 이미지 TAG·DIGEST 재검증 실패")
    return updated


def _validate_arguments(tag: str, digest: str) -> None:
    if not TAG_PATTERN.fullmatch(tag):
        raise ManifestError("TAG 형식 오류")
    if not DIGEST_PATTERN.fullmatch(digest):
        raise ManifestError("DIGEST 형식 오류")


def main(arguments: list[str]) -> int:
    if len(arguments) != 2:
        raise SystemExit("사용법: update_infra_image_manifests.sh TAG DIGEST")
    tag, digest = arguments
    try:
        _validate_arguments(tag, digest)
        pending_writes: list[tuple[Path, str]] = []
        for path in MANIFESTS:
            with path.open(encoding="utf-8", newline="") as manifest:
                original = manifest.read()
            pending_writes.append(
                (path, _updated_manifest(original, tag, digest, str(path)))
            )
    except (OSError, ManifestError) as error:
        raise SystemExit(str(error)) from None

    for path, updated in pending_writes:
        with path.open("w", encoding="utf-8", newline="") as manifest:
            manifest.write(updated)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
