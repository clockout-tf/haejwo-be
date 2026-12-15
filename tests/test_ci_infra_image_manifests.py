import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "ci"
    / "update_infra_image_manifests.sh"
)
TAG = "api-123456789abc-123456789-1"
DIGEST = "sha256:123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0"
IMAGE_NAME = "ghcr.io/clockout-tf/haejwo-be"
OTHER_IMAGE = "ghcr.io/clockout-tf/another-service"
OLD_TAG = "api-000000000000-0-0"
OLD_DIGEST = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
OTHER_TAG = "another-000000000000-0-0"
OTHER_DIGEST = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
MANIFESTS = (
    Path("apps/haejwo-api/kustomization.yaml"),
    Path("apps/haejwo-workers/kustomization.yaml"),
)
TARGET_BLOCK = f"""  - digest: {OLD_DIGEST}
    name: {IMAGE_NAME}
    newTag: {OLD_TAG}
"""
TARGET_WITHOUT_NEW_TAG = f"""  - digest: {OLD_DIGEST}
    name: {IMAGE_NAME}
"""
TARGET_WITHOUT_DIGEST = f"""  - newTag: {OLD_TAG}
    name: {IMAGE_NAME}
"""
OTHER_BLOCK = f"""  - newName: {OTHER_IMAGE}
    digest: {OTHER_DIGEST}
    name: {OTHER_IMAGE}
    newTag: {OTHER_TAG}
"""


def _seed_manifests(root: Path) -> None:
    content = "images:\n" + TARGET_BLOCK + OTHER_BLOCK
    for manifest in MANIFESTS:
        path = root / manifest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _update_manifests(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), TAG, DIGEST],
        cwd=root,
        capture_output=True,
        check=False,
        text=True,
    )


def test_대상_BE이미지만갱신하고_동일값은다시변경하지않는다(tmp_path: Path):
    _seed_manifests(tmp_path)

    result = _update_manifests(tmp_path)

    assert result.returncode == 0, result.stderr
    updated_target = f"""  - digest: {DIGEST}
    name: {IMAGE_NAME}
    newTag: {TAG}
"""
    expected = "images:\n" + updated_target + OTHER_BLOCK
    for manifest in MANIFESTS:
        assert (tmp_path / manifest).read_text() == expected

    original = {manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS}
    repeated = _update_manifests(tmp_path)

    assert repeated.returncode == 0, repeated.stderr
    assert original == {
        manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS
    }


def test_대상_BE이미지의_newTag들여쓰기가잘못되면실패한다(tmp_path: Path):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    content = workers_manifest.read_text()
    malformed_target = TARGET_BLOCK.replace("    newTag:", "     newTag:")
    workers_manifest.write_text(content.replace(TARGET_BLOCK, malformed_target, 1))

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert "newTag 필드 들여쓰기를 지원하지 않음" in result.stderr
    assert str(MANIFESTS[1]) in result.stderr


@pytest.mark.parametrize("case", ("missing", "duplicate"))
def test_대상_BE이미지가없거나중복이면실패한다(tmp_path: Path, case: str):
    _seed_manifests(tmp_path)
    api_manifest = tmp_path / MANIFESTS[0]
    content = api_manifest.read_text()
    if case == "missing":
        content = content.replace(TARGET_BLOCK, "", 1)
        expected_error = "대상 이미지 누락"
    else:
        content = content.replace(TARGET_BLOCK, TARGET_BLOCK * 2, 1)
        expected_error = "대상 이미지 중복"
    api_manifest.write_text(content)

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert str(MANIFESTS[0]) in result.stderr


@pytest.mark.parametrize(
    ("missing_field", "target_without_field"),
    (
        ("newTag", TARGET_WITHOUT_NEW_TAG),
        ("digest", TARGET_WITHOUT_DIGEST),
    ),
)
def test_BE필드누락과_newName으로시작하는_다음항목을혼동하지않는다(
    tmp_path: Path,
    missing_field: str,
    target_without_field: str,
):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    workers_manifest.write_text(
        workers_manifest.read_text().replace(TARGET_BLOCK, target_without_field, 1)
    )
    original = {manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS}

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert f"BE 이미지 항목의 {missing_field} 필드가 없음" in result.stderr
    assert original == {
        manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS
    }


def test_name이없는_newName항목은_전체변경전에거부한다(tmp_path: Path):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    unsupported_item = f"""  - newName: {OTHER_IMAGE}
    digest: {OTHER_DIGEST}
"""
    workers_manifest.write_text(
        workers_manifest.read_text().replace(OTHER_BLOCK, unsupported_item, 1)
    )
    original = {manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS}

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert "이미지 항목에 name 필드가 없어 안전하게 구분할 수 없음" in result.stderr
    assert original == {
        manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS
    }
