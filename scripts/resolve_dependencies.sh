#!/usr/bin/env sh
# 실제 패키지 관리자의 lock을 만든다. 기존 파일은 덮어쓰지 않는다.
set -eu
cd "$(dirname "$0")/.."
lock=uv.lock
mode="${1:---docker}"
case "$mode" in --docker|--host) ;; *) echo '사용법: sh scripts/resolve_dependencies.sh [--docker|--host]' >&2; exit 2;; esac
if [ -e "$lock" ]; then
    test -s "$lock" || { echo "$lock 파일이 비어 있습니다. 원인을 확인하세요." >&2; exit 1; }
    echo "기존 $lock 재사용. 설치 시 일치 여부를 검사합니다."
    exit 0
fi
if [ "$mode" = --host ]; then
    python -c 'import sys; assert sys.version_info[:3] == (3, 14, 10)' || { echo 'CPython 3.14.10 필요' >&2; exit 1; }
    test "$(uv --version | cut -d ' ' -f 2)" = 0.13.10 || { echo 'uv 0.13.10 필요' >&2; exit 1; }
    python scripts/verify-dependencies.py
    uv lock --python 3.14.10
    uv lock --check
    python scripts/verify-dependencies.py --locked
else
    command -v docker >/dev/null || { echo 'Docker 또는 정확한 호스트 도구(--host)가 필요합니다.' >&2; exit 1; }
    tmpdir="$(mktemp -d)"
    trap 'rm -rf "$tmpdir"' EXIT HUP INT TERM
    DOCKER_BUILDKIT=1 docker build --target lock-export --output "type=local,dest=$tmpdir" .
    test -s "$tmpdir/$lock" || { echo '실제 resolver lock 산출물 없음' >&2; exit 1; }
    # 같은 시간에 다른 프로세스가 만들었다면 덮어쓰지 않는다.
    if [ -e "$lock" ]; then echo "$lock 이미 생성됨. 기존 파일 유지."; else
        # 임시 파일에 완전히 기록한 뒤 같은 디렉터리에서 원자적으로 연결한다.
        staged="$(mktemp "./.${lock}.XXXXXX")"
        cp "$tmpdir/$lock" "$staged"
        chmod 644 "$staged"
        if ! ln "$staged" "$lock"; then rm -f "$staged"; echo 'lock 생성 경합 또는 파일시스템 오류' >&2; exit 1; fi
        rm -f "$staged"
    fi
fi
echo "$lock 실제 해결 결과 생성 완료. 팀 검토 후 커밋하세요."
