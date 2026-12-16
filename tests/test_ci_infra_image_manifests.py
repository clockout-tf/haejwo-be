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


def _seed_manifests(root: Path, content: str | None = None) -> None:
    manifest_content = (
        content if content is not None else "images:\n" + TARGET_BLOCK + OTHER_BLOCK
    )
    for manifest in MANIFESTS:
        path = root / manifest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(manifest_content.encode())


def _update_manifests(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), TAG, DIGEST],
        cwd=root,
        capture_output=True,
        check=False,
        text=True,
    )


def _manifest_bytes(root: Path) -> dict[Path, bytes]:
    return {manifest: (root / manifest).read_bytes() for manifest in MANIFESTS}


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

    original = _manifest_bytes(tmp_path)
    repeated = _update_manifests(tmp_path)

    assert repeated.returncode == 0, repeated.stderr
    assert original == _manifest_bytes(tmp_path)


def test_주석과_CRLF와_다른이미지내용을보존한다(tmp_path: Path):
    content = (
        f"images:\r\n  - digest: {OLD_DIGEST} # digest 주석\r\n"
        f"    name: '{IMAGE_NAME}' # 이름 주석\r\n"
        f'    newTag: "{OLD_TAG}" # 태그 주석\r\n'
        "  # 이미지 구분 주석\r\n"
        f"  - newName: {OTHER_IMAGE}\r\n"
        f"    digest: {OTHER_DIGEST}\r\n"
        f"    name: {OTHER_IMAGE}\r\n"
        f"    newTag: {OTHER_TAG}\r\n"
    )
    _seed_manifests(tmp_path, content)

    result = _update_manifests(tmp_path)

    assert result.returncode == 0, result.stderr
    expected = (
        f"images:\r\n  - digest: {DIGEST} # digest 주석\r\n"
        f"    name: '{IMAGE_NAME}' # 이름 주석\r\n"
        f'    newTag: "{TAG}" # 태그 주석\r\n'
        "  # 이미지 구분 주석\r\n"
        f"  - newName: {OTHER_IMAGE}\r\n"
        f"    digest: {OTHER_DIGEST}\r\n"
        f"    name: {OTHER_IMAGE}\r\n"
        f"    newTag: {OTHER_TAG}\r\n"
    ).encode()
    assert all((tmp_path / manifest).read_bytes() == expected for manifest in MANIFESTS)


def test_잘못된_YAML이면두매니페스트를변경하지않는다(tmp_path: Path):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    workers_manifest.write_text("images: [\n")
    original = _manifest_bytes(tmp_path)

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert "YAML 문법 오류" in result.stderr
    assert original == _manifest_bytes(tmp_path)


@pytest.mark.parametrize(
    ("bad_field", "expected_error"),
    (
        ("digest:old", "YAML 문법 오류"),
        ("digest:", "비어 있지 않은 한 줄 문자열"),
        ("digest: # 값 대신 주석만 존재", "비어 있지 않은 한 줄 문자열"),
        ('digest: ""', "비어 있지 않은 한 줄 문자열"),
        (f"digest: &beDigest {OLD_DIGEST}", "anchor·alias"),
    ),
)
def test_잘못된_BE필드값이면두매니페스트를변경하지않는다(
    tmp_path: Path, bad_field: str, expected_error: str
):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    workers_manifest.write_text(
        "images:\n"
        f"  - {bad_field}\n"
        f"    name: {IMAGE_NAME}\n"
        f"    newTag: {OLD_TAG}\n" + OTHER_BLOCK
    )
    original = _manifest_bytes(tmp_path)

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert original == _manifest_bytes(tmp_path)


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
    original = _manifest_bytes(tmp_path)

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert original == _manifest_bytes(tmp_path)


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
    original = _manifest_bytes(tmp_path)

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert f"BE 이미지 항목의 {missing_field} 필드가 없음" in result.stderr
    assert original == _manifest_bytes(tmp_path)


def test_name이없는_newName항목은_전체변경전에거부한다(tmp_path: Path):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    unsupported_item = f"""  - newName: {OTHER_IMAGE}
    digest: {OTHER_DIGEST}
"""
    workers_manifest.write_text(
        workers_manifest.read_text().replace(OTHER_BLOCK, unsupported_item, 1)
    )
    original = _manifest_bytes(tmp_path)

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert "name 필드가 없음" in result.stderr
    assert original == _manifest_bytes(tmp_path)
