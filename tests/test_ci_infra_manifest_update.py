"""API와 STT 이미지 태그 갱신 범위를 확인한다."""

from pathlib import Path

from scripts.ci import update_infra_image_manifests as updater


def test_배포이미지갱신은_api와_stt_digest를_각자_바꾼다(tmp_path, monkeypatch):
    api_manifest = tmp_path / "api.yaml"
    workers_manifest = tmp_path / "workers.yaml"
    api_manifest.write_text(
        "images:\n  - name: ghcr.io/clockout-tf/haejwo-be\n"
        "    newTag: api-000000000000-1-1\n"
        "    digest: sha256:" + "0" * 64 + "\n",
        encoding="utf-8",
    )
    workers_manifest.write_text(
        "images:\n  - name: ghcr.io/clockout-tf/haejwo-be\n"
        "    newTag: api-000000000000-1-1\n"
        "    digest: sha256:" + "0" * 64 + "\n"
        "  - name: ghcr.io/clockout-tf/haejwo-be-stt\n"
        "    newTag: stt-000000000000-1-1\n"
        "    digest: sha256:" + "1" * 64 + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        updater, "MANIFESTS", (Path(api_manifest), Path(workers_manifest))
    )
    monkeypatch.setattr(updater, "STT_MANIFEST", Path(workers_manifest))

    assert (
        updater.main(
            [
                "api-abcdef012345-2-1",
                "sha256:" + "2" * 64,
                "stt-abcdef012345-2-1",
                "sha256:" + "3" * 64,
            ]
        )
        == 0
    )

    assert "newTag: api-abcdef012345-2-1" in api_manifest.read_text()
    assert "digest: sha256:" + "2" * 64 in api_manifest.read_text()
    updated_workers = workers_manifest.read_text()
    assert "newTag: api-abcdef012345-2-1" in updated_workers
    assert "newTag: stt-abcdef012345-2-1" in updated_workers
    assert "digest: sha256:" + "3" * 64 in updated_workers
