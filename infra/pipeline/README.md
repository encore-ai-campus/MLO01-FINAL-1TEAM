# PIPE01 독립 실행 후보

이 설정은 최신 dev에 기존 적재·워커 브랜치를 합친 격리 후보에서 검토합니다. 런타임은 `rag_pipeline.main:app`과 `python -m rag_pipeline.worker`이며 같은 PIPE 이미지에서 별도 프로세스로 실행합니다. 원본은 버전 관리가 활성화된 기존 S3 호환 버킷, 작업 계약은 PostgreSQL 접수·큐·결과 테이블입니다. API는 접수와 폴링 및 SSE를 담당하고 워커가 파일 읽기, 전처리, 청킹, 임베딩과 게시를 담당합니다.

## 격리 실행

```sh
pip install -r requirements.txt
pytest -q tests/unit/test_ingestion.py tests/unit/test_reconcile.py tests/unit/test_package_boundary.py tests/unit/test_pipeline_auth.py
docker build -f infra/pipeline/Dockerfile -t upmutok-pipe:review .
docker compose --env-file RELEASE_ENV -f infra/pipeline/compose.yml --profile worker config --quiet
```

릴리스 설정 파일에는 `PIPE_IMAGE`, `PIPE_TOKENIZER_FILE`, `PIPE_RUNTIME_ENV`를 지정합니다. 운영 후보에서 `PIPE_IMAGE` 값은 검토한 레지스트리 이미지의 Digest입니다. PIPE 전용 런타임 환경 파일은 저장소 밖에서 관리합니다. 기존 팀의 `.env.example`에 있는 `DATABASE_URL`, `ACTIVE_PACKS`, `RAW_BUCKET`, `S3_ENDPOINT_URL`, 임베딩 설정과 버킷 접근용 자격 증명을 시험 환경에 맞춰 사용합니다. 토크나이저는 고정된 해시와 일치해야 합니다.

먼저 일회용 v2.2 DB와 버전 관리가 켜진 시험 버킷을 준비합니다. `RAG_TEST_DATABASE_URL`과 `RAG_INIT_SQL`에 해당 시험 인스턴스와 승인된 DDL을 지정하여 `pytest -q tests/integration/test_pipeline_*.py`로 접수·재시도·게시를 검증합니다. 시험은 임시 DB를 생성하고 삭제하므로 테스트 전용 PostgreSQL 관리자만 사용합니다.

v2.3에서는 정규화한 접수 경고를 저장하고 진행·완료 조회와 SSE에도 같은 배열을 반환합니다. v2.2에서는 최초 202 응답에만 경고를 반환합니다. 저장 열이 없으므로 이후 조회와 SSE는 빈 배열을 반환하며, v2.3으로 전환한 뒤에도 기존 v2.2 접수 기록의 배열은 비어 있습니다.

## 승인 후 pull 배포

1. 릴리스 설정에 `PIPE_AUTH_APP_ORIGIN=https://app01.ad.officemanlab.com:8443`, `PIPE_AUTH_PUBLIC_ORIGIN`(공식 브라우저 HTTPS), `PIPE_AUTH_CA_HOST_FILE=/usr/local/share/ca-certificates/officemanlab-internal-root-ca.crt`를 지정합니다. PIPE01 호스트와 intake 컨테이너에서 내부 DNS가 이 이름을 해석해야 합니다. APP01 내부 TLS는 PIPE01 출발지에 `GET /api/v1/auth/me`만 허용합니다. APP01에 LOCAL을 활성화한 뒤 익명 세션 조회가 401을 반환하는지 확인합니다. 루프백 intake의 `/healthz`와 DB·버킷을 확인합니다. 승인된 동일 출처 인입 경로는 브라우저 세션 Cookie와 Origin을 보존해야 합니다. PIPE는 APP이 판정한 활성 관리자·부서 관리자만 허용하며, APP 연결·응답이 실패하면 쓰기를 차단합니다.

승인된 전환 창에 [PIPE01 내부 TLS](../reverse-proxy/pipe01-internal-tls.conf.example)의 DNS SAN, 포트, 인증서와 개인키 경로를 렌더링합니다. PIPE 호스트 방화벽에서 내부 TLS 포트를 WEB01에만 허용하고 intake의 8021은 루프백에 유지합니다. PIPE01에서 `nginx -t`와 내부 TLS를 검증한 뒤 [WEB01 접수 경로](../reverse-proxy/web01-pipe-intake.conf.example)를 WEB01의 `/etc/nginx/snippets/upmutok-pipe/web01-pipe-intake.conf`에 설치합니다. WEB01에서 `nginx -t`를 통과하면 승인된 절차에 따라 반영합니다. 양쪽 프록시의 버퍼링과 캐시를 끈 상태에서 동일 출처 로그인, 접수 202, 상태 조회와 첫 SSE 이벤트를 확인합니다. WEB01에서 해당 스니펫을 비활성화하고 Nginx 설정을 검증·반영하면 공식 도메인의 접수 경로를 되돌릴 수 있습니다.
2. 작업 큐·버킷 범위와 이전 Digest를 기록합니다. 합의된 CI 증빙 또는 승인된 레지스트리 산출물의 Digest를 대상으로 Compose `pull`, `up -d --no-build --wait intake`를 수행합니다. 승인된 상태에서만 `--profile worker up -d --no-build worker`로 워커를 시작합니다.
3. 시험 문서 한 건의 202 응답, 작업 상태와 SSE, DB 작업 큐·결과 및 버킷 버전, 재시도 및 중복 억제, 게시 후 APP 조회를 확인합니다. `/healthz`는 intake 프로세스 상태입니다. 워커 지연은 승인된 큐 조회의 대기·진행·실패 건수와 최근 성공 시각으로 별도 확인합니다.
4. 실패하면 먼저 신규 worker를 중지합니다. 이미 실행 중이던 작업 및 처리 결과를 확인한 다음 이전 이미지가 현재 스키마와 호환될 때에만 이전 Digest를 적용합니다. 게시된 데이터의 복구는 DB·버킷 담당자 승인 절차에 따릅니다.
