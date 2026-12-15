"""Release identifiers for immutable public template catalog versions."""

CURRENT_PUBLIC_CATALOG_VERSION = 3
PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION = {
    1: "b02cdb515af2d5884bf4e285b83c63ecfdcb88915453987c8dd85fa79c60ea31",
    2: "ac22418247fc5b2e90f6e082ab2690ab67aeae47d01aaf2859414cc3c9a88710",
    3: "ac5e988ebc015d2e10566448c12b11d5b7e2e50f64d52492128317cc039842bb",
}


def catalog_release_for_manifest(manifest_sha256: str | None) -> int | None:
    return next(
        (
            version
            for version, expected in PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION.items()
            if manifest_sha256 == expected
        ),
        None,
    )


def catalog_manifest_supports_template(
    manifest_sha256: str | None, template_version: int
) -> bool:
    release = catalog_release_for_manifest(manifest_sha256)
    return release is not None and release >= template_version
