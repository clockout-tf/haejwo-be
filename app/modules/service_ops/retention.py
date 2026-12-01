"""서비스 운영 감사 자료의 보존 범위."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner("service_ops", frozenset({"service_operator_audit_events"}))
