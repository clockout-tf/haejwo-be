"""Release identifiers for immutable public template catalog versions."""

CURRENT_PUBLIC_CATALOG_VERSION = 4
PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION = {
    1: "b02cdb515af2d5884bf4e285b83c63ecfdcb88915453987c8dd85fa79c60ea31",
    2: "ac22418247fc5b2e90f6e082ab2690ab67aeae47d01aaf2859414cc3c9a88710",
    3: "ac5e988ebc015d2e10566448c12b11d5b7e2e50f64d52492128317cc039842bb",
    4: "354f7680ef22d55ac7b74985fda499294fef0ab337fc4543ed074d35f8c9a757",
}
PUBLIC_CATALOG_TEMPLATE_KEYS = frozenset(
    {
        "D01-02",
        "D03-01",
        "D03-02",
        "D04-01",
        "D04-02",
        "D04-03",
        "D04-04",
        "D04-05",
        "D05-01",
        "D05-02",
        "D05-03",
        "D05-04",
        "D05-05",
        "D06-01",
        "D06-02",
        "D07-01",
        "D07-02",
        "D08-01",
        "D08-02",
        "D08-03",
        "D09-01",
        "D09-02",
        "D10-01",
        "D10-02",
        "D10-03",
        "D10-04",
        "D11-01",
        "D11-02",
        "D11-03",
        "D13-01",
    }
)
PUBLIC_CATALOG_V3_TEMPLATE_KEYS = frozenset(
    {
        "D03-01",
        "D04-01",
        "D04-02",
        "D04-03",
        "D04-04",
        "D04-05",
        "D06-01",
        "D08-03",
        "D11-01",
    }
)
PUBLIC_CATALOG_V4_TEMPLATE_KEYS = frozenset({"D11-01"})
PUBLIC_CATALOG_TEMPLATE_VERSIONS_BY_RELEASE = {
    1: dict.fromkeys(PUBLIC_CATALOG_TEMPLATE_KEYS, 1),
    2: dict.fromkeys(PUBLIC_CATALOG_TEMPLATE_KEYS, 2),
    3: {
        key: 3 if key in PUBLIC_CATALOG_V3_TEMPLATE_KEYS else 2
        for key in PUBLIC_CATALOG_TEMPLATE_KEYS
    },
    4: {
        key: 4
        if key in PUBLIC_CATALOG_V4_TEMPLATE_KEYS
        else 3
        if key in PUBLIC_CATALOG_V3_TEMPLATE_KEYS
        else 2
        for key in PUBLIC_CATALOG_TEMPLATE_KEYS
    },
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
    manifest_sha256: str | None,
    template_key: str | None,
    template_version: int | None,
) -> bool:
    release = catalog_release_for_manifest(manifest_sha256)
    versions = PUBLIC_CATALOG_TEMPLATE_VERSIONS_BY_RELEASE.get(release)
    if (
        versions is None
        or not isinstance(template_key, str)
        or template_key not in versions
    ):
        return False
    return template_version is None or (
        type(template_version) is int and versions[template_key] == template_version
    )
