#!/usr/bin/env bash
set -euo pipefail

tag="${1:?TAG is required}"
digest="${2:?DIGEST is required}"

for file in apps/haejwo-api/kustomization.yaml apps/haejwo-workers/kustomization.yaml; do
    python3 - "$file" "$tag" "$digest" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
tag, digest = sys.argv[2:]
target_name = "ghcr.io/clockout-tf/haejwo-be"
original = path.read_text()
lines = original.splitlines()

images_sections = [
    index
    for index, line in enumerate(lines)
    if re.fullmatch(r"images:\s*(?:#.*)?", line)
]
if len(images_sections) != 1:
    raise SystemExit(f"{path}: images 블록이 없거나 중복됨")

section_start = images_sections[0]
section_end = len(lines)
items = []
for index in range(section_start + 1, len(lines)):
    line = lines[index]
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    indent = len(line) - len(line.lstrip(" "))
    if indent == 0:
        section_end = index
        break
    match = re.fullmatch(
        r"(?P<indent> *)-\s+name:\s*(?P<name>[^#]+?)\s*(?:#.*)?", line
    )
    if match:
        image_name = match.group("name").strip().strip("\"'")
        items.append((index, len(match.group("indent")), image_name))

targets = [item for item in items if item[2] == target_name]
if not targets:
    raise SystemExit(f"{path}: 대상 이미지 누락: {target_name}")
if len(targets) != 1:
    raise SystemExit(f"{path}: 대상 이미지 중복: {target_name}")

item_start, item_indent, _ = targets[0]
item_end = next(
    (
        index
        for index, indent, _ in items
        if index > item_start and indent == item_indent
    ),
    section_end,
)
field_indent = item_indent + 2
field_indexes = {}
for field in ("newTag", "digest"):
    pattern = re.compile(rf"^ {{{field_indent}}}{field}:[ \t]*")
    field_indexes[field] = [
        index
        for index in range(item_start + 1, item_end)
        if pattern.match(lines[index])
    ]
    if len(field_indexes[field]) != 1:
        raise SystemExit(f"{path}: 대상 이미지의 {field} 필드가 없거나 중복됨")

for field, value in (("newTag", tag), ("digest", digest)):
    index = field_indexes[field][0]
    prefix_match = re.match(rf"^( {{{field_indent}}}{field}:[ \t]*)", lines[index])
    if prefix_match is None:
        raise SystemExit(f"{path}: 대상 이미지의 {field} 필드 형식이 잘못됨")
    comment = re.search(r"[ \t]+(#.*)$", lines[index])
    suffix = f" {comment.group(1)}" if comment else ""
    lines[index] = f"{prefix_match.group(1)}{value}{suffix}"

for field, expected in (("newTag", tag), ("digest", digest)):
    index = field_indexes[field][0]
    actual = lines[index].split(":", 1)[1].split("#", 1)[0].strip()
    if actual != expected:
        raise SystemExit(f"{path}: 대상 이미지의 {field} 반영 확인 실패")

trailing_newline = original.endswith("\n")
path.write_text("\n".join(lines) + ("\n" if trailing_newline else ""))
PY
done
