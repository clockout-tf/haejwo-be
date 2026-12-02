# 해줘 Backend 개발 컨벤션

## 문서 정보

| 항목 | 내용 |
|---|---|
| 현재 버전 | 1.8 |
| 갱신일 | 2026-12-02 |
| 책임 | 코드 스타일·아키텍처 경계·테스트·Git 및 관측 규칙 |
| 상태 | 현행 개발 지침 |

## 버전 이력

| 버전 | 날짜 | 변경 내용 |
|---|---|---|
| 1.8 | 2026-12-02 | GitHub 이슈 번호와 제목 슬러그를 결합한 작업 브랜치 형식 명시 |
| 1.7 | 2026-12-02 | 백엔드 아키텍처·코드 조직 및 트랜잭션 규칙 구체화 |
| 1.6 | 2026-12-01 | 이슈·PR 작성 및 대상 브랜치별 병합 방식 명시 |
| 1.5 | 2026-11-30 | 현재 저장소·설계 기준 및 검사 적용 시점 정리 |
| 1.4 | 2026-11-28 | 기존 코드·테스트·협업 규칙 기준 |

---

## 1. 적용 범위와 원칙
- 저장소: `haejwo-be`. Python + FastAPI + PostgreSQL, Modular Monolith + Vertical Slice + 선택적 Ports & Adapters. 제품 범위는 [상세 기능 명세](https://github.com/clockout-tf/haejwo-docs/blob/main/feature-specification.md), 구체 기술·버전은 [기술 스택](https://github.com/clockout-tf/haejwo-docs/blob/main/tech-stack.md) 및 실제 잠금 파일을 대조한다.
- KISS, DRY, SOLID, YAGNI, 관심사 분리, 단일 진실 공급원(SSOT)을 적용한다. Fail Fast는 공통 원칙으로 강제하지 않는다. 권한·상태·데이터 무결성에 필요한 차단은 구현한다.
- 요구사항 밖 선행 개발, 과도한 추상화, 매직 넘버, 자격증명·환경별 주소 하드코딩, 의미 없는 이름 남용, 예외 무시 및 실패의 성공 처리, 미사용 코드·주석 처리된 코드 방치, 합의 없는 API·ERD·상태 전이 변경을 금지한다.
- UTF-8, LF, 공백 4개, 줄 길이 88자 기준, 큰따옴표, PEP 8 기반, 공개 함수 인자·반환값 타입 힌트 필수, Google Style docstring은 설명이 필요한 공개 계약에 적용. 주석·문서는 한국어 기본. TODO에는 GitHub 이슈 번호와 남은 작업을 기록한다.
- 시간은 UTC의 timezone-aware 값으로 저장·전달한다. import 순서는 표준 → 외부 → 내부 패키지로 유지한다.

## 2. 네이밍
| 대상 | 규칙 | 예시 |
|---|---|---|
| 클래스·타입 | PascalCase | `ReportService` |
| 함수·변수·파일·디렉터리 | snake_case | `generate_report`, `report_service.py` |
| 상수 | UPPER_SNAKE_CASE | `MAX_RETRY_COUNT` |
| 내부 메서드 | `_` 접두어 | `_validate_report` |
| 요청 DTO | 동작 + Request | `ApproveReportRequest` |
| 응답 DTO | 대상 + Response | `ReportResponse` |
| 예외 | 대상 + Error | `InvalidReportStateError` |
| Boolean | is_/has_/can_/should_ | `is_approved` |
| 테스트 파일 | test_대상.py | `test_report_service.py` |

코드 식별자는 영어, 함수명은 동사+목적어, 클래스는 책임을 나타내는 명사를 사용한다. PEP 8은 Python 스타일 권장 사항이며 88자 줄 길이와 한국어 테스트명은 프로젝트 예외 규칙이다.

포트와 구현체는 간결하고 역할을 식별 가능하게 명명한다. 클래스 다이어그램의 공개 명칭(`ReportGenerator`, `ReportInspector`, `OpenAIReportAdapter`, `DocumentExtractor`, `PdfPlumberAdapter`, `SpeechRecognizer`, `FasterWhisperAdapter`, `PdfRenderer`)을 우선 사용한다. SDK 명칭 충돌은 import alias 또는 역할 이름으로 해결하고 의미 없는 Impl/Concrete/Default 접미사를 사용하지 않는다.

## 3. 백엔드 아키텍처와 코드 조직

### 아키텍처

Modular Monolith + Vertical Slice Architecture + Pragmatic Clean Architecture를 적용하며, 실제 교체·격리가 필요한 기술에 선택적으로 Ports & Adapters를 적용한다. 단순한 CRUD, CLI, 스크립트 및 라이브러리에는 업무 애플리케이션 아키텍처를 과도하게 적용하지 않는다. 모든 모듈에 같은 계층을 강제하지 않으며, 모듈과 추상화는 실제 책임·변경 가능성·테스트 필요성을 근거로 둔다.

FastAPI와 Celery는 동일한 업무 모듈과 유스케이스를 사용한다. HTTP와 비동기 작업은 실행 진입점이며 업무 정책을 중복 구현하지 않는다. 기존 확정 아키텍처를 바꿀 때는 이유, 대안, 비용, 위험 및 영향 범위를 검토하고 승인된 계약 변경으로 진행한다. 구체 요구사항 없이 Microservices, CQRS, Event Sourcing 또는 Message Bus를 도입하지 않는다.

### 디렉터리 구조

```text
app/
  main.py
  bootstrap.py
  api/                 # HTTP 라우팅, 인증, 요청·응답, 공통 요청 처리
  modules/
    auth/
    settings/
    workflow/
    document/
    transcription/
    report/
    review/
    delivery/
    evidence/
    reminder/
    lifecycle/
    service_ops/      # 신규 운영 기능 구현 시
  use_cases/           # 여러 업무 모듈을 조율하는 유스케이스
  platform/
    database/
    queue/
    storage/
    observability/
  workers/
  core/
    config.py
    exceptions.py
    dependencies.py
migrations/
tests/                 # 단위·통합·E2E·회귀 검증
docs/             # 실행 계약 사본이 필요한 경우만
```
- `app/main.py`는 FastAPI 애플리케이션을 생성·등록하고 `app/bootstrap.py`는 설정과 의존성을 조립한다. `app/api/`는 HTTP 경계, `app/modules/`는 업무 기능과 데이터 소유권, `app/use_cases/`는 여러 모듈의 실행 조율, `app/platform/`은 DB·저장소·외부 연동·큐·관측 구현, `app/workers/`는 Celery 실행 진입점, `app/core/`는 최소 공통 설정과 예외를 담당한다. `migrations/`는 Alembic 마이그레이션, `tests/`는 단위·통합·E2E·회귀 검증을 둔다.
- 기존 업무 모듈 경계는 `auth`, `settings`, `workflow`, `document`, `transcription`, `report`, `review`, `delivery`, `evidence`, `reminder`, `lifecycle`, `service_ops`를 따른다.
- 업무 기능을 모듈 단위로 배치하고 유스케이스 변경 시 관련 코드를 가까운 곳에서 수정하도록 한다. 다른 모듈의 내부 Repository/DB 모델에 직접 접근하지 않고 공개 유스케이스 또는 계약을 사용한다.
- 시스템 구조도에 따라 `app/modules/lifecycle/`을 둔다. 보존·삭제·백업/재등록 등 생명주기 기능과 관련 모듈의 세부 책임·계약은 시스템 구조도와 클래스 다이어그램를 따른다. 다른 모듈의 저장소에 직접 접근하거나 보존 정책을 중복 구현하지 않는다. `service_ops`는 신규 운영 관리 조율·감사를 담당하며 팀·운영 권한의 기준은 `auth`다. 기존 모듈의 공개 기능을 사용한다. 설계상 12개 모듈과 현재 구현의 차이는 관련 이슈에서 처리한다.
- 복잡한 모듈은 필요한 경우 `__init__.py`(공개 인터페이스), `domain.py`(업무 규칙·상태 전이), `schemas.py`(경계 데이터 타입), `repository.py`(모듈 소유 데이터 접근), `ports.py`(필요한 의존성 계약) 및 생성·편집·승인·복원·조회 등 업무 행위별 파일을 둔다. 모듈 내부 유스케이스는 해당 모듈의 업무 행위를 구현하고, `app/use_cases/`는 여러 모듈의 협력을 조율한다. 기존 `router.py`, `adapters/`도 필요에 따라 사용한다. 단순 CRUD는 `router.py`, `schemas.py`, `service.py` 등으로 충분하며 목록의 파일이나 계층을 모두 만들지 않는다.
- Router/Controller는 HTTP 요청 해석·입력 검증·인증 정보 및 응답 변환, 유스케이스는 업무 실행 순서·트랜잭션·모듈 간 협력, Domain은 업무 정책·불변 조건·상태 전이, Repository는 데이터 조회·영속화, Adapter는 외부 기술 연동을 담당한다. 책임 분리는 별도 파일·클래스·디렉터리를 반드시 뜻하지 않는다. Domain은 FastAPI, Celery, SQLAlchemy 및 외부 SDK 등 구체 기술에 의존하지 않는다.
- 변경 가능성이 높은 기술에만 포트를 적용한다. `typing.Protocol` 등을 사용하고 구현체 선택은 bootstrap/config에서 수행한다. API와 워커는 같은 코드베이스에서 별도 프로세스로 실행할 수 있게 한다. MSA 선행 구현은 하지 않는다.
- 여러 모듈의 협력은 명확한 유스케이스가 실행 순서와 트랜잭션 경계를 조율한다. `core/`를 업무 로직의 임시 저장소로 사용하지 않고, 순환 의존성을 피하려고 무분별하게 공통 모듈로 이동하지 않는다. 외부 Adapter가 업무 흐름을 결정하거나 Worker가 업무 정책을 복제하지 않는다.
- Python 코드는 PEP 8, Zen of Python 및 현행 Ruff 설정을 준수한다. 모든 공개 함수의 인자와 반환 타입을 명시하고 범용 `dict`, `Any`, 전체 Runtime 전달을 최소화한다. dataclass, Enum, TypedDict, Pydantic, Protocol은 필요에 따라 선택적으로 사용하며 모든 인터페이스에 클래스와 구현체를 강제하지 않는다. 불필요한 DI 프레임워크, BaseService, BaseRepository 및 ORM 교체를 도입하지 않는다. import 순서는 표준 라이브러리, 외부 라이브러리, 프로젝트 모듈 순서이며 순환 의존성 회피를 위한 로컬 import 남용을 금지한다.
- LLM, STT, 검색, Drive/Gmail, 파일 저장, 문서 변환·렌더링, 작업 큐, 웹·Slack·Discord 알림 전달 등 확정된 교체·확장 지점을 분리한다. 현행 기술 스택과 ADR의 채택 상태를 준수한다. faster-whisper 1.2.1(large-v3-turbo CPU INT8, small 조건부 대안)은 신규 잠금·보안·운영 재현 검증 전 운영 의존성에 무단 추가하지 않는다. PDF 구조 추출은 pdfplumber 0.11.11을 사용한다. PDF 텍스트·표 경계·위치가 불확실하면 페이지 단위 추출과 제한 사항을 반환한다. GPT-6 Luna(`gpt-6-luna`)는 목표, GPT-5.4 mini(`gpt-5.4-mini`)는 임시 모델이며 모델 ID와 SDK 버전은 별도 설정한다. Responses API/Structured Outputs를 사용하고 모델 교체 경계를 둔다. ADR의 기술 결정과 PoC 결과는 제품 구현·실환경 검증과 구분하며 Mock 성공으로 실제 검증을 대체하지 않는다. 화자 구분·식별은 MVP 제외다. 미승인 확장 기능은 구현하지 않는다.

## 4. API·상태·데이터 처리
- [공통 OpenAPI 원본](https://github.com/clockout-tf/haejwo-docs/blob/main/openapi.yaml)과 실제 API를 일치시킨다. 실행 코드는 원본의 사본인 `docs/openapi.yaml`을 읽는다. 계약 변경 시 로더·사본·검증을 함께 갱신한다. URL kebab-case/복수 리소스, JSON snake_case, 상태 lower_snake_case, 오류 UPPER_SNAKE_CASE, DB 테이블 복수 snake_case 및 컬럼 snake_case가 기본이다. 확정 ERD/API가 우선한다.
- 서버가 업무·권한·상태의 기준이다. 역할 및 자원별 인가, 최신 버전 검사, 승인 조건, 수신자 및 첨부 검증, 증빙 판정, 상태 전이를 우회하지 못하도록 서버에서 검증한다.
- 업무 처리, 보고서 검토, 전달, 외부 저장, 수신 확인, 증빙, 알림의 상태를 구분한다. 독립 검토자 1명만 승인하며 동일 업무 자기 승인 및 참조자의 결재는 금지한다. 승인 스냅샷 및 파일 버전을 고정하고 변경 시 재승인한다. 동시 수정, 멱등 키, 중복 실행과 중복 발송을 처리한다.
- 외부 API는 타임아웃, 오류 분류, 현행 계약의 제한된 재시도를 적용한다. 발송 응답 유실 등 결과 불명확 상태를 성공이나 확정 실패로 처리하지 않고 자동 재발송하지 않는다. 구체적인 예외를 처리하며 비동기 I/O에 async를 사용하고 CPU 작업은 워커에서 처리한다.
- DB 마이그레이션은 Alembic으로 관리한다. 트랜잭션 범위를 명확히 하고 임의 테이블 변경을 금지한다. 검색 색인을 업무 상태의 기준 저장소로 사용하지 않는다.
- PostgreSQL을 업무 상태의 기준 저장소로 유지한다. 업무 변경과 Job 등록의 원자성, 승인 스냅샷, 활성 업무 슬롯, 실행권, 잠금 순서 및 멱등성을 보존한다. DB 트랜잭션과 외부 네트워크 호출을 임의로 혼합하지 않는다.
- 발송 결과가 불명확한 상태를 성공이나 확정 실패로 처리하지 않는다. 승인, 전달, 외부 저장, 증빙 및 알림의 상태를 독립적으로 유지한다. 현행 설계에 없는 별도 Outbox, Message Bus 또는 분산 서비스를 도입하지 않는다.
- Secret·토큰은 서버에서 보호하고 외부 API 오류 원문 및 민감 문서가 로그에 그대로 노출되지 않도록 한다. PC 폴더 핸들과 절대경로를 서버 접근 권한으로 취급하지 않는다. PC 입력/저장 권한은 분리한다. 실제 외부 연동 및 보존 정책의 구현·검증 상태를 명시한다.

### 기능 경계 (현행 상세 기능 명세 및 설계 계약)
- 사용자당 승인 전 활성 업무 1개, 사용자 지정 시간대의 정기 보고 및 회차 대기열을 원자적으로 관리한다. 승인 스냅샷과 발송·저장 작업의 내구성 있는 등록 후 슬롯을 해제하며 승인 후 수정·복원은 슬롯을 다시 획득한다. Celery Worker·단일 활성 Beat·Redis·REST/SSE를 사용한다. 업무 변경과 Job 등록을 동일 TX로 확정하고 DB Job ID만 Redis로 전달한다. lease_epoch/실행권·시도·ACK·재전달·결과 대조는 상태 전이 6~7절을 따른다. 별도 Outbox, 전용 Worker 서비스, 영구 SSE 이벤트 저장소를 추가하지 않는다. 상태 변경 번호는 PostgreSQL의 사용자별 state_version으로 관리한다.
- 입력 선택 종료·탐색 확정·모든 비제외 자료 확보/추출·선택 녹음 전사 완료·유효 입력 1개 이상을 동일 run 잠금에서 확인하고 입력 스냅샷 및 생성 Job을 한 번만 등록한다. 실제 실패는 해결 대기, 재확보/명시 제외 후 재검사한다. 검색 0건은 자료 추가/범위 변경이며 양식별 필수 입력 자료 지정은 없다. 성공 생성과 별도 최초 검수를 분리하고 실패 단계만 복구한다. BM25 기준선/전체 유효 본문 복귀, 실제 모델 한도 및 상태 전이 4절의 입력·비용 예약 한도를 적용한다. 전사 원문·자동 보정·시간 구간은 읽기 전용이다.
- 보고서 기준 데이터는 버전별 구조화 JSON, MVP 출력은 PDF다. AI는 검수 후보를 반환하며 본문 재생성은 제외한다. 버전 Diff·내부 복원, 임시 저장·편집 신호, 승인 대상 변경 시 별도 검토·재승인, 검토 요청 전 대상별 고정 PDF·첨부·구성 해시 준비, 수동 공개 범위·작성자 표시를 지원한다. 새 버전/검토 요청으로 기존 유효 승인본 발송을 취소하지 않으며 기존 권한 회수·삭제·만료 차단은 유지한다. 승인본 Gmail 전달과 선택 외부 저장은 독립 작업이다.
- 증빙은 규칙 검증 또는 별도 배정된 독립 증빙 검토자의 판정만 사용한다. 외부 링크·설명·필수값·시스템 기록을 처리하고 증빙 원본 파일의 영구/임시 업로드·다운로드·저장, 증빙 AI/모델/Job/추상화는 추가하지 않는다. 후속 조건 활성화는 결재 라인/후속 담당자 또는 지정 일반 필수 대상의 접수 이벤트 기준이며 참조만 접수되거나 결과가 불명확하면 대기한다. 웹·Slack·Discord 알림과 관리자 사실 검토·정정, 사용자별 간격·부재/제외, 팀 단어집, 온보딩, 90일 보존·외부 백업·재등록·PDF 단독 보존 선택을 구현한다. 일반 알림 확인과 업무 완료는 별개다. 자동 감점·인사평가, 외부 원본 덮어쓰기, 다단계 결재는 제외한다.

## 5. 품질 도구와 테스트
- uv + uv.lock, Ruff(린트·포맷·import 정렬), pytest, pytest-asyncio, httpx2, Alembic. 현재 `pyproject.toml`의 Ruff 설정(88자, py314, E4/E7/E9/F/I)을 기준으로 검사한다. Ruff는 타입 검사기를 대체하지 않는다. 현행 기술 스택 기준 별도 Python 타입 검사기(ty/mypy)는 도입하지 않되 타입 힌트 규칙은 유지한다.
- `uv sync --locked`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest`를 제공한다. 설정은 pyproject.toml에서 관리한다. `.python-version`, `uv.lock`, 정확한 uv 버전과 `no-build = true`, dev/audit 그룹 및 운영 설치 분리를 기술 스택 기준으로 유지한다. 검증된 lock과 설정을 재사용하며 새 검증 없이 버전을 변경하지 않는다. 호환성 문제는 기록하고 도구 변경은 합의 후 진행한다.
- 초기 구현 및 인수 검증은 Task별 Given–When–Then 사용자 E2E 중심이다. 정상·실패·권한·경합 등 해당 인수 조건을 모두 검증하고 증빙과 검토가 갖춰진 경우에만 인수 완료로 판단한다. 모든 함수의 단위 테스트나 일률적인 커버리지 목표를 강제하지 않는다. 프런트엔드와 실제 API 연결 E2E를 포함하며 필요한 서버 API 시나리오를 검증한다.
- 기능 명세, API, ERD, 상태 전이, ADR 및 기존 인수 기준을 준수한다. 구조 변경 전후 기존 회귀 테스트를 실행하고 Correctness, Security, Reliability, Convention, Ponytail(불필요한 복잡성 제거)을 검토한다. 기술 스택, 의존성 및 공개 계약은 승인 없이 변경하지 않는다.
- 사이드 이펙트 발견 시 재현 가능한 회귀 테스트를 추가한다. 운영 반영 이후 추가·수정은 TDD(Red → Green → Refactor), 기존 E2E 재실행을 적용한다.
- 테스트명은 한국어 기본: `def test_보고서_정상_승인_테스트():`, `def test_미승인_보고서_발송_차단_테스트():`. 제품 코드와 테스트 파일명은 영어. Mock/Fake는 테스트에서 분리하며 실제 외부 연동 검증과 구분한다.

### 로컬 통합 테스트
- 실제 FastAPI/PostgreSQL/Redis/Elasticsearch+Nori/Celery Worker·Beat를 사용한다. 실제 세션·권한·DB·상태 전이 및 SSE를 검증한다. 외부 서비스(Google OAuth/Drive/Gmail, OpenAI, STT, S3/KMS, Slack/Discord)는 반복 E2E에서 교체 가능한 테스트 전용 어댑터로 실행한다. 운영에서 Fake 인증/발송 등이 활성화되지 않도록 실행 경계와 설정을 분리한다.
- 가상 계정·정상/손상/중복/제한 문서 및 음성·증빙 링크/설명/값·시스템 이벤트, 실패 주입, Seed, 실행별 DB/Redis/검색 색인/저장공간 격리와 초기화는 백엔드가 소유한다. 일반 개발 및 운영 데이터에 초기화가 수행되지 않도록 검증한다. 현행 ERD의 테이블·제약 및 역할별 Seed를 구현한다.
- 초기 E2E 및 회귀는 각 저장소의 README와 실제 통합 실행 스크립트를 따른다. 실제 외부 계정·모델 검증의 통과는 별도 증거로 남긴다.

## 6. Git 협업
- `dev`: 기본·개발 통합 브랜치, `main`: 운영 브랜치. GitHub Issue를 기준으로 `dev`에서 작업 브랜치를 만든다. 이름은 `<이슈번호>-<이슈 제목 슬러그>` 형식으로 작성한다. 예: `103-docs-github-issue-branch-name-format`. 이슈 번호 뒤에 제목의 핵심을 짧은 영문 소문자와 하이픈으로 정리해 붙인다. GitHub Issue의 **Development → Create a branch**가 제안하는 이름이 이 형식에 맞으면 그대로 사용한다. 별도 type, 순번 또는 고정 접미사를 추가하지 않는다. 같은 이슈에서 추가 브랜치가 필요하면 이슈 연결을 유지하고, 필요한 경우에만 작업을 구분하는 슬러그를 덧붙인다. 기존 브랜치는 이름만을 이유로 변경하거나 재생성하지 않으며, 이름 형식만으로 PR 리뷰를 거부하거나 수정을 요구하지 않는다.
- 로컬 검사와 팀장 승인을 마친 작업 브랜치 → `dev` PR은 스쿼시 병합(`Squash and merge`)한다. 인프라·보안 검토를 마친 `dev` → `main` 운영 PR은 커밋 병합(`Create a merge commit`)한다. CI 구축 후에는 병합 전 필수 검사 통과를 확인한다. `main`과 `dev`에는 직접 Push하지 않으며, 병합 후에는 작업 브랜치만 삭제한다.
- 커밋: Conventional Commits `type(scope): 변경 내용`, 본문 `Refs #번호`. type: feat, fix, refactor, docs, test, style, perf, build, ci, chore.
- 이슈 본문은 목표, 작업 체크리스트, 완료 조건 순서로 쓴다. 작업 PR은 Task 단위로 만들고 제목은 기본적으로 해당 이슈 제목과 맞춘다. 이슈를 완결하는 `dev` PR에는 `Closes #번호`, 일부 작업에는 `Refs #번호`를 사용한다. 실제 인수 완료 여부는 검증 증빙을 기준으로 판정한다. `main` 승격은 운영 반영 단계다.

### PR 템플릿
```markdown
## 🔗 관련 이슈

- Closes #번호

---

## ✅ 작업 내용

-
-
```

변경 내용을 이해하는 데 필요하면 작업 내용 아래에 검증 결과, 설명 또는 다이어그램을 추가한다. 부분 작업은 `Closes` 대신 `Refs`를 사용한다.

## 7. 예외 처리 및 로깅·관측
### 예외 및 재시도
- Validation, Authentication, Authorization, Domain, Conflict, Integration, Infrastructure, Unexpected로 분류한다. 외부 SDK 예외를 Adapter에서 애플리케이션 예외로 변환하고 Application/Domain에서 트랜잭션·업무 상태·복구를 관리한다. HTTP 경계의 전역 예외 처리기는 안전한 오류 응답과 구조화 로그를 생성한다. HTTP가 아닌 Worker도 동일 오류 분류 및 작업 상태 처리 기준을 적용한다.
- 입력·권한·업무 위반은 자동 재시도하지 않는다. 버전 충돌은 재조회한다. 일시 네트워크/429/타임아웃은 안전하거나 멱등한 요청에만 제한된 backoff/jitter 및 총 시도/시간 상한을 적용한다. 현행 계약의 일시적 네트워크/API 오류는 최초 포함 3회, 재시도 간격 5초·15초 및 제한된 지터·Retry-After를 적용한다. 확인된 권한 만료·철회, 확정된 실제 자료 확보 실패는 재시도 없이 해결을 요청한다. 기타 timeout·작업별 한도는 설정과 검증으로 관리한다. Gmail 및 외부 메시지 전송 결과 불명확은 실패나 성공으로 추정하지 않고 별도 상태로 저장하며 자동 재발송하지 않는다. 복구는 실패 단계부터 진행하고 성공한 목적지 작업은 반복하지 않는다. 예외를 삼키거나 허위 성공을 반환하지 않는다.
- HTTP 및 저장된 Job 오류는 [API 명세](https://github.com/clockout-tf/haejwo-docs/blob/main/api.md)와 [OpenAPI](https://github.com/clockout-tf/haejwo-docs/blob/main/openapi.yaml)의 정확한 코드·스키마를 공유한다. 성공 envelope 및 오류 `code`, `message`, `request_id`, `origin`, `stage`, `resolution_owner`, `resolution_role`, `retryable`, `external_result`, `details` 계약을 준수한다. 타인 자원 존재 비노출 404, 자신의 자원에서 금지된 행위 403을 적용한다. 세션 쿠키·Origin·CSRF·멱등 키·예상 버전·세션 24시간/유휴 2시간 정책은 API 계약을 따르며 SSE/자동 Job으로 유휴 시간을 연장하지 않는다.

### 구조화 로그
- JSON 한 줄/stdout 기본. Application(업무 진행·실패), Access(HTTP 요약), Security(인증·인가·가드레일), Audit(행위의 책임 추적) 분류. 이벤트 `domain.action.result` 예: `report.approval.denied`. 동일 실패의 중복 로그를 줄이되 필수 감사 이벤트는 생략하지 않는다.
- 공통 필드: `timestamp`(UTC ISO 8601), `level`, `service`, `environment`, `service_version`, `category`, `event`, `message`, `outcome`. 해당될 때 `trace_id`, `span_id`, `request_id`, `workflow_id`, `job_id`, `actor_id`, `resource_type`, `resource_id`, `error_code`, `duration_ms`, `attempt` 등을 기록한다. 식별자는 내부 비식별/가명 ID를 목적에 필요한 범위에서 사용하고 접근 통제한다. OTel 표준 필드/리소스 속성은 SDK 및 Collector 매핑을 유지한다.
- DEBUG=개발 진단, INFO=정상 처리, WARNING=복구 가능·접근 거부, ERROR=요청/작업 실패, CRITICAL=심각 장애. 로그 레벨과 보안 위험도는 구분한다. 로그 수집이 중단돼도 일반 업무를 불필요하게 중단하지 않는다. 중요한 승인/발송/증빙 판정과 그 버전/행위자는 DB에 내구성 있게 기록한다. 필수 감사 기록 저장 실패 처리 정책은 보안팀과 합의하며 성공을 허위 기록하지 않는다.
- OAuth token, API key, Cookie/Authorization, DB 접속 문자열, 문서·음성·프롬프트·LLM 응답 원문, 이메일/이름/연락처, 절대경로·민감 파일명, 전체 요청/응답 및 외부 SDK 오류 원문을 로그·trace·테스트 증빙에 포함하지 않는다. 허용 필드 목록, Sanitizer, 문자열 길이와 제어문자 제한 적용. 자동 계측의 URL query/header/body/SQL bind 값 캡처도 검사한다.

### 계측 및 운영 연계
- OTel은 OpenTelemetry의 약칭이다. 기술 스택의 Python SDK 및 FastAPI/Celery/SQLAlchemy/Redis/HTTP 클라이언트 계측 사용. HTTP→큐→Worker→외부 호출에서 W3C trace context를 전달하고 span을 연결한다. 비동기 장기 업무는 workflow_id/job_id도 보존한다. 내부 Request ID를 발급/검증하며 추적 정보는 권한 근거가 아니다. 외부 제공자 전파는 민감정보 없는 허용 범위에서만 수행한다.
- API 요청수/오류율/지연 분포, 업무 성공·실패, 큐 깊이·대기·처리 시간, Worker 실패/재시도, 외부 호출·timeout, LLM 토큰·지연, STT 시간·음성 길이, 문서 추출 성공/실패, Gmail 접수/실패/불명확, Reminder 생성/실행/종료를 계측할 지점을 제공한다. Metric label에는 사용자/보고서/trace ID 등 무제한 고유값을 넣지 않는다. CPU·메모리·컨테이너는 인프라 수집 영역이다.
- 필수 보안 이벤트 예시: `auth.login.failed`, `document.access.denied`, `integration.oauth.revoked`, `document.upload.rejected`, `guardrail.input.blocked`, `guardrail.output.blocked`, `report.approval.denied`, `delivery.authorization.denied`, `evidence.validation.failed`, `settings.updated`. 누가 언제 어떤 대상에 어떤 행위를 했으며 결과가 허용/차단인지 기록한다. 가드레일이 실제로 차단한 경우에만 차단 이벤트를 남긴다. 정책 미확정 시 연동 지점만 마련하고 방어 완료로 보고하지 않는다.
- 로그/메트릭/trace 생성은 앱 책임, Collector·저장소·관측 운영은 인프라 책임, 위험도·탐지·감사 접근/무결성 정책은 보안 책임. 보존·삭제 구현 및 필수 감사 저장 실패 정책은 양 팀과 협의하되, 기능 명세의 서버 업무 데이터 90일(각 정식 버전 최초 저장부터 90×24시간), 임시 저장 마지막 저장 후 24시간(최초 저장부터 최대 90일), 비내용·비식별 최소 감사 180일은 준수한다. 장기 최소 감사에는 식별 가능한 actor/resource/trace 연결 정보나 직원 평가 정보를 남기지 않는다. 가명 ID나 단순 해시를 익명화로 간주하지 않는다. 실제 저장 연동 및 탐지 검증은 별도 수행한다.

## 8. 설계 문서와 책임 경계
설계 기준은 [haejwo-docs](https://github.com/clockout-tf/haejwo-docs)의 현행 문서다. [문서별 책임 및 읽기 순서](https://github.com/clockout-tf/haejwo-docs/blob/main/README.md)를 따르며 요구사항·API·ERD·상태·ADR을 임의로 재정의하지 않는다. GitHub Issues·Projects가 작업 상태·담당·우선순위의 원본이며, [backlog.md](https://github.com/clockout-tf/haejwo-docs/blob/main/backlog.md)는 BL/요구/AT/이슈 연결과 계획을 관리한다. 작업은 Given–When–Then과 검증 조건을 연결하여 3일 이내 단위로 분할한다. 별도 중복 acceptance-criteria 문서를 만들지 않는다.

인프라 팀에 실행 방법·환경 변수·서비스 포트·상태 확인 API·품질 검사 명령과 테스트 데이터를 제공한다. AWS, CI/CD, Staging, 배포, 관측 운영 및 롤백 구성은 담당 팀 범위다. 앱 자체의 인증·인가·입력 검증·승인 통제·오류 처리 및 보안 연계 지점은 백엔드에서 구현하며 보안 전문 검증을 대신하지 않는다.

## 9. 프로젝트 전용 컨벤션 검사

- 현재: 선택된 린터와 포맷 검사는 실제 설정에 따라 실행한다. 프로젝트 고유의 계층·모듈 의존성·공개 인터페이스·네이밍 규칙은 코드 리뷰와 본 문서로 확인한다.
- 별도 전용 검사기는 현재 저장소에 없으며, 공개 전환 및 CI 구축 단계에 구현·검증한다. 공개 여부 자체는 검사기 실행의 기술적 조건이 아니다.
- CI 구축 시 기존 린트·포맷·타입(해당 시)·테스트·빌드 검사와 전용 검사를 구분하여 실행하고, 검증된 필수 검사에만 브랜치 보호/병합 조건을 적용한다. 검사기 미구현을 이유로 현재 코딩 규칙 준수를 유예하지 않는다.
- 전용 검사기는 경계 우회와 순환 참조 등을 지원 범위 내에서 검사하고 파일·줄·규칙·실패 이유를 출력하며 위반 시 비정상 종료한다. 도구가 검사하지 못하는 의미적 계약은 리뷰한다. 기존 위반을 숨기거나 무조건 예외 처리하지 않는다.
