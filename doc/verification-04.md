# 04 추가 검증 · LOCAL 최초 설정과 실저장소

2026-12-15 KST · [#164의 통합 시험표](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/7cebc3deaedb6ffe71f9299b0d937094832dd99f/doc/integration-tests.md)에 이어서 실행할 항목이다. [기존 2,339건 통과·말뭉치 2건 제외](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/7cebc3deaedb6ffe71f9299b0d937094832dd99f/doc/isolated-checks.md)와 [기존 합성 성능](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/7cebc3deaedb6ffe71f9299b0d937094832dd99f/doc/performance.md)은 그대로 보존한다. 아래 결과는 추가 표본이다.

[DB 승인 장애와 복구](db01-approval-incident.md) · [열린 PR별 판단](release-review-04.md)

## E01·E03·E09 추가 시험표

기존 전사관리자 승인 경로와 [#129 설정 링크](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129)·[#137 HR 승인](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137)을 쓰는 후보를 각각 빈 LOCAL 시험 DB에서 실행한다. 합성 부서장·다른 부서장·HR·관리자·신청자와 서로 쿠키를 공유하지 않는 클라이언트 두 개를 사용한다. 로그인 가능 여부와 업무 API 접근 여부를 각각 기록한다.

| ID · 선행 조건 | 정상 동작과 부정 시험 | 합격 기준 | 이번 확인 |
| --- | --- | --- | --- |
| E03-L1 · 신규 신청 | 부서장이 등록 후 관리자 또는 권한 있는 HR이 승인한다. 다른 부서장 및 비인가 역할의 승인도 시도한다. | 대상 외 승인 0건. 새 경로는 평문 초기 암호 미발급, 등록 시 해시 없음, 승인 후 설정 대기 | 후보의 등록·권한·대기 확인 |
| E01-L2 · 승인 후 설정 전 | 별도 세션에서 로그인, 내 정보, 검색·등록·게시 요청을 보낸다. 공개 검색은 PUBLIC 결과만 허용하고 보호된 QA·계정 기능은 거부한다. | 업무 세션 없음. 보호 API 401/403, 상태 변화·문서 노출 없음 | 기존판 **실패**. 후보 로그인·내 정보·QA·계정 등록 401. 공개/부서 검색은 별도 ACL 시험. 게시 경로 미검증 |
| E03-L3 · 유효 링크 A | 확인 후 시험 DB에서 만료시각을 과거로 옮긴다. 만료 확인, 완료 요청, 임의 값 요청을 구분한다. | 유효 응답만 설정 가능. 만료·무효 값으로 계정 변경 0건, 응답 저장 금지 | 확인 시 valid·expired·invalid 및 no-store. 만료 토큰으로 DB 완료를 시도해 expired와 해시 미변경 확인 |
| E03-L4 · 재발급 | A → B → C로 재발급한다. 일반 중복 발급과 다른 부서의 발급, A·B로 완료를 시도한다. | 중복·권한 밖 발급 거절, 이전 두 링크 revoked, C만 유효 | 후보 통과 |
| E01-L5 · C로 최초 설정 | 두 요청으로 C를 동시에 제출한다. 완료 뒤 C를 다시 확인하고 링크 토큰, 이전 임시 암호와 새 암호로 각각 로그인한다. | completed 1건·used 1건, 감사 완료 1건. 자동 로그인 없이 새 암호만 허용 | 동시 처리·재확인·토큰 및 승인 대기 시 임시 암호 로그인 거부·새 암호 로그인 확인. 기존 활성 계정 이관은 미검증 |
| E09-L6 · 두 세션 | 새 암호로 첫 로그인 후 두 번째 세션에서 같은 계정으로 로그인한다. 첫 세션을 재조회하고 두 번째도 로그아웃한다. | 이전 쿠키로 내 정보 열람 불가. 로그아웃 후 두 번째 세션도 401 | 후보 통과. 실제 브라우저 탭의 화면·뒤로 가기는 별도 |
| E03-L7 · 합성 표식 | 감사 상세와 APP 로그, 응답·URL, WEB·프록시·모니터링 기록을 각각 대조한다. | 토큰·암호·해시·쿠키 원문 0건. 허용된 한 번의 전달 화면 외 재노출 없음 | 후보 감사 상세 5행과 수집한 Python 로그에서 세 토큰·임시 암호·새 암호·암호 해시 미검출. 전체 수집 경로 및 쿠키는 미검증 |

**기존판 재현** · `ad4c426`의 APP과 [LOCAL 계정 SQL](../infra/database/proposals/v2.2/local-account-operations.sql)을 연결했다. 승인 전 로그인 403, 승인 후 최초 설정 없이 로그인과 내 정보 200이었다. 로그아웃 후 같은 초기 자격으로 병렬 로그인 2건이 모두 200이었고 직후 내 정보는 200·401 각 한 건이었다. 세션 한 개만 남아도 초기 암호 재사용을 막지 못한다.

**02 정식 후보** · [#193 `08efa8c`](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/193)의 Git 아카이브에서 로그인·WEB·프록시 54건(하위 검사 60건 별도)과 [검색 ACL 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/08efa8c43c999400b8ab3002f2633f17f2ce21da/tests/integration/test_api_search.py) 16건을 통과했다. 검색 시험은 실제 PostgreSQL과 시험 사용자·임베딩 대역을 사용했다. [설정 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/08efa8c43c999400b8ab3002f2633f17f2ce21da/tests/integration/test_password_setup.py)을 바탕으로 04가 별도 시험을 구성했다. 전용 Unix 소켓, LOCAL 필수 설정, bcrypt 5.1.0, 승인 대기 계정의 합성 임시 해시, 승인·완료 동시 요청, 이전 링크와 초기 자격 재사용, 두 세션 교체, 감사·로그 검사를 포함했다. 병렬 승인도 1건만 처리됐고 임시 해시는 승인 시 제거됐다.

**DB 경계** · [#137의 제안 SQL 세 건](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/tree/9e2088d17fdca7b53aae2993da8938e6e34f7147/infra/database/proposals/v2.3)을 기존 LOCAL 비품에만 추가했다. 제안 번호가 v2.4와 겹치므로 운영에 재생하지 않는다. [#192의 미번호 인증 DB 후보](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/192)와 #193을 함께 배포한 시험은 미수행이다. 운영 쓰기는 기본 비활성이다. 기존 활성 사용자는 발급 근거와 UUID에 따른 별도 재설정·세션 폐기를 검증해야 한다. AD는 이 범위 밖이다.

## E04·E05·F05 실측

- **실제 구성** · Linux WSL2, i5-1340P, 논리 CPU 16개, 메모리 약 15.4 GiB. `ad4c426`과 서비스 코드가 같은 `7cebc3d`, Python 3.14, PostgreSQL 17.12 전용 Unix 소켓, [RustFS 1.0.7](https://github.com/rustfs/rustfs/releases/tag/1.0.7) 루프백, 버전 관리 버킷을 사용했다. [기존 Worker 시험](../tests/integration/test_pipeline_worker.py)의 ASGI 접수와 DB 풀을 재사용했다. 인증은 시험 요청자 대역이다.
- **모델** · [multilingual-e5-large](https://huggingface.co/Xenova/multilingual-e5-large/tree/00fc3aeb3dbb95842de2ac1961d33c6319acf57b) 양자화 ONNX, ONNX Runtime 1.32 CPU 4스레드, query·passage 접두사와 마스크 평균·L2 정규화 1,024차원. [Qwen2.5 0.5B Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/tree/9217f5db79a29953eb74d5343926648285ec7e67) Q4_K_M, llama.cpp b13304 로컬 서버, 4스레드·문맥 4,096·슬롯 1·온도 0·최대 출력 192토큰. 외부 추론 호출은 없다. 서비스 배포 모델과 품질 동등성은 미확인이다.
- **범위** · 검색 DB는 기존 합성 계정·문서와 새 FIN 문서로 구성했다. 기존 fixture의 벡터는 대역이다. 이번에 넣은 여섯 문서와 질의는 실제 임베딩으로 처리했다. QA는 APP의 구조화 출력 클라이언트를 통해 로컬 모델을 호출했다. 벡터 전체를 다시 생성한 품질 평가나 운영망 부하 시험은 아니다.

### 재현 순서와 무결성

1. [격리용 DB 준비 절차](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/7cebc3deaedb6ffe71f9299b0d937094832dd99f/doc/isolated-checks.md)를 따라 빈 클러스터에 `20261208_04`까지 로드한다. 로컬 전용 저장 경로·임시 자격으로 RustFS를 시작한다. `raw` 버킷의 Versioning 상태가 Enabled가 아니면 중단한다.
2. 첫 회 `IT-FIN-880~885`, 두 번째 `IT-FIN-890~895`로 각각 새 시험 DB를 사용한다. `test_pipeline_worker.doc` 기본값에 제목 “시연 소모품 정산 안내”, 본문 `## 제1조 (정산)\n소모품 구매 비용은 구매일로부터 10영업일 안에 정산한다.\n`을 넣는다. UTF-8 334바이트다. `POST /admin/v1/ingestion/uploads`에 new로 접수해 202, Worker 1건, 같은 작업 GET의 published와 PIPE 직접 SSE 최종 데이터 일치를 확인한다.
3. `pipeline_job_result`에서 `intake_id`로 `document_intake`를, `version_id`로 `document_version`을 연결한다. `object_version_id`가 비어 있지 않고 RustFS HEAD의 VersionId와 같은지, `file_hash`가 입력 SHA-256과 같은지 확인한다. DB의 `raw_markdown`은 머리말을 다시 작성하므로 구분선 뒤 본문을 비교했다. DB 문자열 전체를 원본 바이트로 간주하지 않는다.
4. **격리 버킷에서만** 같은 키에 `second`를 쓴다. 두 VersionId가 다르고 기본 GET은 새 값을, 이전 VersionId를 지정한 GET은 원본 전체 바이트를 돌려줘야 한다. 두 회 모두 6/6 일치했다. 예를 들어 2회차 첫 문서의 버전 접두사는 `e3b7f723` → `b7fe1e5a`, 원본 해시 접두사는 `a25abbc21430`이었다. 실제 DB 복원이나 게시 버전 전환은 수행하지 않았다.
5. FIN 사용자로 `/api/v1/search/documents`에 “소모품 정산”과 limit 30을 보낸다. 매회 새 문서 6건 포함과 HR 시험 문서 2건 제외를 확인한다. `/api/v1/qa/answers`에는 “소모품 구매 비용은 구매일로부터 몇 영업일 안에 정산하나요?”를 입력한다. 정답에는 **10영업일**이 필요하다.

### 측정값과 판정

각 회에 동시성 1, 구간마다 최초 1회 제외, 단조 시계로 측정했다. 표의 지연은 가까운 상위 순위 p50 / p95(ms)이며 처리량은 표본 수를 구간 시간 합으로 나눈 값이다. 적재 구간은 POST 직전부터 최초 게시 상태 GET 반환까지다. SSE와 덮어쓰기 검사는 이 시간에서 제외했다.

| 구간 | 회당 표본 | 1회차 지연 · 초당 처리량 | 2회차 지연 · 초당 처리량 | 기능 판정 |
| --- | ---: | ---: | ---: | --- |
| PIPE 적재 | 5 | 83.26 / 87.09 · 12.03 | 93.22 / 100.72 · 10.95 | 두 회 모두 게시·버전 대조 성공 |
| APP 검색 | 10 | 33.12 / 35.71 · 30.60 | 31.08 / 36.44 · 31.47 | 20/20 조건 충족 |
| APP QA | 3 | 3,212.83 / 3,387.30 · 0.307 | 3,899.26 / 4,231.68 · 0.277 | **정답 불합격**. answered와 근거를 반환했지만 “답변 단락 또는 문장”을 출력했다. 2회차 전문 대조 0/3 |
| 현재 판 단건 조회 | 100 | 미측정 | 0.14 / 0.28 · 처리량 미집계 | 2회차 `document.doc_id`로 `current_version_id` 확인. p99 0.39 ms |

2회차 적재 전부터 QA 종료까지의 프로세스별 CPU 누적 시간 차와 네 시점 중 최대 RSS, 쓰기 바이트 차를 기록했다. 준비 요청·무결성 검사를 포함한다. Python은 12.05초·1,527,624 KiB·8,192 B, RustFS는 0.36초·182,488 KiB·262,144 B, 로컬 LLM은 62.62초·696,316 KiB·4,096 B였다. PostgreSQL DB 크기는 221,184 B 늘었다. 다중 스레드 CPU 시간은 경과 시간을 넘을 수 있다. DB 전체 프로세스 I/O와 장치 포화도는 별도로 측정해야 한다. 소표본이며 운영 SLO로 사용하지 않는다.

**F05 추가 시험** · 별도 루프백 포트에 서버가 없는 상태에서 적재해 503을 확인했다. 해당 문서·작업·접수 행은 모두 0건이었다. 빈 RustFS 프로세스 기동부터 버킷 생성·버전 관리 활성화·동일 문서 재접수 202·게시 1판까지 363.59 ms였다(1회, 임베딩 대역). 기존 볼륨 복원, 장애 중 진행 작업 인계나 운영 RTO는 미검증이다.

## STORE01을 추가한다면

현재 7대 WEB01·APP01·PIPE01·DB01·MON01·DC01·FW01을 기준으로 한다. STORE01은 **전용 객체 저장소 분리 검토안**이다. 현장 배치, 신규 서버 발주·구축, DNS 및 방화벽 변경은 확정되지 않았다.

| 관점 | 기존 경계 | 전용 서버를 둘 때 추가 확인 |
| --- | --- | --- |
| 네트워크 | WEB을 통한 접수, PIPE와 원천 버킷 간 접근 | PIPE Intake·Worker에서 전용 S3 엔드포인트까지의 내부 DNS, TLS 이름·신뢰, FW 최소 허용, 서비스별 읽기·쓰기 권한을 시험한다. 브라우저 직통과 관리 포트 노출을 막고 MON 수집 경로는 분리한다. |
| 데이터 | Intake가 저장한 URI·VersionId·해시를 DB에 기록하고 Worker가 지정 판을 읽는다. | 이관 전후 객체·버전·삭제 표식 목록과 DB 참조 전수를 대조한다. 복사로 VersionId가 달라지면 전환을 중단하고 매핑 및 복구 절차를 별도 승인받는다. 네트워크 지연과 중복 재시도를 측정한다. |
| 백업 | DB 덤프만으로 원본 객체를 복구할 수 없다. | 같은 기준시각의 DB 백업과 객체 버전 목록·해시, 암호화 키 복구 수단, 보존 정책을 묶는다. 별도 환경에서 과거 판 지정 GET과 새 적재까지 확인한다. 버전 관리만으로 백업을 대체할 수 없다. |
| 장애·복귀 | 접수 실패·Worker 재시도와 DB 실패를 나누어 진단한다. | 저장소 단절·용량 고갈·인증서 오류와 DB 정상 상태를 조합해 F05를 반복한다. MON에서 오류율·지연·잔여 용량·대기열을 대조한다. 쓰기를 멈추고 유일한 원본과 마지막 정상 시점을 확정한 뒤 참조 일치·중복 게시 0건을 확인해 재개한다. 전환 후 새 쓰기가 있으면 단순 주소 원복을 보류한다. |
