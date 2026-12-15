#!/usr/bin/env bash
set -euo pipefail

tag="${1:?TAG is required}"
digest="${2:?DIGEST is required}"

for file in apps/haejwo-api/kustomization.yaml apps/haejwo-workers/kustomization.yaml; do
    sed -i -E "s|^(    newTag: ).*|\1${tag}|; s|^(    digest: ).*|\1${digest}|" "$file"
    if ! grep -Fqx -- "    newTag: ${tag}" "$file"; then
        echo "${file}: newTag 반영 확인 실패" >&2
        exit 1
    fi
    if ! grep -Fqx -- "    digest: ${digest}" "$file"; then
        echo "${file}: digest 반영 확인 실패" >&2
        exit 1
    fi
done
