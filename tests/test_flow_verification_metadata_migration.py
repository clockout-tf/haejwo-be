"""양식 검증 메타데이터 키 이관 규칙을 확인한다."""

import importlib.util
from pathlib import Path

import pytest

MIGRATION_PATH = (
    Path(__file__).parents[1]
    / "migrations"
    / "versions"
    / "0040_flow_verification_metadata.py"
)
MIGRATION_SPEC = importlib.util.spec_from_file_location(
    "flow_verification_metadata_migration", MIGRATION_PATH
)
assert MIGRATION_SPEC is not None and MIGRATION_SPEC.loader is not None
MIGRATION = importlib.util.module_from_spec(MIGRATION_SPEC)
MIGRATION_SPEC.loader.exec_module(MIGRATION)


def test_legacy_metadata_is_copied_to_the_current_key():
    metadata = {"source_sha256": "a" * 64}
    schema = {MIGRATION.LEGACY_KEY: metadata}

    updated = MIGRATION._renamed_schema(
        schema, MIGRATION.LEGACY_KEY, MIGRATION.CURRENT_KEY
    )

    assert updated == {MIGRATION.CURRENT_KEY: metadata}
    assert schema == {MIGRATION.LEGACY_KEY: metadata}


def test_current_metadata_without_a_legacy_key_is_unchanged():
    schema = {MIGRATION.CURRENT_KEY: {"source_sha256": "b" * 64}}

    assert (
        MIGRATION._renamed_schema(schema, MIGRATION.LEGACY_KEY, MIGRATION.CURRENT_KEY)
        is None
    )


def test_equal_duplicate_metadata_removes_the_legacy_key():
    metadata = {"source_sha256": "c" * 64}
    schema = {
        MIGRATION.LEGACY_KEY: metadata,
        MIGRATION.CURRENT_KEY: metadata,
    }

    updated = MIGRATION._renamed_schema(
        schema, MIGRATION.LEGACY_KEY, MIGRATION.CURRENT_KEY
    )

    assert updated == {MIGRATION.CURRENT_KEY: metadata}


def test_conflicting_metadata_aborts_migration():
    schema = {
        MIGRATION.LEGACY_KEY: {"source_sha256": "d" * 64},
        MIGRATION.CURRENT_KEY: {"source_sha256": "e" * 64},
    }

    with pytest.raises(RuntimeError, match="서로 다른"):
        MIGRATION._renamed_schema(schema, MIGRATION.LEGACY_KEY, MIGRATION.CURRENT_KEY)


@pytest.mark.parametrize("metadata", [None, [], "invalid"])
def test_invalid_legacy_metadata_aborts_migration(metadata):
    schema = {MIGRATION.LEGACY_KEY: metadata}

    with pytest.raises(RuntimeError, match="형식"):
        MIGRATION._renamed_schema(schema, MIGRATION.LEGACY_KEY, MIGRATION.CURRENT_KEY)
