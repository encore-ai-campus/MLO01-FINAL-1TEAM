# 서버별 적용과 복구

[팀 배포 가이드](README.md) · [검사 목록](ci.md) · [DB01 상세](database.md) · [인계 양식](handoff.md)

## 적용 순서를 정하는 법

먼저 모니터링과 복구 경로를 확인하고 실제로 변경할 서버만 선택합니다. 아래는 새 DB가 기존 APP·PIPE와 호환되는 경우의 예입니다. 이전 버전이 새 스키마에서 동작하지 않으면 양쪽 버전을 지원하는 서비스부터 준비하거나 함께 전환할 유지보수 시간을 정합니다.

```mermaid
flowchart TD
    A["DB 변경과 호환성 확인"] --> B{"새 스키마가 필요한가?"}
    B -->|필요| C["DB01 적용 이력과 결과 확인"]
    B -->|현재 버전 사용| D["기존 DB 계약 확인"]
    C --> E["APP01 검색·세션 검증"]
    D --> E
    E --> F["PIPE01 접수·처리·게시 검증"]
    E --> G["WEB01 화면·API 검증"]
    F --> H["브라우저에서 게시 후 검색 확인"]
    G --> H
    H --> I["MON01 대상 수집과 경보 확인"]
```

여러 서버를 자동으로 일괄 교체하는 워크플로는 없습니다. 검증이 실패하거나 적용 상태를 모르면 영향을 받는 후속 전환을 보류합니다.

## APP01 · 검색과 질의응답

**발행**은 [RAG CI](../.github/workflows/rag-ci.yml)가 담당합니다. `dev`의 이미지 입력이 변경되고 `RAG 시험`이 통과하면 `rag-api` 이미지를 검증해 GitHub Container Registry(GHCR)에 올리고 출처 증명을 생성합니다. [APP CI](../.github/workflows/app-ci.yml)는 배포 로직과 호환성을 검사합니다.

1. 발행 작업 요약에서 전체 커밋 SHA와 이미지 Digest를 대조합니다. 운영 담당자가 서버의 `approved.json`에 검토한 두 값을 등록합니다. [5분 간격 타이머 정의](../infra/app/systemd/app01-rag-deploy.timer)의 현재 활성 여부는 서버에서 확인합니다.
2. [Pull 실행기](../infra/app/pull-deploy.py)가 발행 성공, 커밋 태그, Digest, 출처 증명을 확인합니다. 임시 컨테이너에서 [DB 계약과 권한](../infra/app/verify_database.py)을 확인한 뒤 기존 이미지를 보존하고 API 컨테이너를 전환합니다.
3. 실제 이미지와 OpenAPI, 검색, 익명 질의응답, 인증 모드별 세션 동작을 확인합니다. 로그인 사용 시 익명 검색·세션의 401과 정상 로그인 후 권한에 맞는 결과를 각각 점검합니다. `/health`만으로 DB 연결을 판정할 수 없습니다.

