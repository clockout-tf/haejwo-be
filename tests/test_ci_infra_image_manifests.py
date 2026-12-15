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
MANIFESTS = (
    Path("apps/haejwo-api/kustomization.yaml"),
    Path("apps/haejwo-workers/kustomization.yaml"),
)


def _seed_manifests(root: Path) -> None:
    content = """images:
  - name: ghcr.io/clockout-tf/haejwo-be
    newTag: api-000000000000-0-0
    digest: sha256:0000000000000000000000000000000000000000000000000000000000000000
"""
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


def test_두_매니페스트를_갱신하고_같은_값은_다시_변경하지_않는다(tmp_path: Path):
    _seed_manifests(tmp_path)

    result = _update_manifests(tmp_path)

    assert result.returncode == 0, result.stderr
    expected = {
        "    newTag: api-123456789abc-123456789-1",
        "    digest: sha256:123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0",
    }
    for manifest in MANIFESTS:
        lines = (tmp_path / manifest).read_text().splitlines()
        assert expected <= set(lines)

    original = {manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS}
    repeated = _update_manifests(tmp_path)

    assert repeated.returncode == 0, repeated.stderr
    assert original == {
        manifest: (tmp_path / manifest).read_bytes() for manifest in MANIFESTS
    }


@pytest.mark.parametrize("field", ("newTag", "digest"))
def test_한쪽_매니페스트의_필드_형식이_다르면_실패한다(tmp_path: Path, field: str):
    _seed_manifests(tmp_path)
    workers_manifest = tmp_path / MANIFESTS[1]
    content = workers_manifest.read_text()
    workers_manifest.write_text(content.replace(f"    {field}:", f"     {field}:"))

    result = _update_manifests(tmp_path)

    assert result.returncode != 0
    assert f"{field} 반영 확인 실패" in result.stderr
    assert str(MANIFESTS[1]) in result.stderr
