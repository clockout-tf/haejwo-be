<div align="center">

<img src="https://raw.githubusercontent.com/clockout-tf/haejwo-docs/main/mascot/칼추위_마스코트.png" width="84" alt="해줘 마스코트">

# 해줘 · 백엔드

FastAPI와 Celery 기반 보고서 생성·검토·전달 서비스

[OpenAPI](docs/openapi.yaml)　·　[프런트엔드](https://github.com/clockout-tf/haejwo-fe)　·　[설계 문서](https://github.com/clockout-tf/haejwo-docs)

</div>

## 빠른 시작

같은 폴더에 `backend`와 `frontend`를 두고 `backend`에서 실행하세요. Docker Engine과 Compose가 필요합니다.

```sh
cd ../frontend
sh scripts/run_integrated.sh
```

[Swagger UI](http://localhost:8000/docs)에서 회원 API를 확인하세요.

> 테스트 전용입니다. 실제 계정·비밀값·업무 자료를 넣지 마세요.

## 폴더 구조

```text
app/
├── main.py        # FastAPI 앱 구성과 라우트 등록
├── api/           # 인증, 요청 해석, 이벤트 스트림
├── use_cases/     # 여러 모듈이 참여하는 업무 흐름
├── modules/       # 보고서, 검토, 전달 등 업무별 규칙
├── platform/      # DB, 파일 저장소, 큐, 외부 서비스 연동
├── workers/       # 비동기 작업 실행
└── core/          # 설정, API 계약 검증, 공통 예외
docs/              # OpenAPI 명세와 개발 문서
migrations/        # DB 스키마 변경 이력
scripts/           # 개발·검증 자동화
tests/             # 단위·통합 테스트
```

## 개발 안내

<details>
<summary><strong>코드 구조와 API 문서</strong></summary>

| 작업 | 시작할 곳 |
| --- | --- |
| API | [FastAPI 진입점](app/main.py) · [API](app/api/) · [실행 계약](docs/openapi.yaml) |
| 업무 처리 | [유스케이스](app/use_cases/) · [업무 모듈](app/modules/) · [Celery 워커](app/workers/) |
| 데이터 | [데이터 계층](app/data/) · [마이그레이션](migrations/) · [ERD](https://github.com/clockout-tf/haejwo-docs/blob/main/erd.md) |
| 테스트와 협업 | [테스트](tests/) · [실행 스크립트](scripts/) · [개발 규칙](CONVENTIONS.md) · [작업 지침](AGENTS.md) |

`APP_ENV=test`와 `USE_TEST_ADAPTERS=true`를 함께 설정하면 Swagger와 [OpenAPI JSON](http://localhost:8000/openapi.json)이 열립니다. 포트는 `BACKEND_PORT`로 바꿉니다. 서버별 문서에는 업무 경로만 표시됩니다.

</details>

<details>
<summary><strong>개발 환경과 외부 연동</strong></summary>

Python `3.14.10`과 `uv.lock`을 사용합니다. 대상 DB를 확인한 뒤 `alembic upgrade head`로 마이그레이션하세요.

### OpenAI · 실제 요금 발생

- `.env`에 `AI_ADAPTER=openai`, 모델별 컨텍스트 한도와 가격, 승인된 `AI_DAILY_COST_LIMIT_MICROUSD`와 `AI_MONTHLY_COST_LIMIT_MICROUSD`를 설정하세요.
- `OPENAI_API_KEY`는 호스트 환경 변수로 전달하세요. `/test/session`과 나머지 테스트 어댑터는 유지됩니다.

```sh
docker compose -f compose.yaml -f compose.openai-env-secrets.yaml up -d --build
```

### 문의 답변 발송

운영 Compose에 `compose.support-secrets.yaml`을 추가하세요.

- `SUPPORT_RECIPIENT_KEY_FILE`은 API와 발송 워커가 공유합니다. 기존 키를 임의로 바꾸지 마세요.
- `SUPPORT_GMAIL_CREDENTIALS_FILE`은 발송 워커에만 전달합니다. `SUPPORT_GMAIL_SENDER`는 승인된 계정입니다.
- 키와 JSON은 저장소 밖에 두고 UID 10001에 읽기 권한만 주세요. 비회원 문의 주소는 `haejwo.help@gmail.com`입니다.

### 로컬 연동

Docker에서 PostgreSQL·Redis·Elasticsearch와 로컬 볼륨을 사용합니다. S3·KMS는 별도로 검증하세요.

1. 3000번 포트를 비우고 `.env`에 `INTEGRATION_ORIGIN=https://localhost:3000`을 설정하세요.
2. Google에 `https://localhost:3000/api/v1/auth/google/callback`을 등록하고 `GOOGLE_OAUTH_JSON_PATH`를 지정하세요.
3. Slack과 Discord에 `https://localhost:3000/mypage`를 등록하세요. Slack의 로컬 주소 승인 여부는 별도로 확인하세요.

| 서비스 | 서버 설정 | 권한 |
| --- | --- | --- |
| Slack | `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET` | `chat:write`, `im:read`, `im:write` |
| Discord | `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `DISCORD_BOT_TOKEN` | `identify`, 봇 DM 허용 |

아래 명령은 시작과 종료 시 각각 실행하세요.

```sh
uv run python scripts/integration_environment.py local-up
uv run python scripts/integration_environment.py local-down
```

- 화면은 `https://localhost:3000`, API는 `127.0.0.1:8011`입니다. 자체 서명 인증서는 로컬 주소를 확인한 뒤에만 허용하세요.
- 마이페이지에서 연결을 승인하면 기존 자동 등록 DM이 교체됩니다. Drive·Gmail 권한과 테스트 수신자를 확인한 뒤 발송하세요.
- `.local/`의 암호화 키를 잃으면 연결 정보를 복구할 수 없습니다. `local-down`은 개발 키와 볼륨을 유지합니다.

**연결 점검** · Google JSON 형식과 Slack·Discord 인증 및 목적지 접근만 확인합니다. 메시지는 보내지 않습니다.

```sh
uv run python scripts/integration_environment.py probe
```

실제 로그인·저장·발송은 앱에서 따로 검증하세요. 점검용 ID는 사용자 연결에 쓰지 마세요.

### AWS 통합 테스트

운영 계정과 데이터는 사용하지 마세요. 기존 `.env`에 아래 설정만 추가하고 비밀값을 출력하지 마세요.

| 변수 | 설정 |
| --- | --- |
| `INTEGRATION_S3_BUCKET`, `INTEGRATION_KMS_KEY_ID` | 테스트 전용 버킷과 암호화 키 |
| `BACKUP_SIGNING_KEY_ID` | 암호화 키와 별개인 비대칭 서명 키 ARN |
| `BACKUP_VERIFY_KEY_IDS` | 새 서명 키 ARN을 포함한 검증 키 목록. 쉼표로 구분 |
| `INTEGRATION_AWS_CREDENTIALS_FILE` | 테스트 자원만 허용한 공유 자격 증명 파일 |
| `INTEGRATION_AWS_PROFILE`, `INTEGRATION_AWS_REGION` | 기본값 `default`, `ap-northeast-2` |
| `INTEGRATION_ORIGIN` | 테스트 프런트엔드의 HTTPS 주소. Google과 Slack 콜백도 같은 출처로 변경 |

시작할 때 `up`, 종료할 때 `down`을 실행하세요.

```sh
uv run python scripts/integration_environment.py up
uv run python scripts/integration_environment.py down
```

- 로컬 의존성에 TLS가 없어 `development`로 실행합니다. API는 `127.0.0.1:8010`에서만 열립니다.
- Google 설정과 선택한 AWS 프로필의 키·세션 토큰은 `.local/integration-secrets`에서 Docker secret으로 전달합니다. 비밀 파일과 `.env`는 Git과 이미지에서 제외하세요.
- `down`은 볼륨을 보존합니다. 중단 시 임시 비밀 파일이 남았는지 확인하세요. 재시작 후 유효한 세션은 유지되며 새로고침하면 CSRF 토큰이 갱신됩니다.

</details>

<details>
<summary><strong>테스트와 PR</strong></summary>

**전체 회귀** · 격리된 PostgreSQL·Redis·Elasticsearch에서 실행합니다.

```sh
python3 scripts/run_isolated_tests.py
```

전용 Nori 색인과 임시 데이터를 사용하고 종료 시 정리합니다. 음성 모델 품질은 별도로 검증하세요.

**`dev` 대상 PR** · 아래 목록에 실제 테스트 파일을 적으세요. 누락되거나 경로가 틀리면 CI가 실패합니다.

```markdown
## 🧪 관련 테스트

- tests/test_api_contract.py
- tests/test_service_ops_api.py
```

`dev` PR은 지정한 테스트와 CPU API 검사·빌드를 실행합니다. 수동 실행과 `main` PR·푸시는 전체 회귀를 실행합니다.

**문서 검색만 검사**

```sh
python3 scripts/run_isolated_tests.py --search-only
```

작업 브랜치는 `dev`에 스쿼시 병합합니다. 전체 회귀 통과 후 `dev`를 `main`에 커밋 병합합니다.

</details>

<details>
<summary><strong>데이터와 보고서 양식</strong></summary>

### DB 트랜잭션

- API와 워커는 동기 SQLAlchemy를 사용합니다. API는 DB 작업을 별도 스레드에 맡깁니다.
- `run_uow_transaction()`은 작업 단위와 격리 수준을 설정합니다. `run_db_transaction()`은 PostgreSQL이 롤백한 `40P01`·`40001`만 최대 3회 시도합니다.
- 연결이 끊기거나 커밋 결과가 불분명하면 재시도하지 않습니다. DB 테스트는 커밋 후 연결 오류를 모의합니다. 실제 장애와 스레드 포화는 별도 검증 대상입니다.

### 색인 복구

색인 유실이나 볼륨 교체 시 사용합니다. **먼저 `--dry-run`으로 색인·삭제 건수를 확인한 뒤 두 번째 명령을 실행하세요.**

```sh
kubectl exec -n <namespace> deploy/<api-deployment> -- python scripts/reindex_documents.py --dry-run
kubectl exec -n <namespace> deploy/<api-deployment> -- python scripts/reindex_documents.py
```

PostgreSQL의 현재 권한과 보존 정책에 따라 문서 버전별 메타데이터를 색인하고 제외된 ID를 삭제합니다. 작업 기록은 유지합니다. 한 건이라도 실패하면 오류 코드로 종료합니다.

### PostgreSQL 단독 테스트

`127.0.0.1`의 `haejwo_test`만 사용하세요. 테스트마다 임시 스키마를 만들고 종료 시 삭제합니다.

```sh
docker run -d --rm --name haejwo-test-postgres \
  -e POSTGRES_USER=haejwo_test -e POSTGRES_PASSWORD=local-test-only \
  -e POSTGRES_DB=haejwo_test -p 127.0.0.1:55439:5432 postgres:18.7

until docker exec haejwo-test-postgres pg_isready -U haejwo_test -d haejwo_test; do sleep 1; done

HAEJWO_TEST_DATABASE_URL='postgresql+psycopg://haejwo_test:local-test-only@127.0.0.1:55439/haejwo_test' uv run pytest tests/test_service_ops_api.py

docker stop haejwo-test-postgres
```

DB 환경 변수는 필수입니다. 기본 글꼴 경로가 없으면 아래 PDF 설정을 따르세요.

### 양식 등록

회원은 인증된 `/template-registrations` API를 사용합니다. CLI의 `--flow-*`는 로컬 테스트·개발 전용입니다. `--native-flow`는 로컬 저장소와 테스트 어댑터가 있는 테스트 환경에서만 실행하세요.

1. 자산 테이블을 마이그레이션하고 [승인 원본](docs/approved_report_templates/)을 준비하세요. 정의 JSON에는 `template_key`, `version`, `schema`가 필요합니다.
2. 사용 중인 모든 버전에 MD·DOCX와 매핑을 연결하고 기존 ID를 확인하세요.
3. 원본·버전 확인과 격리 S3·KMS 검증을 마친 뒤 워커를 교체하세요.

**주간보고서 등록 예시**

```sh
uv run python scripts/register_template.py \
  docs/approved_report_templates/definitions/weekly_report.json \
  --apply-approved \
  --markdown docs/approved_report_templates/01_weekly_report.md \
  --docx docs/approved_report_templates/01_weekly_report.docx
```

`schema.x-docx-mapping`의 표·행·열 번호는 1부터 시작합니다. `fields`는 빈 셀에 값을 넣고 `repeats`는 지정한 빈 행을 교체합니다. `source_table` 기본값은 1입니다.

```json
{
  "title": "업무 보고서",
  "sections": ["summary", "items"],
  "x-docx-mapping": {
    "fields": [
      {
        "source": "section",
        "section_id": "summary",
        "table": 1,
        "row": 1,
        "column": 2
      }
    ],
    "repeats": [
      {
        "section_id": "items",
        "table": 2,
        "first_row": 2,
        "last_row": 4,
        "headers": ["항목", "결과"]
      }
    ]
  }
}
```

- 기본 필드에는 `author`, `title`, `created_date`, `period_start`, `period_end`, `period`를 씁니다. 후속 조치 3열 표는 `from_followups: true`로 설정합니다.
- `expense_totals`에 `supply_column`, `tax_column`, `amount_column`, `total_row`를 지정합니다. 서버는 저장 시 원 단위 합계를 계산하고 승인 시 공급가액·부가세·합계를 검증합니다.
- 본문과 승인 조건은 각각 `schema.x-report-body-schema`, `schema.x-report-approval-schema`에 JSON Schema Draft 2020-12로 작성합니다. `schema.x-user-authored-sections`는 직접 입력할 항목입니다.
- 반복 영역에는 빈 셀과 승인된 합계 수식만 허용합니다. `approval_table`에 판정을 미리 쓰지 마세요. 검토 결과는 승인 이력에 남습니다.

**승인 원본 적용**

```sh
uv run python scripts/register_template.py definition.json \
  --apply-approved --markdown template.md --docx template.docx
```

### 버전 관리와 복구

회원 API는 마이그레이션 후 공용 30종과 네이티브 4종을 검증합니다. 주간보고서는 v3, 나머지는 v2입니다. 신규 업무는 최신 검증 버전을 쓰고 기존 보고서는 저장된 버전을 유지합니다.

- 정의나 레이아웃이 바뀌면 `version` 또는 `--flow-version`을 올리세요. 원본 레이아웃이 있으면 `--reference-layout`도 지정하세요.
- 기존 정의가 같고 연결된 자산이 없을 때만 같은 버전에 원본 쌍을 복구할 수 있습니다. 일부만 연결됐다면 새 버전을 등록하세요.
- `IDEMPOTENCY_CONFLICT` 발생 시 버전·정의·레이아웃·자산 참조·파일 크기·SHA-256을 확인하세요. 승인본을 삭제하거나 덮어쓰지 마세요.
- 트랜잭션 실패로 미연결 파일이 남으면 동일한 정의와 원본으로 재시도하세요. 내용이 다르면 중단하세요.

**미연결 파일 삭제** · 같은 정의와 원본을 지정하세요. 연결된 자산이나 DB 참조가 있으면 삭제할 수 없습니다.

```sh
uv run python scripts/register_template.py definition.json \
  --apply-approved --cleanup-unlinked markdown --markdown template.md \
  --confirm-cleanup
```

DOCX는 `--cleanup-unlinked docx --docx template.docx`로 정리합니다. 파일이 없거나 내용이 다르면 중단합니다. S3 버전 삭제는 격리 환경에서 검증하세요.

### PDF 글꼴

Linux와 Docker는 `fonts-nanum`의 NanumGothic 일반·굵은 글꼴을 사용합니다. 다른 글꼴은 한글 전체 음절을 지원해야 합니다. 지원하지 않는 문자가 있으면 PDF 생성이 차단됩니다.

macOS는 두 글꼴을 `~/Library/Fonts`에 설치하세요.

```sh
export PDF_FONT_REGULAR="$HOME/Library/Fonts/NanumGothic.ttf"
export PDF_FONT_BOLD="$HOME/Library/Fonts/NanumGothicBold.ttf"
```

**Docker 이미지에서 테스트 글꼴 추출**

```sh
docker build -t haejwo-font-source-image .
mkdir -p "$HOME/.local/share/haejwo-fonts"
docker create --name haejwo-font-source haejwo-font-source-image
docker cp haejwo-font-source:/usr/share/fonts/truetype/nanum/NanumGothic.ttf "$HOME/.local/share/haejwo-fonts/NanumGothic.ttf"
docker cp haejwo-font-source:/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf "$HOME/.local/share/haejwo-fonts/NanumGothicBold.ttf"
docker rm haejwo-font-source
export PDF_FONT_REGULAR="$HOME/.local/share/haejwo-fonts/NanumGothic.ttf"
export PDF_FONT_BOLD="$HOME/.local/share/haejwo-fonts/NanumGothicBold.ttf"
```

PDF 테스트는 나눔고딕 두 파일이 없거나 다르면 실패합니다.

</details>

<details>
<summary><strong>배포와 운영 권한</strong></summary>

### 운영 배포

- `compose.production.yaml`과 별도 이미지 태그를 사용하세요. 테스트 Compose·계정·키는 금지합니다.
- 외부 Docker 네트워크와 HTTPS 인그레스를 구성하세요. API 포트는 로컬에만 바인딩하고 `HAEJWO_ORIGIN`에는 경로 없는 HTTPS 출처를 지정하세요.
- PostgreSQL은 `sslmode=verify-full`, Redis는 `rediss`와 `ssl_cert_reqs=required`, Elasticsearch는 HTTPS를 사용합니다. S3·KMS 최소 권한과 TLS 신뢰 체인을 확인하세요.
- `HAEJWO_*_FILE`에는 Docker secret 경로만 지정하세요. UID 10001의 읽기 권한을 제한하고 비밀값은 Git과 이미지에서 제외하세요.
- 대상 DB 확인 후 별도로 마이그레이션하세요. 음성 모델 가중치·디스크·외부 연결도 확인하세요.

인그레스 요청 한도는 JSON 2,000,000바이트, multipart 51,000,000바이트, 파일당 50,000,000바이트입니다.

### 운영자 로그인

회원과 운영자는 DB를 공유하고 호스트·프로세스·OAuth·세션을 분리합니다. 회원 도메인에 운영 경로를 연결하지 마세요.

`operator-api`에 `HAEJWO_OPERATOR_ORIGIN`, `HAEJWO_OPERATOR_NETWORK`, 전용 Google 인증 정보와 세션 키를 설정하세요. 내부망에서 DB·Redis 접근을 허용하고 Google에 내부 호스트의 `/api/v1/ops/auth/google/callback`을 등록하세요.

### 관리자 권한

모든 팀에 적용됩니다. 활성 권한을 가진 기존 계정만 Google 인증 후 로그인할 수 있습니다. 공유 계정은 금지합니다. 배포 담당자만 제한된 환경에서 가입자 UUID로 부여·회수하세요.

```sh
uv run python scripts/manage_service_operator.py grant USER_UUID
uv run python scripts/manage_service_operator.py revoke USER_UUID
```

권한 변경과 감사 기록은 한 트랜잭션에 저장합니다. 승인 근거·UUID·실행자·시각·결과를 배포 기록에 남기고 담당 변경 시 권한을 회수하세요. 감사 기록은 90일간 보관하고 매주 점검하세요.

운영 API는 팀 정보와 사용량 집계만 제공하며 개인 문서·보고서 본문과 파일 내용은 제외합니다.

</details>
