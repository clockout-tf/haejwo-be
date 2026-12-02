# 해줘 Backend AI 에이전트 개발 지침

## 문서 정보

| 항목 | 내용 |
|---|---|
| 현재 버전 | 1.7 |
| 갱신일 | 2026-12-02 |
| 책임 | 공통 AI 에이전트의 작업·구현·검증·협업 규칙 |
| 상태 | 현행 개발 지침 |

## 버전 이력

| 버전 | 날짜 | 변경 내용 |
|---|---|---|
| 1.7 | 2026-12-02 | GitHub 이슈 번호와 제목 슬러그를 사용하는 작업 브랜치 형식 명시 |
| 1.6 | 2026-12-01 | 이슈·PR 작성, 리뷰 및 대상 브랜치별 병합 방식 명시 |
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

- 이슈를 만들 때는 기존 이슈를 먼저 확인하고, 본문을 `목표`, `작업`(체크리스트), `완료 조건` 순서로 작성해 검토받은 뒤 등록한다. 이슈 본문 초안과 에이전트 작업 계획은 저장소에 커밋하지 않는다.
- GitHub Issue를 기준으로 `dev`에서 작업 브랜치를 만든다. 이름은 `<이슈번호>-<이슈 제목 슬러그>` 형식을 따르고, 이슈 번호 뒤에 제목의 핵심을 짧은 영문 소문자와 하이픈으로 정리해 붙인다. GitHub Issue의 **Development → Create a branch**가 제안하는 이름이 이 형식에 맞으면 그대로 사용한다. 별도 type, 순번 또는 고정 접미사를 추가하지 않는다. 같은 이슈에서 추가 브랜치가 필요하면 이슈 연결을 유지하고 필요한 경우에만 작업 구분 슬러그를 덧붙인다. 기존 브랜치는 이름 변경이나 재생성이 필요 없으며, 이름 형식만을 이유로 PR 리뷰를 거부하거나 수정을 요구하지 않는다. 병렬 작업은 이슈별로 브랜치와 PR을 나눈다. 커밋은 변경 목적별로 나누고, 제목과 본문은 무엇이 왜 달라졌는지 쉬운 한국어로 쓴다. 커밋 형식은 [개발 컨벤션](CONVENTIONS.md#6-git-협업)을 따른다.
- 작업 PR 제목은 기본적으로 이슈 제목과 맞춘다. 이슈 번호, 변경 내용, 실제 검증 결과와 남은 위험을 본문에 적고, 설명이 길면 변경 흐름을 보여 주는 그림이나 짧은 예시를 덧붙인다. PR을 열면 리뷰를 요청하고 수정 요청을 반영한 뒤에는 재검토를 받는다. 후속 작업은 관련 이슈에 연결한다.
- **작업 브랜치 → `dev`** PR은 팀장 승인 후 **스쿼시 병합**(`Squash and merge`)한다. **`dev` → `main`** 운영 PR은 인프라·보안 검토 후 **커밋 병합**(`Create a merge commit`)해 `dev`의 커밋 이력을 보존한다. CI 구축 후에는 필수 검사 통과도 확인한다. `main`과 `dev`로의 직접 Push, 강제 Push, 임의 삭제 등 파괴적 작업을 금지한다.
- 인프라·보안 전담 영역의 배포·운영·전문 검증을 대신하지 않는다. 앱의 보안 통제·계측 및 실행·검사 명령은 코드 저장소 책임이다.
- 최종 보고는 변경 파일, 실제 검증 결과, 미검증 항목 및 의사결정이 필요한 사항을 분리한다. 완료 증빙은 GitHub 이슈/PR/CI에 기록한다.
