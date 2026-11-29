"""실제 HTTP/Worker/DB 경로를 단일 시나리오로 확인한다. 가상 계정만 사용한다."""

import argparse
import hashlib
import time
from uuid import uuid4

import httpx


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--origin", default=None)
    p.add_argument("--test-key", default="local-test-only")
    args = p.parse_args()
    with httpx.Client(base_url=args.url, timeout=15) as c:

        def call(method, path, body=None, **kwargs):
            headers = {
                "Origin": args.origin or args.url,
                "Idempotency-Key": str(uuid4()),
                **kwargs.pop("headers", {}),
            }
            if csrf:
                headers["X-CSRF-Token"] = csrf
            if body is not None:
                kwargs["json"] = body
            r = c.request(method, "/api/v1" + path, headers=headers, **kwargs)
            r.raise_for_status()
            return r.json()["data"]

        csrf = None
        print("health", call("GET", "/health"))
        c.post(
            "/test/session",
            params={"email": "author@example.test"},
            headers={"X-Test-Key": args.test_key},
        ).raise_for_status()
        me = c.get("/api/v1/me")
        me.raise_for_status()
        csrf = me.headers["X-CSRF-Token"]
        d = call("GET", "/dashboard")
        assert not d["active_run"], (
            "기존 활성 업무가 있습니다. 다른 테스트 프로젝트에서 실행하세요."
        )
        work = call(
            "POST",
            "/workflows",
            {
                "template_id": d["templates"][0]["id"],
                "source_ids": [],
                "input_modes": ["direct"],
            },
        )
        rid = work["run"]["id"]
        raw = "가상 회의 결과: 백엔드 E2E 검증".encode()
        item = call(
            "POST",
            f"/runs/{rid}/inputs",
            {"source_kind": "direct", "client_filename": "smoke.txt"},
        )
        up = call(
            "POST",
            "/uploads",
            {
                "purpose": "input",
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "filename": "smoke.txt",
                "media_type": "text/plain",
                "run_id": rid,
                "input_id": item["id"],
            },
        )
        call(
            "PUT",
            f"/uploads/{up['id']}/content",
            content=raw,
            headers={"Content-Type": "application/octet-stream"},
        )
        call("POST", f"/inputs/{item['id']}/upload", {"upload_id": up["id"]})
        call(
            "POST", f"/runs/{rid}/input-selection/complete", {"input_modes": ["direct"]}
        )
        for _ in range(60):
            state = call("GET", f"/runs/{rid}")
            if state["status"] == "editing":
                break
            if state["status"] == "blocked":
                raise RuntimeError(state)
            time.sleep(2)
        else:
            raise RuntimeError("120초 내 생성·검수 완료되지 않음")
        w = call("GET", f"/workflows/{work['workflow']['id']}")
        rep = call("GET", f"/reports/{w['latest_report_id']}")
        assert (
            "가상 회의 결과" in rep["current_revision"]["body"]["sections"][0]["text"]
        )
        print("PASS: 직접 입력 → Job 처리 → 보고서 생성·검수", rep["id"])
        call("POST", f"/runs/{rid}/end", {})


if __name__ == "__main__":
    main()
