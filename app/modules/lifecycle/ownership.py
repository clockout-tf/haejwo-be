"""Dispatch selected retention identities to explicitly declared owners."""

from __future__ import annotations

from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping

from app.modules.auth import RETENTION as AUTH
from app.modules.delivery import RETENTION as DELIVERY
from app.modules.document import RETENTION as DOCUMENT
from app.modules.evidence import RETENTION as EVIDENCE
from app.modules.lifecycle.retention import RETENTION as LIFECYCLE
from app.modules.reminder import RETENTION as REMINDER
from app.modules.report import RETENTION as REPORT
from app.modules.review import RETENTION as REVIEW
from app.modules.service_ops import RETENTION as SERVICE_OPS
from app.modules.settings import RETENTION as SETTINGS
from app.modules.support import RETENTION as SUPPORT
from app.modules.transcription import RETENTION as TRANSCRIPTION
from app.modules.workflow import RETENTION as WORKFLOW
from app.platform.database.retention_contract import RETENTION as DATABASE
from app.platform.database.schema import SPEC
from app.platform.storage.retention import RETENTION as STORAGE

if TYPE_CHECKING:
    from app.platform.database.retention import RetentionOwner


@lru_cache(maxsize=1)
def retention_owners() -> Mapping[str, RetentionOwner]:
    registry = {}
    for contract in (
        AUTH,
        SETTINGS,
        WORKFLOW,
        DATABASE,
        STORAGE,
        DOCUMENT,
        TRANSCRIPTION,
        REPORT,
        REVIEW,
        DELIVERY,
        SERVICE_OPS,
        SUPPORT,
        EVIDENCE,
        REMINDER,
        LIFECYCLE,
    ):
        for table in contract.tables:
            if table in registry:
                raise RuntimeError(f"Duplicate retention owner: {table}")
            registry[table] = contract
    if set(registry) != set(SPEC):
        raise RuntimeError(
            "Retention ownership must cover the complete database schema"
        )
    return MappingProxyType(registry)