**실패 시** 교체에 실패하면 실행기가 보존한 이미지를 복원하고 재검사합니다. 복구에 실패하면 `pending` 상태를 유지합니다. 이전 이미지가 현재 DB에서 동작하는지 전환 전에 확인하세요. 예를 들어 DB 검사 코드는 v2.2 이미지에 대해 v2.2와 v2.3 계약을 허용하고, v2.3 이미지에는 v2.3 계약만 허용합니다. 현 기준 코드의 복구 경로가 이 검사를 강제하지는 않습니다. [PR #135 · 현재 DB와 호환되지 않는 APP01 롤백 보류](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/135)는 검토 중입니다. [APP 운영 절차](../infra/app/README.md)

## PIPE01 · 문서 접수와 워커

[Pipeline CI](../.github/workflows/pipeline-ci.yml)에서 한 이미지의 두 실행 방식과 패키지 경계를 검사합니다. 팀에서 승인한 레지스트리 이미지와 Digest를 별도로 확보한 뒤 [PIPE 배포 절차](../infra/pipeline/README.md)를 따릅니다.

1. 대상 DB 스키마와 서비스 역할, 버전 관리되는 시험 버킷, 토크나이저, APP 세션 확인 경로를 점검합니다. 진행 중 작업 수와 이전 Digest를 기록합니다.
2. Compose로 접수 API를 먼저 시작합니다. `/healthz`와 인증·DB·객체 저장소 접근을 확인하고 승인된 시점에 `worker` 프로필을 별도로 시작합니다.
3. 시험 문서 한 건으로 접수 응답 202, 작업 상태, 서버 전송 이벤트(SSE), 큐 처리, 원본 버전, 게시 및 APP 검색을 대조합니다. 재시도 시 중복 게시가 없는지도 확인합니다.

**실패 시** 신규 워커의 작업 선점을 중지하고 실행 중이던 작업과 게시 결과를 대조합니다. 큐와 DB 양쪽에서 호환되는 이전 이미지로 복귀합니다. 이미 게시된 데이터와 원본 객체의 복구는 별도로 판단합니다.

## WEB01 · 화면과 Nginx

[WEB CI](../.github/workflows/web-ci.yml)에 수동 발행 작업이 정의돼 있지만 기준 [기본 브랜치 목록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/tree/64b8ccca1f28134c898e95d8be38f4a360652da8/.github/workflows)에는 `web-ci.yml`이 없습니다. 일반 병합으로 WEB 이미지가 발행되지는 않습니다. [PR #134 · 보호된 dev의 WEB·PIPE 이미지 자동 발행과 증명](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/134)은 미병합 상태입니다.

1. 화면이 사용하는 APP API와 인증 경로, 필요한 PIPE 접수 경로를 먼저 확인합니다. 활성 가상 호스트와 링크, 기존 Compose 설정·이미지, 시연 경로 및 인증서 폐기 목록(CRL) 설정을 보존합니다.
2. 승인된 이미지가 확보되면 후보를 루프백에 먼저 올립니다. 공식 호스트 이름으로 `/healthz`, `/readyz`, `/ui`와 내부 인증서 신뢰를 확인합니다.
3. `nginx -t` 통과 후 승인된 경로를 전환합니다. 실제 브라우저에서 HTTPS, 로그인, 검색, 답변의 인용과 원문, 로그아웃을 확인합니다. PIPE 변경이 포함되면 접수와 상태 조회도 시험합니다.

**실패 시** 전환 전이면 후보만 중지하거나 이전 이미지로 복귀합니다. 전환 후라면 기존 Nginx 경로부터 복원하고 설정 검사와 재적용 후 기존 응답을 확인합니다. 그 다음 후보를 정리합니다. [WEB 상세 절차](../infra/web/README.md) · [프록시 설정](../infra/reverse-proxy/README.md)

## MON01 · 관측과 경보

[Monitoring CI](../.github/workflows/monitoring-ci.yml)는 설정을 검사합니다. [기본 브랜치의 Monitoring CD](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/64b8ccca1f28134c898e95d8be38f4a360652da8/.github/workflows/monitoring-cd.yml)는 수동 요청 후 GitHub에서 설정을 검사하고 `main`일 때만 `mon01-cd` 자체 호스팅 러너가 서버 작업을 수행합니다.

- **최초 설치**는 Prometheus, Alertmanager, Blackbox Exporter, Grafana 4개만 활성화한 구성을 기대합니다. 기존 `site.json`이 있으면 중단합니다. 기존 설치에서 이 파일을 삭제해 검사를 통과시키지 않습니다.
- **기존 설치 갱신**은 [MON 운영 절차](../infra/monitoring/README.md)에 따라 기존 사이트 설정·데이터 볼륨과 이전 런타임을 보존합니다. 대상 수집 상태 `up`, 실제 프로브 결과 `probe_success`, 경보 해제까지 확인합니다.
- **복구**할 때는 앞선 런타임과 필요한 Grafana 설정을 복원하고 정상 수집이 이어지는지 확인합니다.

## DC01과 FW01 · 기반 서비스

| 대상 | 변경 전 | 적용 확인 | 실패 시 |
| --- | --- | --- | --- |
| DC01 | 디렉터리·DNS·인증서 변경 범위와 이전 값, 복구 수단 기록 | 호출 서버에서 이름 해석과 인증서 이름·신뢰 체인 확인. AD 연동 범위는 실제 인증과 그룹 매핑까지 시험 | 변경한 레코드·인증서·설정을 승인된 이전 상태로 복원하고 호출 지점에서 재검사 |
| FW01 | 설정 백업, 관리 콘솔 및 변경 대상 통신 목록 확인 | 허용해야 하는 서비스가 연결되고 제한 대상이 거부되며 관리 연결이 유지되는지 확인 | 독립 관리 경로로 이전 설정 복원 후 영향받은 서비스 재검사 |

두 서버에는 전용 GitHub 배포 작업이 없습니다. 승인된 담당자가 관리 절차를 따릅니다. [DNS](../infra/dns/README.md) · [인증서](../infra/pki/README.md) · [서버 경계](../docs/server-boundaries.md) · [장애 복구 정책](../docs/cicd/recovery.md)
