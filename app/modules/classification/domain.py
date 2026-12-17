"""기밀 등급 정책의 순수 도메인 규칙."""

from dataclasses import dataclass
from typing import Literal

Classification = Literal["L1", "L2", "L3"]
ConfirmationState = Literal["confirmed", "unconfirmed"]
Capability = Literal["read", "external_process", "export"]
ChangeMode = Literal["owner_confirmation", "independent_review", "unavailable"]

_RANK = {"L1": 1, "L2": 2, "L3": 3}


@dataclass(frozen=True)
class ResourceRef:
    resource_type: str
    resource_id: str

    def __post_init__(self) -> None:
        if self.resource_type not in {"document", "recording", "transcript", "report"}:
            raise ValueError("지원하지 않는 분류 자원 유형입니다.")
        if not self.resource_id:
            raise ValueError("분류 자원 ID가 필요합니다.")


@dataclass(frozen=True)
class PolicySnapshot:
    resource_type: str
    resource_id: str
    classification: Classification = "L2"
    confirmation_state: ConfirmationState = "unconfirmed"
    owner_only_read: bool = False
    sole_viewer_user_id: str | None = None
    policy_version: int = 1
    reassessment_state: Literal["ready", "pending", "failed"] = "ready"

    def __post_init__(self) -> None:
        ResourceRef(self.resource_type, self.resource_id)
        if self.classification not in _RANK:
            raise ValueError("유효하지 않은 기밀 등급입니다.")
        if self.confirmation_state not in {"confirmed", "unconfirmed"}:
            raise ValueError("유효하지 않은 확인 상태입니다.")
        if self.policy_version < 1:
            raise ValueError("정책 버전은 1 이상이어야 합니다.")
        if self.owner_only_read != (self.sole_viewer_user_id is not None):
            raise ValueError("단독 열람 설정과 열람자 ID가 일치해야 합니다.")
        if self.owner_only_read and self.classification != "L3":
            raise ValueError("단독 열람은 L3 자원에서만 설정할 수 있습니다.")
        if self.reassessment_state not in {"ready", "pending", "failed"}:
            raise ValueError("유효하지 않은 재평가 상태입니다.")


def rank(classification: Classification) -> int:
    return _RANK[classification]


def merge_policies(
    policies: tuple[PolicySnapshot, ...], *, resource: ResourceRef
) -> PolicySnapshot:
    """파생물에 최고 등급과 모든 열람 제한을 상속한다."""
    if not policies:
        return PolicySnapshot(resource.resource_type, resource.resource_id)
    sole_viewers = {
        policy.sole_viewer_user_id for policy in policies if policy.owner_only_read
    }
    if len(sole_viewers) > 1:
        raise ValueError("서로 다른 단독 열람자를 가진 입력은 결합할 수 없습니다.")
    return PolicySnapshot(
        resource_type=resource.resource_type,
        resource_id=resource.resource_id,
        classification=max(
            policies, key=lambda item: rank(item.classification)
        ).classification,
        confirmation_state=(
            "unconfirmed"
            if any(item.confirmation_state == "unconfirmed" for item in policies)
            else "confirmed"
        ),
        owner_only_read=bool(sole_viewers),
        sole_viewer_user_id=next(iter(sole_viewers), None),
        policy_version=1,
        reassessment_state=(
            "ready"
            if all(item.reassessment_state == "ready" for item in policies)
            else "pending"
        ),
    )


def authorize_policy(
    policy: PolicySnapshot, actor_id: str, capability: Capability
) -> bool:
    """등급 제한을 판정한다. 기존 자원 권한은 호출자가 별도로 확인한다."""
    if policy.reassessment_state != "ready":
        return False
    if capability == "read":
        return not policy.owner_only_read or actor_id == policy.sole_viewer_user_id
    if policy.classification == "L3":
        return False
    if policy.confirmation_state != "confirmed":
        return False
    return capability in ("external_process", "export")
