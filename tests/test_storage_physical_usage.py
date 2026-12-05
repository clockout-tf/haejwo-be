from unittest.mock import Mock

from botocore.exceptions import ClientError

from app.platform.storage.files import S3Storage


def _storage_with_pages(pages: list[dict]) -> S3Storage:
    storage = S3Storage.__new__(S3Storage)
    storage.bucket = "test-bucket"
    storage.client = Mock()
    storage.client.get_paginator.return_value.paginate.return_value = iter(pages)
    return storage


def test_물리저장량은_모든_버전의_크기만_페이지를_넘어_합산한다() -> None:
    storage = _storage_with_pages(
        [
            {
                "Versions": [{"Size": 12}, {"Size": 5}],
                "DeleteMarkers": [{"Key": "hidden", "VersionId": "3"}],
            },
            {"Versions": [{"Size": 7}]},
        ]
    )

    assert storage.physical_usage() == 24
    storage.client.get_paginator.assert_called_once_with("list_object_versions")
    storage.client.get_paginator.return_value.paginate.assert_called_once_with(
        Bucket="test-bucket"
    )


def test_빈_버킷의_물리저장량은_0이다() -> None:
    storage = _storage_with_pages([{}])

    assert storage.physical_usage() == 0


def test_S3_조회_오류의_물리저장량은_미확인으로_반환한다() -> None:
    storage = _storage_with_pages([])
    storage.client.get_paginator.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}},
        "ListObjectVersions",
    )

    assert storage.physical_usage() is None
