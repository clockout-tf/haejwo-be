"""가상 사용자 전용 seed. test 환경 외 실행 차단."""

import json
from uuid import UUID, uuid5

from app.core.config import Config
from app.modules.settings.service import initialize
from app.modules.settings.template_assets import (
    template_asset_snapshot,
    verify_template_assets,
)
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage, ObjectStorage
from tests.fixtures.template_assets import seed_template_assets

NAMESPACE = UUID("720c0a73-f8b1-45d8-a67a-ff87c0580001")
ROLES = {
    "flow": "Flow 실습 작성자",
    "service-admin": "서비스 관리자",
    "author": "작성자",
    "reviewer": "검토자",
    "recipient": "수신자",
    "assignee": "담당자",
    "judge": "증빙 검토자",
    "admin": "관리자",
    "outsider": "외부인",
}


def fixed(name):
    return str(uuid5(NAMESPACE, name))


def seed(engine, storage: ObjectStorage | None = None):
    result = {k: fixed(k) for k in ROLES}
    result["template"] = fixed("template")
    result["org"] = fixed("org")
    with engine.begin() as conn:
        u = UnitOfWork(conn)
        if not u.one("organizations", id=result["org"]):
            u.add("organizations", id=result["org"], name="가상 조직")
        for role, label in ROLES.items():
            user = result[role]
            if not u.one("users", id=user):
                u.add(
                    "users",
                    id=user,
                    google_sub="test-" + role,
                    email=role + "@example.test",
                    display_name=label,
                    status="active",
                    state_version=1,
                )
                initialize(u, user)
                if role not in {"outsider", "service-admin"}:
                    u.add(
                        "org_memberships",
                        org_id=result["org"],
                        user_id=user,
                        is_admin=role == "admin",
                        active=True,
                    )
                if role != "service-admin":
                    u.add(
                        "integrations",
                        user_id=user,
                        provider="google",
                        account_ref="test-" + role,
                        granted_scopes=["drive_read", "drive_write", "gmail_send"],
                        encrypted_credentials={"fixture": True},
                        status="active",
                    )
        if not u.one("report_templates", id=result["template"]):
            u.add(
                "report_templates",
                id=result["template"],
                template_key="test-weekly",
                version=1,
                schema={
                    "title": "주간 업무 보고서",
                    "sections": ["summary"],
                    "x-user-authored-sections": [],
                },
                enabled=True,
            )
        if storage is not None:
            template_id = result["template"]
            u.get("report_templates", template_id, lock=True)
            assets = template_asset_snapshot(u, template_id, result["author"])
            if not assets:
                seed_template_assets(u, storage, template_id)
                assets = template_asset_snapshot(u, template_id, result["author"])
            verify_template_assets(storage, assets)
    return result


if __name__ == "__main__":
    c = Config()
    c.validate_runtime()
    if c.app_env != "test" or not c.use_test_adapters:
        raise RuntimeError("test 환경 전용")
    print(
        json.dumps(
            seed(create_engine(c.database_url), LocalStorage(c.storage_dir)),
            ensure_ascii=False,
        )
    )
