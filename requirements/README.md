# 직접 의존성 선언 (lock 아님)

`pyproject.toml`이 유일한 선언 원본이다. 아래 `.in` 파일은 조회·인계용 직접 버전 고정 목록이며 전이 의존성이나 해시를 보장하지 않는다.

- `base.in`: API 및 업무 실행
- `models.in`: 외부 모델 처리 선택 그룹
- `observability.in`: 선택 계측 그룹
- `dev.in`: 로컬 개발·테스트
- `audit.in`: pip-audit

설치에는 `uv.lock` 및 `uv sync --locked`를 사용한다. 직접 핀 목록은 `python scripts/verify-dependencies.py`가 원본과 대조한다.

목록 재생성: `python scripts/verify-dependencies.py --export` (pyproject.toml 수정 후 실행). 수동으로 `.in` 파일을 수정하지 않는다.
