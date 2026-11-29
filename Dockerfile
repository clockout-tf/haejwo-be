FROM ghcr.io/astral-sh/uv:0.13.10 AS uv
FROM python:3.14.10-slim AS lock-tools
COPY --from=uv /uv /uvx /usr/local/bin/
ENV PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
RUN python -c 'import sys; assert sys.version_info[:3] == (3, 14, 10)' \
    && test "$(uv --version | cut -d ' ' -f 2)" = 0.13.10

# 최초 lock 생성 전용: 모든 그룹/extra를 uv로 해결한다.
FROM lock-tools AS lock-resolve
COPY pyproject.toml .python-version ./
RUN uv lock --python 3.14.10 && uv lock --check
FROM scratch AS lock-export
COPY --from=lock-resolve /app/uv.lock /uv.lock

FROM lock-tools AS runtime
ENV UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH PYTHONPATH=/app
RUN apt-get update && apt-get install -y --no-install-recommends fonts-nanum ca-certificates curl && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml .python-version uv.lock ./
ARG INSTALL_MODELS=0
ARG INSTALL_OBSERVABILITY=0
ARG INSTALL_DEV=0
RUN set -eu; \
    set -- --locked --no-default-groups; \
    if [ "$INSTALL_DEV" = 1 ]; then set -- "$@" --group dev; fi; \
    if [ "$INSTALL_MODELS" = 1 ]; then set -- "$@" --extra models; fi; \
    if [ "$INSTALL_OBSERVABILITY" = 1 ]; then set -- "$@" --extra observability; fi; \
    uv sync "$@"
RUN groupadd --gid 10001 haejwo && useradd --uid 10001 --gid 10001 --no-create-home haejwo \
    && mkdir -p /data/storage /app/.local /var/cache/haejwo \
    && chown -R 10001:10001 /data /app /var/cache/haejwo
COPY --chown=10001:10001 . .
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
