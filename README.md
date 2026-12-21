# 해줘 백엔드

FastAPI와 Celery를 사용하는 문서 기반 업무·보고서 애플리케이션입니다. PostgreSQL, Redis, Elasticsearch를 사용합니다.

## 로컬 실행

Docker Engine과 Docker Compose가 필요합니다. 프런트엔드와 백엔드를 같은 상위 디렉터리의 `frontend`, `backend`로 배치한 뒤:

```sh
cd ../frontend
sh scripts/run_integrated.sh
```

기본 Compose 구성은 테스트용 어댑터와 가상 계정만 사용합니다. 실제 자격증명이나 업무 데이터를 넣지 마세요.

### API 문서

통합 실행 후 [Swagger UI](http://localhost:8000/docs)에서 회원 API를 확인합니다. 기본 포트를 변경했다면 URL의 8000을 `BACKEND_PORT` 값으로 바꿉니다.

- `APP_ENV=test`와 `USE_TEST_ADAPTERS=true`를 함께 설정한 경우에만 [Swagger UI](http://localhost:8000/docs)와 [OpenAPI JSON](http://localhost:8000/openapi.json)을 제공합니다.
- 각 서버는 해당 서버에 등록된 업무 경로만 표시합니다. 테스트 전용 경로는 제외합니다.
- 두 FE 앱과 BE가 사용하는 전체 계약은 [docs/openapi.yaml](docs/openapi.yaml)에서 확인합니다.

테스트 로그인 환경에서 실제 OpenAI 생성·검수만 확인하려면 `.env`에 `AI_ADAPTER=openai`, 모델별 컨텍스트 한도·입출력 가격, `AI_DAILY_COST_LIMIT_MICROUSD`, `AI_MONTHLY_COST_LIMIT_MICROUSD`를 설정합니다. 일·월 한도에는 BL-044-T03에서 승인한 개인 한도 값을 사용하며 임의 기본값은 없습니다. `OPENAI_API_KEY`는 호스트 환경 변수로 제공하고 `compose.openai-env-secrets.yaml`을 추가해 API와 Worker에 Secret 및 한도 설정을 전달합니다. 기본 `USE_TEST_ADAPTERS=true`와 `/test/session` 로그인은 유지되며, OpenAI 이외의 외부 연동은 테스트 대역을 계속 사용합니다. 실제 생성·검수 요청은 OpenAI 사용료가 발생하고 기존 작업별 비용 한도도 유지됩니다.

```sh
docker compose -f compose.yaml -f compose.openai-env-secrets.yaml up -d --build
```

백엔드 의존성은 Python 3.14.10과 `uv.lock`을 기준으로 합니다. 마이그레이션은 `alembic upgrade head`로 적용합니다. 테스트 외 환경에서는 실제 데이터베이스, 저장소, 인증 및 외부 서비스 설정이 필요하며 기본 테스트 Compose를 운영 환경으로 사용하지 않습니다.

## 실제 연동 테스트 환경

문의 답변 발송을 사용하는 환경은 운영 API와 Worker가 있는 Compose 설정(예:
`compose.production.yaml`)에 `compose.support-secrets.yaml`을 추가한다.
`SUPPORT_RECIPIENT_KEY_FILE`에는 수신 주소 보호 키 파일 경로를,
`SUPPORT_GMAIL_CREDENTIALS_FILE`에는 Gmail OAuth JSON 파일 경로를 지정한다.
`SUPPORT_GMAIL_SENDER`는 권한을 승인한 발신 계정이다. 운영 API와 발송 Worker에
같은 보호 키가 전달되며 Gmail 자격증명은 발송 Worker에만 전달된다. 키와 JSON은
저장소 밖에 보관하고 기존 보호 키를 임의로 교체하지 않는다.
파일 기반 Secret을 사용하는 Linux 환경에서는 컨테이너 사용자 UID 10001이 해당
파일만 읽을 수 있도록 소유권 또는 접근 제어를 설정한다.
비로그인 사용자에게 안내할 문의 주소는 `haejwo.help@gmail.com`이다.

AWS가 없어도 개발 환경에서 실제 Google 로그인, Drive 읽기, 첨부 메일 발송과 Slack·Discord 알림을 시험할 수 있습니다. PostgreSQL·Redis·Elasticsearch는 로컬 Docker를 사용하고, 연결 정보는 개발 전용 키로 암호화하며 파일은 로컬 볼륨에 저장합니다. 이 구성에서는 AWS S3·KMS 동작을 검증하지 않습니다.

기존 `.env`의 `GOOGLE_OAUTH_JSON_PATH`, `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET`을 확인합니다. `INTEGRATION_ORIGIN`은 프런트엔드의 로컬 주소를 HTTPS로 제공하는 `https://localhost:3000`으로 지정합니다. 개발 Compose는 이 주소에서 프런트엔드를 제공하고 `/api/v1/` 요청을 개발 백엔드로 전달합니다. 기존 프런트엔드 Compose와 3000번 포트를 동시에 사용할 수 없습니다.

Google Cloud에는 `https://localhost:3000/api/v1/auth/google/callback`을 등록합니다. Slack OAuth의 Redirect URL은 `https://localhost:3000/mypage`입니다. Slack에서 로컬 주소 등록과 실제 승인이 가능한지는 별도 확인해야 합니다. Discord도 같은 Redirect URL을 등록하고 서버에 `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `DISCORD_BOT_TOKEN`을 설정합니다. Slack은 chat:write, im:read, im:write 권한이 필요합니다. Discord는 identify 승인 후 봇이 사용자와 DM을 열 수 있어야 합니다. 실제 Google 계정의 승인 및 Drive·Gmail 권한, 테스트 수신자와 알림 목적지도 필요합니다.

```sh
uv run python scripts/integration_environment.py local-up
uv run python scripts/integration_environment.py local-down
```

프런트엔드는 `https://localhost:3000`, 백엔드 API는 `127.0.0.1:8011`에서 열립니다. 로컬에서 자체 생성한 인증서를 사용하므로 처음 열 때 브라우저에 신뢰 경고가 표시됩니다. 테스트할 주소가 `localhost`인지 확인한 뒤에만 브라우저에서 접속합니다. 앱에서 각 계정을 연결한 뒤 테스트 자료와 수신자를 지정해 기능을 실행합니다. 마이페이지에서 사용자가 서비스를 선택해 승인하면 해당 계정의 DM이 자동 등록됩니다. 같은 서비스의 이전 자동 등록 DM은 비활성화됩니다. 환경 변수를 채우는 것만으로 발송되지는 않습니다. 개발 암호화 키와 HTTPS 키는 `.local/`에 보관합니다. 암호화 키를 잃으면 기존 개발 DB의 연결 정보를 복호화할 수 없습니다. `local-down`은 임시 비밀 파일을 정리하며 개발 키와 데이터 볼륨은 유지합니다. `local-up`을 다시 실행하면 세션 키가 바뀌어 기존 CSRF 토큰이 무효화됩니다. DB에 저장된 유효한 로그인 세션은 유지되며 화면을 새로고침하면 새 CSRF 토큰을 받습니다.

AWS가 준비되기 전에는 아래 명령으로 Google OAuth JSON 파일 형식과 Slack·Discord 봇 인증 및 허용된 목적지 접근을 확인할 수 있습니다. Slack·Discord에는 메시지를 보내지 않습니다. Google은 파일 형식만 확인하므로 실제 로그인·Drive·Gmail 검증을 대신하지 않습니다.

```sh
uv run python scripts/integration_environment.py probe
```

이 검사는 제공자에게 직접 연결하며, 앱의 연동 저장·암호화·발송 전체 흐름은 실행하지 않습니다. Slack·Discord 실제 인증값은 `.env`에 넣고 결과에는 성공·실패만 표시합니다.

AWS가 준비된 후에는 별도 테스트 자원으로 다음 구성을 사용할 수 있습니다. 실제 S3 버킷과 암호화용 KMS 키는 **테스트 전용**으로 준비하고 `INTEGRATION_S3_BUCKET`, `INTEGRATION_KMS_KEY_ID`에 지정합니다. 백업 서명에는 암호화 키와 별개의 비대칭 KMS 키를 준비해 그 ARN을 `BACKUP_SIGNING_KEY_ID`에 지정합니다. `BACKUP_VERIFY_KEY_IDS`에는 백업 검증에 허용할 키 ID/ARN을 입력합니다. 여러 키는 쉼표로 구분하고, 키가 하나면 ARN 하나만 입력하면 됩니다. 새 서명 키의 ARN은 허용 목록에 포함합니다. `INTEGRATION_AWS_CREDENTIALS_FILE`은 이 테스트 자원만 사용할 수 있는 AWS 공유 자격증명 파일의 경로입니다. `INTEGRATION_AWS_PROFILE`로 파일 안의 프로필을 고르며 기본값은 `default`입니다. 실행 스크립트는 선택된 프로필의 정적 액세스 키와 선택적 세션 토큰만 비밀 파일에 복사하고, 다른 프로필과 설정은 컨테이너에 전달하지 않습니다. 운영 계정이나 운영 데이터를 연결하지 않습니다.

테스트 AWS 리전은 `INTEGRATION_AWS_REGION`으로 지정하며 비워두면 `ap-northeast-2`를 사용합니다. 이미 작성한 `.env`는 예제 파일을 다시 복사해 덮어쓰지 말고 필요한 항목만 추가합니다.

AWS를 사용하는 별도 테스트 구성에는 `INTEGRATION_ORIGIN`을 테스트용 HTTPS 서비스 주소로 변경해야 합니다. Google OAuth의 콜백 주소는 이 주소에 `/api/v1/auth/google/callback`, Slack OAuth의 콜백 주소는 `/mypage`를 붙인 값입니다. 각 제공자에 일치하는 주소를 등록하고 테스트 프런트엔드와 HTTPS 연결을 별도로 준비합니다.

```sh
uv run python scripts/integration_environment.py up
uv run python scripts/integration_environment.py down
```

이 구성은 운영 이미지와 별도의 PostgreSQL·Redis·Elasticsearch 데이터를 사용합니다. 로컬 의존성은 TLS가 없으므로 앱은 `development` 모드로 실행합니다. API는 `127.0.0.1:8010`에만 열립니다. 운영 Compose는 `production` 모드로 실행하며 두 환경 모두 읽기 전용 컨테이너를 사용합니다.

스크립트는 Google과 AWS 파일을 읽어 `.local/integration-secrets`의 사용자 전용 디렉터리에 필요한 비밀 파일을 만들고 Docker secret으로 전달합니다. 비밀 파일과 `.env`는 Git과 이미지 빌드에서 제외합니다. `down`은 해당 컨테이너와 네트워크를 중지하고 이 비밀 파일을 삭제하며 테스트 볼륨은 보존합니다. 실행 중단이나 Docker 오류로 정리가 완료되지 않으면 비밀 파일이 남을 수 있습니다. 다시 시작할 때 세션 키가 바뀌어 기존 CSRF 토큰은 무효화되지만, DB에 저장된 유효한 로그인 세션은 유지됩니다. 화면을 새로고침하면 새 CSRF 토큰을 받습니다. 두 서비스 모두 운영자가 OAuth 앱 설정을 준비하고 사용자가 연결을 승인합니다. probe의 대상 ID는 사용자 연결에 사용하지 않습니다.

`docker compose config --environment`처럼 `.env` 값을 출력하는 명령은 실제 설정 파일에 실행하지 않습니다.

실제 Google 계정의 OAuth·Drive·Gmail 검증은 #35에서 진행합니다. 설정 파일 준비나 컨테이너 시작만으로 실제 연동이 검증된 것은 아닙니다.

## PDF 글꼴

PDF 기본 글꼴은 나눔고딕 일반·굵은 글꼴입니다. Linux와 Docker의 기본 경로는 `/usr/share/fonts/truetype/nanum/NanumGothic.ttf`와 `/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf`입니다. Dockerfile은 `fonts-nanum` 패키지를 설치합니다.

서버 시작 시 두 경로의 파일을 읽고 완성형 한글 음절(U+AC00–U+D7A3) 전체를 지원하는지 확인합니다. 다른 한글 글꼴도 `PDF_FONT_REGULAR`, `PDF_FONT_BOLD`로 명시해 전체 음절 범위를 지원하면 사용할 수 있습니다. 보고서에 선택한 글꼴이 지원하지 않는 문자가 있으면 해당 PDF 생성은 계속 차단됩니다.

macOS에서는 나눔고딕 일반·굵은 글꼴을 저장소 밖의 `~/Library/Fonts`에 설치한 뒤 테스트 전에 경로를 지정합니다.

```sh
export PDF_FONT_REGULAR="$HOME/Library/Fonts/NanumGothic.ttf"
export PDF_FONT_BOLD="$HOME/Library/Fonts/NanumGothicBold.ttf"
```

Linux 호스트에서는 `fonts-nanum`을 설치하면 기본 경로를 사용할 수 있습니다. Dockerfile에서 만든 이미지로 호스트 테스트용 글꼴 파일을 준비할 수도 있습니다.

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

PDF 테스트는 두 경로가 실제 NanumGothic 일반·굵은 파일인지 확인합니다. 글꼴 파일이 없거나 다른 글꼴이면 테스트가 이유를 표시하고 실패합니다. 자동 대체나 건너뛰기는 하지 않습니다.

## 테스트

개발 Docker 이미지에는 테스트 도구와 기존 음성·관측 선택 패키지가 포함됩니다. 전체 회귀는 격리된 PostgreSQL·Redis·Elasticsearch를 사용하는 아래 명령으로 실행합니다.

```sh
python3 scripts/run_isolated_tests.py
```

이 명령은 기존 Nori Docker 이미지 구성으로 실행마다 전용 Elasticsearch를 띄우며, 문서 검색 회귀를 전체 테스트에 포함합니다. 테스트는 루프백 주소와 현재 격리 프로젝트의 클러스터 이름을 확인한 뒤에만 색인에 씁니다. Docker 프로젝트와 임시 데이터는 실행 종료 시 정리합니다. 기존 개발 환경과 `.env`의 자격증명은 사용하지 않습니다. 음성 모델 패키지 설치와 실제 모델의 품질 검증은 별개입니다.

`dev` 대상 PR에는 검증할 테스트 파일을 본문의 `## 🧪 관련 테스트` 아래 목록으로 적습니다. CI는 목록에 적힌 파일만 격리 환경에서 실행하며, 목록이 없거나 경로가 잘못되면 실패합니다. 테스트 결과는 PR 본문과 CI에서 확인합니다.

```markdown
## 🧪 관련 테스트

- tests/test_api_contract.py
- tests/test_service_ops_api.py
```

GitHub Actions의 수동 실행, `main` 대상 PR 및 `main` push는 전체 회귀를 실행합니다. `dev` 대상 PR은 본문에 명시한 테스트 파일만 실행하고 CPU API 검사·빌드를 수행합니다. `dev` push는 별도 전체 회귀를 실행하지 않습니다. `dev → main` 운영 PR은 전체 회귀 결과를 확인한 뒤 병합합니다. `main` 반영 후 기존 이미지 발행 절차를 따릅니다.

문서 검색 회귀만 같은 환경에서 실행하려면 아래 명령을 사용합니다.

```sh
python3 scripts/run_isolated_tests.py --search-only
```

## 문서 색인 재구성

Elasticsearch 색인이 유실되었거나 볼륨을 교체한 뒤 PostgreSQL의 현재 권한·보존 정책을 기준으로 색인을 다시 만들 때 사용합니다. 먼저 API Pod에서 변경 없는 미리보기를 실행하고, 확인한 뒤 실제 재구성을 실행합니다.

```sh
kubectl exec -n <namespace> deploy/<api-deployment> -- python scripts/reindex_documents.py --dry-run
kubectl exec -n <namespace> deploy/<api-deployment> -- python scripts/reindex_documents.py
```

명령은 `document_versions`를 기준으로 권한 검사를 통과한 메타데이터만 안정적인 버전 ID로 색인하고, PostgreSQL의 현재 정책상 색인할 수 없는 기존 ID는 제거합니다. 색인 Job을 생성하거나 수정하지 않습니다. `--dry-run`은 Elasticsearch 매핑과 문서를 변경하지 않으며, 예상 색인·삭제 수를 출력합니다. 실행 결과에는 대상 버전, 색인, 제거, 실패 건수가 표시됩니다. 문서 제목이나 본문은 출력하지 않습니다. 실패 건수가 0이 아닌 경우 명령은 실패 코드로 종료합니다.

PostgreSQL만 필요한 테스트는 다음과 같이 전용 DB를 준비하고, 실행할 파일을 지정할 수 있습니다.

```sh
docker run -d --rm --name haejwo-test-postgres \
  -e POSTGRES_USER=haejwo_test -e POSTGRES_PASSWORD=local-test-only \
  -e POSTGRES_DB=haejwo_test -p 127.0.0.1:55439:5432 postgres:18.7

until docker exec haejwo-test-postgres pg_isready -U haejwo_test -d haejwo_test; do sleep 1; done

HAEJWO_TEST_DATABASE_URL='postgresql+psycopg://haejwo_test:local-test-only@127.0.0.1:55439/haejwo_test' uv run pytest tests/test_service_ops_api.py

docker stop haejwo-test-postgres
```

DB 테스트는 `127.0.0.1`의 `haejwo_test` 데이터베이스만 허용합니다. 각 테스트는 임의 이름의 스키마를 생성하고 종료 후 해당 스키마만 삭제합니다. 환경 변수를 지정하지 않으면 DB 테스트는 실패합니다. Linux 기본 글꼴 경로를 사용할 수 없는 환경에서는 `PDF_FONT_REGULAR`과 `PDF_FONT_BOLD`에 테스트용 글꼴 경로를 지정합니다.

### DB 접근 방식

- 현재 FastAPI는 동기 SQLAlchemy `Engine`과 `UnitOfWork`를 사용한다. DB를 사용하는 API 처리와 사전 인가·오류 감사·SSE 조회는 Starlette threadpool에서 실행한다. Celery Worker도 동기 DB 연결과 트랜잭션을 사용한다.
- API의 주 트랜잭션과 Worker의 재시도 가능한 DB 작업은 `run_uow_transaction()`으로 `UnitOfWork` 생성과 격리 수준 설정을 공통 처리한다. 다른 개별 트랜잭션은 기존 방식을 유지한다.
- `run_db_transaction()`은 DB 작업만 포함하는 콜백을 트랜잭션으로 실행한다. PostgreSQL이 트랜잭션을 되돌렸다고 알리는 `40P01`(교착)과 `40001`(직렬화 실패)만 최대 세 번 시도한다. 연결 단절, 커밋 결과 불명확 및 그 밖의 DB 오류는 다시 실행하지 않는다.
- `tests/test_issue10_database_access.py`는 PostgreSQL 실제 행 잠금 대기·커밋, `40P01`/`40001` 재시도와 롤백, 재시도 한도, 재시도 금지 오류, 커밋 완료 후 연결 오류 모의 주입 및 threadpool DB 처리 중 이벤트 루프 진행을 확인한다. 커밋 오류는 연결을 실제로 끊은 시험이 아니라 DBAPI 커밋 성공 뒤 `connection_invalidated` 오류를 주입한 모의 시험이다. threadpool 검증은 API가 사용하는 실행 방식을 확인하며, 부하가 큰 상황의 threadpool 포화까지 검증하지는 않는다.
- API와 Worker의 DB 접근은 현재 동기 방식을 유지하기로 결정했다. API에서 DB 작업은 별도 스레드에 맡긴다. 스레드 포화 부하와 실제 운영 환경의 장애는 별도 검증이 필요하다.
- `UnitOfWork`는 SQLAlchemy 연결과 테이블 구조에 결합되어 있고 일부 업무 코드가 직접 쿼리를 실행한다. 업무별 Repository와 인터페이스 주입으로 분리하는 작업 및 비동기 DB 전환은 아직 수행하지 않았다.

## PR 병합 방식

- 작업 브랜치에서 `dev`로 보내는 PR은 스쿼시 병합합니다.
- `dev`에서 운영 브랜치 `main`으로 보내는 PR은 커밋 병합합니다.

## 서비스 관리자 권한

서비스 관리자 권한은 모든 팀에 적용됩니다. 업무에 필요한 최소 인원에게 본인 계정으로 부여하며 공유 계정은 사용하지 않습니다. 서비스 관리자 권한은 웹 API에서 부여하거나 회수하지 않습니다. 배포 담당자만 데이터베이스 연결 권한이 제한된 배포 환경에서 아래 명령을 실행합니다. 권한 변경과 감사 기록은 같은 데이터베이스 트랜잭션에 저장됩니다. 이메일이나 이름 대신 가입자 UUID를 사용하며, 명령은 자격증명이나 연결 주소를 출력하지 않습니다.

```sh
uv run python scripts/manage_service_operator.py grant USER_UUID
uv run python scripts/manage_service_operator.py revoke USER_UUID
```

권한을 부여하거나 회수할 때마다 승인 근거, 대상 UUID, 실행자, 시각, 결과를 배포 변경 기록에 남깁니다. 담당 업무가 변경되거나 운영 역할이 끝나면 권한을 회수합니다. 식별 가능한 운영 감사 기록은 기존 90일 보존을 적용합니다. 매주 감사 기록을 점검하고 이상 징후가 발생하면 즉시 확인합니다.

운영 API는 명세된 팀 관리 정보와 사용량 집계를 제공합니다. 개인 업무의 비공개 문서·보고서 본문과 파일 내용은 제공하지 않습니다.

## 보고서 양식 원본 등록 및 복구

회원이 새 양식을 제출하는 정식 경로는 인증된 `/template-registrations` API와 해당 등록 작업입니다. `scripts/register_template.py`의 `--flow-*` 및 `--native-flow` 경로는 승인된 정의·원본을 검증하고 카탈로그를 준비하는 로컬 도구입니다. 공개 흐름 준비는 `APP_ENV=test|development`와 로컬 저장소를 요구하고, 네이티브 흐름 준비는 `APP_ENV=test`, 테스트 어댑터와 로컬 저장소를 요구합니다. 이 조건은 사용자 등록 API의 활성화 플래그가 아니라 테스트·준비 자산을 제품 요청 경로와 분리하는 보호입니다.

양식 원본 검증과 등록 스크립트는 같은 배포에 포함합니다. 운영 Worker를 교체하기 전에 양식 자산 테이블 마이그레이션을 적용하고, 현재 사용하는 공용 양식과 진행 중인 업무가 참조하는 양식 버전에 승인된 원본과 DOCX 매핑을 연결합니다. 등록 명령으로 모든 대상 버전의 두 원본과 매핑을 연결한 뒤 기존 버전 ID를 확인합니다. 알 수 없는 버전, 누락 원본, 배포에 사용할 격리 S3·KMS 검증이 남아 있으면 Worker를 교체하지 않습니다. 신규 생성에는 두 원본이 필요하며 검증한 MD를 작성 기준으로 사용합니다. PDF 렌더링에는 원본과 매핑이 필요하고, 이미 확정된 본문과 승인 PDF는 기존 저장본을 사용합니다.

승인된 공용 양식의 정의 JSON은 `template_key`, `version`, `schema`를 포함합니다. 신규 버전은 MD 작성 기준과 DOCX 원본을 함께 등록합니다.

현재 승인된 양식 4종의 원본 파일, 등록 정의 JSON 및 작성 기준은 [`docs/approved_report_templates/`](docs/approved_report_templates/)에 보관합니다. 주간보고서 정의는 v3이며 나머지 정기보고서·회의록·지출결의서 정의는 v2입니다. 원본 파일명은 `01_weekly_report`, `02_periodic_report`, `03_meeting_minutes`, `04_expense_approval`입니다. 예를 들어 주간보고서는 다음과 같이 등록합니다.

```sh
uv run python scripts/register_template.py \
  docs/approved_report_templates/definitions/weekly_report.json \
  --apply-approved \
  --markdown docs/approved_report_templates/01_weekly_report.md \
  --docx docs/approved_report_templates/01_weekly_report.docx
```

`schema.x-docx-mapping`에는 비공개 출력 정의를 넣습니다. 표·행·열 번호는 1부터 시작합니다. `fields`는 확인된 항목을 원본의 빈 셀에 연결합니다. `repeats`는 `section_id`와 `source_table`(기본 1), 원본 표 번호, 머리글, 교체할 빈 행 범위를 지정합니다. 예를 들어 다음 정의는 요약을 첫 번째 표에 넣고 두 번째 표의 2~4행을 보고서 표의 실제 행으로 교체합니다.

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

작성자·제목·작성일·기간은 각각 `author`, `title`, `created_date`, `period_start`, `period_end`, `period`로 연결할 수 있습니다. 후속 조치용 3열 반복표는 `from_followups: true`로 지정합니다. 지출 표의 `expense_totals`는 `supply_column`, `tax_column`, `amount_column`, `total_row`를 지정합니다. 서버가 정식 본문을 저장할 때 원 단위 합계를 확정합니다. PDF, 승인 및 백업은 같은 본문을 사용하고, 미확인 금액은 확인 필요로 표시합니다. 출력은 기존 나눔고딕으로 DOCX 본문의 문단과 표 구조를 재현하며 PDF 렌더러가 페이지를 나눕니다.

`schema.x-report-body-schema`는 고정 버전으로 만든 정식 본문에 적용하는 검증 규칙입니다. JSON Schema Draft 2020-12의 인라인 규칙을 사용합니다. 승인 전에 추가로 확정해야 하는 값은 `schema.x-report-approval-schema`로 지정합니다. 지출 표의 공급가액·부가세는 저장할 때 미확정 상태로 둘 수 있고, 승인할 때는 두 값과 확정 합계를 검증합니다. `schema.x-user-authored-sections`에 직접 작성할 항목 ID를 지정하면 생성 시 빈칸으로 남기고 편집 시 입력한 값을 보존합니다. 소속부서도 사용자가 확인해 입력한 항목으로 연결할 수 있습니다.

반복 범위에는 빈 셀과 지출 합계 칸의 승인된 기본 수식만 허용합니다. 표가 여러 페이지에 걸칠 때는 등록한 머리글을 반복합니다. 독립 결재란은 `approval_table`로 지정하며, 출력 시 승인 날짜·결과·의견을 앞서 기록하지 않습니다. 실제 검토자와 판정은 승인 이력에 남습니다.

```sh
uv run python scripts/register_template.py definition.json \
  --apply-approved --markdown template.md --docx template.docx
```

새 템플릿 버전을 등록할 때는 해당 JSON의 `version`을 올리고 승인된 MD·DOCX 원본을 모두 전달합니다. 공용 Flow의 기존 CLI 기본값 v1은 레이아웃 없는 과거 등록과의 호환을 위해 유지합니다. 승인 정의나 레이아웃이 바뀌는 신규 등록은 `--flow-version`에 새 버전을 명시하고, 원본 레이아웃이 등록된 키에는 `--reference-layout`도 지정합니다. 같은 버전의 정의, 매핑 또는 연결된 원본은 덮어쓸 수 없습니다. 다만 기존 버전의 정의가 요청 정의와 정확히 같고 DB에 원본 자산 행이 0건이면, 승인된 MD·DOCX 원본 쌍을 연결할 수 있습니다. 이 복구는 정의, 기존 ID 및 활성·비활성 상태를 변경하지 않습니다. 원본 자산이 일부만 연결되어 있거나 정의가 다르면 복구를 거부하며 새 버전을 등록해야 합니다.

회원 API는 DB 마이그레이션이 끝난 뒤 시작할 때 기본 34종을 등록하고 기존 등록을 검증합니다. 기본 배포 카탈로그는 공용 30종 v2와 네이티브 양식 4종(주간보고서 v3, 나머지 v2)입니다. 기존 버전의 ID, 정의, 원본, 활성 상태와 기존 보고서·승인본의 버전 참조는 유지됩니다. 새 작업 선택에는 각 양식 키에서 가장 높은 검증 완료 버전만 표시하고, 과거 보고서는 저장된 버전 참조를 계속 사용합니다. 레거시 공용 Flow의 레이아웃 없는 버전도 원본 PDF와 허용된 기존 검증 해시가 유효하면 보존할 수 있지만, 신규 버전은 새 번호로 등록해야 합니다.

자동 등록이 `IDEMPOTENCY_CONFLICT`로 시작을 중단하면 DB의 해당 키별 버전, 정의와 인쇄 레이아웃, 등록 검증 정보, 원본 파일의 크기·SHA-256을 확인합니다. 손상된 승인본을 삭제하거나 같은 버전에 덮어쓰지 않습니다. 승인된 수정이 필요하면 새 버전을 준비하고, DB 복구 후 마이그레이션과 회원 API 시작을 다시 실행합니다. 여러 인스턴스와 CLI 등록은 같은 템플릿 키 잠금으로 직렬화되므로 실패한 등록 뒤에는 동일한 시작 절차를 재시도할 수 있습니다.

DB 트랜잭션이 실패하면 객체 저장소에 DB 자산 행 없이 원본 파일 하나가 남을 수 있습니다. 두 파일과 정의를 그대로 둔 채 같은 명령으로 재시도하면 서버가 예상 경로의 실제 바이트·크기·SHA-256을 확인하고 누락된 파일 저장과 자산 행 등록을 마칩니다. 바이트가 다르거나 DB에 일부 자산 행만 연결된 경우에는 `IDEMPOTENCY_CONFLICT`로 중단합니다. 충돌 시 원본 파일과 DB 자산 참조를 확인하기 전에는 키를 삭제하거나 다른 내용으로 재시도하지 않습니다.

DB에 연결되지 않은 중단 객체를 정리하려면 동일한 정의와 해당 원본 파일을 지정하고 명시적으로 확인합니다. 이 작업은 버전 등록과 같은 잠금으로 직렬화되고, 객체 키·파일 바이트·크기·SHA-256을 확인합니다. 버전에 연결된 자산이 하나라도 있거나 DB에서 객체 키를 참조하면 삭제를 거부합니다.

```sh
uv run python scripts/register_template.py definition.json \
  --apply-approved --cleanup-unlinked markdown --markdown template.md \
  --confirm-cleanup
```

DOCX 원본 정리에는 `--cleanup-unlinked docx --docx template.docx`를 사용합니다. 파일이 없거나 예상 바이트와 다르면 정리하지 않습니다. 실제 S3의 권한과 버전 삭제 동작은 격리된 테스트 자원으로 별도 검증해야 합니다.

## 운영 배포

`compose.production.yaml`은 운영용 구성입니다. 기본 `compose.yaml`과 테스트 로그인, 가상 계정, 테스트 비밀키를 운영에 사용하지 마세요. 운영 이미지를 별도 태그로 빌드하고, 백엔드와 프런트엔드가 공유할 외부 Docker 네트워크를 준비하세요. HTTPS 종료와 공개 도메인 연결은 별도 인그레스에서 처리합니다. 백엔드 API 포트는 로컬 호스트에만 바인딩됩니다.

운영 구성에는 인증서와 호스트 이름을 검증하는 PostgreSQL (`sslmode=verify-full`), Redis (`rediss`와 `ssl_cert_reqs=required`), HTTPS Elasticsearch, S3 및 KMS 설정이 필요합니다. 서비스 계정에 필요한 최소 권한과 TLS 신뢰 체인을 별도로 구성해야 합니다. `HAEJWO_ORIGIN`은 경로가 없는 HTTPS 출처입니다.

운영 이미지는 음성 전사에 필요한 모델 패키지를 포함합니다. 문서 추출은 pdfplumber 기반이며 별도 추출 모델 가중치를 사용하지 않습니다. 음성 모델 가중치 준비, 실행 환경의 저장 공간과 외부 연결은 별도로 확인해야 합니다.

Compose가 요구하는 `HAEJWO_*` 변수에는 이미지 이름, 네트워크 이름, 서비스 설정 및 비밀 파일의 **경로**를 지정합니다. DB·Redis·검색 URL, 세션 키, Google OAuth 자격증명, OpenAI 키는 각각 `HAEJWO_*_FILE`이 가리키는 Docker runtime secret 파일로 전달합니다. 비밀값을 이미지나 저장소에 넣지 마세요. 컨테이너는 UID 10001로 실행되므로 파일 기반 Compose secret은 해당 UID에서 읽을 수 있도록 제한된 권한으로 준비해야 합니다. 마이그레이션은 배포 대상 DB를 확인한 뒤 별도 배포 절차에서 실행합니다.

요청 본문은 JSON 2,000,000바이트, multipart 전체 51,000,000바이트로 제한됩니다. 개별 파일 제한은 50,000,000바이트입니다. 외부 인그레스에도 이에 맞는 요청 크기와 시간 제한을 설정하세요.

## 사내 운영 로그인

회원 API와 사내 운영 API는 같은 DB를 사용하며 프로세스, 호스트, OAuth 클라이언트와 세션을 분리합니다. 회원 API에는 운영 경로가 등록되지 않습니다. 운영 API에서는 활성 운영 권한이 있는 기존 계정만 Google 신원 확인 후 로그인할 수 있습니다. 사업용 Drive/Gmail 연결과 계정 생성은 회원 앱에서 처리합니다.

운영 Compose의 `operator-api`에는 내부 HTTPS 원점(`HAEJWO_OPERATOR_ORIGIN`), 내부 네트워크(`HAEJWO_OPERATOR_NETWORK`), 운영 전용 Google 클라이언트 ID·시크릿 및 세션 키 파일을 지정합니다. Google에는 내부 호스트의 `/api/v1/ops/auth/google/callback`을 등록합니다. 내부 네트워크는 DB와 Redis에 접근할 수 있어야 합니다. 외부 회원 도메인으로 운영 서비스를 라우팅하지 않습니다. 운영자 권한을 부여하고 회수하는 기존 배포 절차와 감사 기록이 적용됩니다.
