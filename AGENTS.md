# 해줘 Backend AI 에이전트 개발 지침

## 문서 정보

| 항목 | 내용 |
|---|---|
| 현재 버전 | 1.5 |
| 갱신일 | 2026-11-30 |
| 책임 | 공통 AI 에이전트의 작업·구현·검증·협업 규칙 |
| 상태 | 현행 개발 지침 |

## 버전 이력

| 버전 | 날짜 | 변경 내용 |
|---|---|---|
| 1.5 | 2026-11-30 | 현재 저장소·설계 기준 및 검사 적용 시점 정리 |
| 1.4 | 2026-11-28 | 기존 코드·테스트·협업 규칙 기준 |

---

## 1. 작업 시작 전

1. 루트 [CONVENTIONS.md](CONVENTIONS.md), [README.md](README.md), [공통 협업 지침](https://github.com/clockout-tf/haejwo-docs/blob/main/AGENTS.md)을 읽는다. Git 상태·기존 변경·잠금 파일·실행 설정을 확인하고 다른 작업자의 변경을 보존한다.
2. 담당 GitHub 이슈와 [백로그](https://github.com/clockout-tf/haejwo-docs/blob/main/backlog.md)에서 요구사항·UC·BR·AT와 완료 조건을 확인한다. 상태·담당·우선순위는 GitHub Issues·Projects를 기준으로 한다.
3. 관련 설계 원본([목록](https://github.com/clockout-tf/haejwo-docs/blob/main/README.md), [상세 기능](https://github.com/clockout-tf/haejwo-docs/blob/main/feature-specification.md), [유스케이스](https://github.com/clockout-tf/haejwo-docs/blob/main/use-cases.md), [시스템 구조](https://github.com/clockout-tf/haejwo-docs/blob/main/system-architecture.md), [기술 스택](https://github.com/clockout-tf/haejwo-docs/blob/main/tech-stack.md), [ERD](https://github.com/clockout-tf/haejwo-docs/blob/main/erd.md), [클래스](https://github.com/clockout-tf/haejwo-docs/blob/main/class-diagram.md), [상태 전이](https://github.com/clockout-tf/haejwo-docs/blob/main/state-machine.md), [시퀀스](https://github.com/clockout-tf/haejwo-docs/blob/main/sequence-diagram.md), [API](https://github.com/clockout-tf/haejwo-docs/blob/main/api.md), [OpenAPI](https://github.com/clockout-tf/haejwo-docs/blob/main/openapi.yaml), [ADR](https://github.com/clockout-tf/haejwo-docs/blob/main/adr/README.md))을 확인한다. 접근할 수 없는 필수 계약은 미확인으로 표시하고 임의로 추측하지 않는다.

## 2. 구현 지침

- FastAPI와 Celery Worker/Beat가 공유하는 Modular Monolith + Vertical Slice 및 선택적 Ports & Adapters를 유지한다. 업무 모듈의 공개 인터페이스로 연계하고, 다른 모듈 내부 DB 모델에 직접 접근하지 않는다. 서비스 운영 조율은 신규 `service_ops` 경계로 구분하며 운영 권한·팀 관계는 `auth`의 계약을 따른다.
- 서버를 인증·인가·상태·버전·보존·승인·증빙 판정의 기준으로 사용한다. DB 트랜잭션과 멱등성·실행권을 유지하며 외부 효과 결과가 불명확하면 자동 반복하지 않는다. 외부 기술 구현체와 테스트 대역을 분리한다.
- API·ERD·Job·SSE·오류 계약과 마이그레이션을 함께 검토한다. 실제 실행 OpenAPI 사본과 공통 설계 원본의 차이는 계약 동기화 이슈에서 해결한다. 동기/비동기 DB 접근의 설계 차이는 승인된 변경으로 정리하며 무단 전체 리팩터링을 하지 않는다.
- 기술 선정과 실제 설치·검증 상태를 분리한다. 의존성·lock·모델·API·업무 정책은 승인 없이 변경하지 않는다. 모순이 있으면 원문 위치와 영향을 기록하고 해결에 필요한 계약을 명시한다. 제외 기능을 임의로 추가하지 않는다.
- 빈 구현·가상 성공·TODO를 기능 완료로 표시하지 않는다. 실제 외부 계정·운영 환경을 무단 연결하지 않으며 비밀값·개인 데이터는 코드·로그·테스트 증빙에 남기지 않는다.

## 3. 검증

- 이슈의 Given–When–Then과 인수 조건에 해당하는 정상·실패·권한·경합 E2E 및 회귀를 실행한다. 운영 반영 이후 추가·수정은 TDD(Red → Green → Refactor)를 적용한다. 테스트명은 한국어 기본이며 파일·제품 코드 식별자는 영어로 쓴다.
- 실제 실행 명령, 종료 코드, 테스트 범위, 실패·미실행 사유 및 대상 커밋을 기록한다. 테스트 코드 존재나 PoC 성공만으로 제품 인수 완료를 주장하지 않는다.
- 현재 검사 명령: `uv sync --locked`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest`. 테스트 실행은 격리 환경과 가상 데이터를 사용한다. 누락된 회귀 테스트·검증 스크립트는 복구 이슈와 연계한다.
- 전용 컨벤션 검사는 현재 코드 리뷰로 진행하고 공개 전환 및 CI 구축 단계에서 자동화한다. 해당 검사기가 구현되기 전에는 실행 또는 통과를 주장하지 않는다.

## 4. Git 및 협업

- `dev` 기준 이슈 작업 브랜치에서 수정하고, 검증한 변경만 PR로 올린다. 브랜치 형식·Conventional Commits·PR 템플릿은 CONVENTIONS를 따른다. 직접 Push(main/dev), 강제 Push, 삭제 및 파괴적 작업을 임의 수행하지 않는다.
- 이슈와 PR에는 변경 목적·계약·테스트·잔여 위험을 연결한다. 팀장 리뷰 후 dev 병합, 인프라·보안 검토 후 main 승격을 적용한다. CI 구축 이후에는 필수 검사 결과를 병합 조건에 포함한다.
- 인프라·보안 전담 영역의 배포·운영·전문 검증을 대신하지 않는다. 앱의 보안 통제·계측 및 실행·검사 명령은 코드 저장소 책임이다.
- 최종 보고는 변경 파일, 실제 검증 결과, 미검증 항목 및 의사결정이 필요한 사항을 분리한다. 완료 증빙은 GitHub 이슈/PR/CI에 기록한다.
