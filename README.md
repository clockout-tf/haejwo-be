# 해줘 백엔드

FastAPI와 Celery를 사용하는 문서 기반 업무·보고서 애플리케이션입니다. PostgreSQL, Redis, Elasticsearch를 사용합니다.

## 로컬 실행

Docker Engine과 Docker Compose가 필요합니다. 프런트엔드와 백엔드를 같은 상위 디렉터리의 `frontend`, `backend`로 배치한 뒤:

```sh
cd ../frontend
sh scripts/run_integrated.sh
```

기본 Compose 구성은 테스트용 어댑터와 가상 계정만 사용합니다. 실제 자격증명이나 업무 데이터를 넣지 마세요. API 문서는 `http://localhost:8000/docs`에서 확인할 수 있습니다. 애플리케이션이 사용하는 API 계약은 `docs/openapi.yaml`에 있습니다.

백엔드 의존성은 Python 3.14.10과 `uv.lock`을 기준으로 합니다. 마이그레이션은 `alembic upgrade head`로 적용합니다. 테스트 외 환경에서는 실제 데이터베이스, 저장소, 인증 및 외부 서비스 설정이 필요하며 기본 테스트 Compose를 운영 환경으로 사용하지 않습니다.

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

DB가 필요한 테스트는 격리된 PostgreSQL을 사용합니다. 예를 들어 다음 명령으로 테스트 전용 DB를 실행하고 전체 테스트를 수행할 수 있습니다.

```sh
docker run -d --rm --name haejwo-test-postgres \
  -e POSTGRES_USER=haejwo_test -e POSTGRES_PASSWORD=local-test-only \
  -e POSTGRES_DB=haejwo_test -p 127.0.0.1:55439:5432 postgres:18.7

until docker exec haejwo-test-postgres pg_isready -U haejwo_test -d haejwo_test; do sleep 1; done

HAEJWO_TEST_DATABASE_URL='postgresql+psycopg://haejwo_test:local-test-only@127.0.0.1:55439/haejwo_test' uv run pytest

docker stop haejwo-test-postgres
```

DB 테스트는 `127.0.0.1`의 `haejwo_test` 데이터베이스만 허용합니다. 각 테스트는 임의 이름의 스키마를 생성하고 종료 후 해당 스키마만 삭제합니다. 환경 변수를 지정하지 않으면 DB 테스트는 실패합니다. Linux 기본 글꼴 경로를 사용할 수 없는 환경에서는 `PDF_FONT_REGULAR`과 `PDF_FONT_BOLD`에 테스트용 글꼴 경로를 지정합니다.

## PR 병합 방식

- 작업 브랜치에서 `dev`로 보내는 PR은 스쿼시 병합합니다.
- `dev`에서 운영 브랜치 `main`으로 보내는 PR은 커밋 병합합니다.

## 운영 배포

`compose.production.yaml`은 운영용 구성입니다. 기본 `compose.yaml`과 테스트 로그인, 가상 계정, 테스트 비밀키를 운영에 사용하지 마세요. 운영 이미지를 별도 태그로 빌드하고, 백엔드와 프런트엔드가 공유할 외부 Docker 네트워크를 준비하세요. HTTPS 종료와 공개 도메인 연결은 별도 인그레스에서 처리합니다. 백엔드 API 포트는 로컬 호스트에만 바인딩됩니다.

운영 구성에는 인증서와 호스트 이름을 검증하는 PostgreSQL (`sslmode=verify-full`), Redis (`rediss`와 `ssl_cert_reqs=required`), HTTPS Elasticsearch, S3 및 KMS 설정이 필요합니다. 서비스 계정에 필요한 최소 권한과 TLS 신뢰 체인을 별도로 구성해야 합니다. `HAEJWO_ORIGIN`은 경로가 없는 HTTPS 출처입니다.

운영 이미지는 음성 전사에 필요한 모델 패키지를 포함합니다. 문서 추출은 pdfplumber 기반이며 별도 추출 모델 가중치를 사용하지 않습니다. 음성 모델 가중치 준비, 실행 환경의 저장 공간과 외부 연결은 별도로 확인해야 합니다.

Compose가 요구하는 `HAEJWO_*` 변수에는 이미지 이름, 네트워크 이름, 서비스 설정 및 비밀 파일의 **경로**를 지정합니다. DB·Redis·검색 URL, 세션 키, Google OAuth 자격증명, OpenAI 키는 각각 `HAEJWO_*_FILE`이 가리키는 Docker runtime secret 파일로 전달합니다. 비밀값을 이미지나 저장소에 넣지 마세요. 컨테이너는 UID 10001로 실행되므로 파일 기반 Compose secret은 해당 UID에서 읽을 수 있도록 제한된 권한으로 준비해야 합니다. 마이그레이션은 배포 대상 DB를 확인한 뒤 별도 배포 절차에서 실행합니다.

요청 본문은 JSON 2,000,000바이트, multipart 전체 51,000,000바이트로 제한됩니다. 개별 파일 제한은 50,000,000바이트입니다. 외부 인그레스에도 이에 맞는 요청 크기와 시간 제한을 설정하세요.
