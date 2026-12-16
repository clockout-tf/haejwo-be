# 백엔드 관측 계약

보안 관제의 1단계 계약은 [인프라 이슈 #7](https://github.com/clockout-tf/haejwo-infra/issues/7)의 보안팀 합의를 따른다. 백엔드는 고정 오류 코드가 포함된 HTTP 지표와 내용 없는 요청 로그를 제공하고, 인프라는 코드별 규칙·위험도 집계와 대시보드를 구성한다.

## HTTP 지표

| 지표 | 고정 속성 |
|---|---|
| `haejwo.http.count` | `operation`, `status`, `outcome`, `error_code` |
| `haejwo.http.duration` | `operation`, `status`, `outcome`, `error_code` |

`operation`, `outcome`, `error_code`는 코드 또는 계약에서 허용한 유한한 값만 사용한다. 오류 코드가 없는 요청이나 계약에 없는 값은 `error_code="none"`으로 집계한다. `request_id`, 사용자·업무 식별자, 요청·응답 본문, URL, 자격증명은 지표 속성에 넣지 않는다.

## 보안 관제 경계

- 인프라는 고정 `error_code`를 #7의 G-xx·위험도 매핑에 연결해 규칙별 차단 및 위험도별 건수를 표시한다. 상 등급은 즉시 알림, 중 등급은 정상 부하를 측정한 후 반복 임계값을 정해 알림, 하 등급은 집계만 한다.
- `RESOURCE_NOT_FOUND`는 권한 없는 자원의 존재를 감추는 정상 응답과 구분할 수 없어 보안 규칙 집계에서 제외한다. G-04 전용 오류와 G-06 수신자 제한 오류는 현재 구현에서 구분되지 않으므로 별도 판정 지표가 필요한 2단계 대상으로 남긴다.
- G-02 주입 무력화는 차단 오류 코드가 없어 이 지표의 규칙별 집계에서 제외한다. `LOOKUP_ADMISSION_UNAVAILABLE`, `INTEGRATION_UNAVAILABLE` 등 503은 운영 실패로 분류한다.
- 요청 로그에는 고정 `error_code`와 `request_id`를 기록해 건수에서 상세 요청을 추적할 수 있다. 알림에는 `request_id`나 업무·사용자 식별자를 넣지 않는다.
- Grafana·Prometheus 조회는 내부 구성원으로 제한한다. 서비스 사용자와 외부 사용자의 접근 차단, 계정 및 알림 채널은 인프라 운영 범위다.

규칙·위험도 매핑과 알림 운영 기준의 원본은 인프라 #7 및 연결된 보안 산출물이다. 이 문서는 백엔드가 내보내는 값과 인계 경계만 정의한다.
