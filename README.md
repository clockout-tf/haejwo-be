# 해줘 백엔드

FastAPI와 Celery를 사용하는 문서 기반 업무·보고서 애플리케이션입니다. PostgreSQL, Redis, Elasticsearch를 사용합니다.

## 로컬 실행

Docker Engine과 Docker Compose가 필요합니다. 프런트엔드와 백엔드를 같은 상위 디렉터리의 `frontend`, `backend`로 배치한 뒤:

```sh
cd ../frontend
sh scripts/run_integrated.sh
```

기본 Compose 구성은 테스트용 어댑터와 가상 계정만 사용합니다. 실제 자격증명이나 업무 데이터를 넣지 마세요. API 문서는 `http://localhost:8000/docs`에서 확인할 수 있습니다. 애플리케이션이 사용하는 API 계약은 `docs/openapi_v1.4.0.yaml`에 있습니다.

백엔드 의존성은 Python 3.14.10과 `uv.lock`을 기준으로 합니다. 마이그레이션은 `alembic upgrade head`로 적용합니다. 테스트 외 환경에서는 실제 데이터베이스, 저장소, 인증 및 외부 서비스 설정이 필요하며 기본 테스트 Compose를 운영 환경으로 사용하지 않습니다.

## 운영 배포

`compose.production.yaml`은 운영용 구성입니다. 기본 `compose.yaml`과 테스트 로그인, 가상 계정, 테스트 비밀키를 운영에 사용하지 마세요. 운영 이미지를 별도 태그로 빌드하고, 백엔드와 프런트엔드가 공유할 외부 Docker 네트워크를 준비하세요. HTTPS 종료와 공개 도메인 연결은 별도 인그레스에서 처리합니다. 백엔드 API 포트는 로컬 호스트에만 바인딩됩니다.

운영 구성에는 인증서와 호스트 이름을 검증하는 PostgreSQL (`sslmode=verify-full`), Redis (`rediss`와 `ssl_cert_reqs=required`), HTTPS Elasticsearch, S3 및 KMS 설정이 필요합니다. 서비스 계정에 필요한 최소 권한과 TLS 신뢰 체인을 별도로 구성해야 합니다. `HAEJWO_ORIGIN`은 경로가 없는 HTTPS 출처입니다.

운영 이미지는 문서 추출과 음성 전사에 필요한 모델 패키지를 포함합니다. 모델 가중치 준비, 실행 환경의 저장 공간과 외부 연결은 별도로 확인해야 합니다.

Compose가 요구하는 `HAEJWO_*` 변수에는 이미지 이름, 네트워크 이름, 서비스 설정 및 비밀 파일의 **경로**를 지정합니다. DB·Redis·검색 URL, 세션 키, Google OAuth 자격증명, OpenAI 키는 각각 `HAEJWO_*_FILE`이 가리키는 Docker runtime secret 파일로 전달합니다. 비밀값을 이미지나 저장소에 넣지 마세요. 컨테이너는 UID 10001로 실행되므로 파일 기반 Compose secret은 해당 UID에서 읽을 수 있도록 제한된 권한으로 준비해야 합니다. 마이그레이션은 배포 대상 DB를 확인한 뒤 별도 배포 절차에서 실행합니다.

요청 본문은 JSON 2,000,000바이트, multipart 전체 51,000,000바이트로 제한됩니다. 개별 파일 제한은 50,000,000바이트입니다. 외부 인그레스에도 이에 맞는 요청 크기와 시간 제한을 설정하세요.
