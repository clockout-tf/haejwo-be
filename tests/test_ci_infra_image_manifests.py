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
TARGET_BLOCK = f"""  - name: {IMAGE_NAME}
    newTag: {OLD_TAG}
    digest: {OLD_DIGEST}
"""
OTHER_BLOCK = f"""  - name: {OTHER_IMAGE}
    newTag: {OTHER_TAG}
    digest: {OTHER_DIGEST}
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
    updated_target = f"""  - name: {IMAGE_NAME}
    newTag: {TAG}
    digest: {DIGEST}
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


@pytest.mark.parametrize("field", ("newTag", "digest"))
def test_대상_BE이미지의_필드형식이잘못되면실패한다(tmp_path: Path, field: str):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    content = workers_manifest.read_text()
    malformed_target = TARGET_BLOCK.replace(f"    {field}:", f"     {field}:")
    workers_manifest.write_text(content.replace(TARGET_BLOCK, malformed_target, 1))

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert f"{field} 필드가 없거나 중복됨" in result.stderr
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
