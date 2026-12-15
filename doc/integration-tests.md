# 전체 서비스 통합 시험

[실행 결과와 재현 방법](isolated-checks.md) · [장애·복구](failure-recovery.md) · [DB 이력](database.md) · [서버 전환](deployment.md)

보호 `dev` `f3ab444`를 기준으로 한다. 아래 **10개 모두 목표 환경 종단 미검증**이다. 실제 PostgreSQL과 서비스 코드를 연결한 구간, 외부 서비스를 대체한 구간, 후보 브랜치에서만 확인한 구간은 [실행 결과](isolated-checks.md)에 구분했다. [김남동 리뷰](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/164#pullrequestreview-6326328515)와 [강한솔 리뷰](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/164#pullrequestreview-6329630934)의 확인 항목은 E03·E04·E06·E09에 반영했다.

## 실행 전 준비

1. 운영망과 분리된 시험망을 준비한다. WEB→APP, WEB→PIPE Intake, Worker→PostgreSQL 17·버전 관리 RustFS, 모델과 모니터링 대상이 모두 시험 전용인지 확인한다. AD는 별도 시험 도메인과 CA를 쓴다. 후보별 소스 SHA, 이미지 Digest, DB 이력·역할, 기능 플래그, 신뢰 체인과 OpenAPI를 저장한다. 기능을 제공하지 않는 버전이면 그 지점에서 중단하고 미검증으로 남긴다.
2. 합성 사용자로 FIN 직원, HR 직원, FIN·HR 각각의 부서장 A·B, HR 겸직 부서장, 전사관리자, 비활성·미승인 사용자 및 비회원을 준비한다. A·B에게 상대 부서 권한이나 관리자 예외를 주지 않는다. 각자 프로필을 분리하고 E09에서만 한 프로필을 공유한다.
3. [검색 표본](../tests/fixtures/retrieval_docs.json)의 공개·전 직원·FIN·HR 자료를 사용한다. 새 문서 `IT-FIN-830`은 FIN 제한, 본문은 ‘소모품 구매 비용은 구매일로부터 10영업일 안에 정산한다.’로 둔다. 개정판은 7영업일로 바꾼다. 매 반복 전 합성 DB와 버킷을 같은 초기 상태로 돌린다.
4. E01–E03으로 세션·역할을 확인한 뒤 E04에서 얻은 문서·판·작업 ID를 E05·E06·E08·E09에서 재사용한다. E07·E10은 별도 쓰기 대상에서 수행한다. 각 단계마다 시각, 사용자 별칭, 경로·결과 코드, 추적 ID, 판·객체 ID와 해시, 전후 행 수, 감사 동작을 대조한다. 쿠키·암호·원문·일회용 링크는 증빙에 저장하지 않는다.

## E01 LOCAL 로그인·로그아웃

- **선행** · `AUTH_MODE=local`, TLS, 시험용 인증 DB와 활성·비활성 계정. [인증 시험](../tests/unit/test_login.py)과 [LOCAL 스모크](../infra/rehearsal/local-smoke.py)를 사용한다.
- **실행** · 같은 출처에서 `POST /api/v1/auth/login` → `GET /api/v1/auth/me` → `POST /api/v1/auth/logout` → `GET /api/v1/auth/me`를 호출한다. 정상 순서는 200 → 200 → 204 → 401이다. 응답 역할과 쿠키의 Secure·HttpOnly·SameSite, 종료된 세션의 재사용 거부를 확인한다.
- **부정·합격** · 비밀번호 오류, 비활성, 만료 계정을 각각 한 번 시험한다. 유효 세션 생성 0건, 오류 응답에 비밀값 노출 0건이고 성공·종료가 감사 정책에 맞아야 한다.

## E02 AD 인증과 업무톡 접근

- **선행** · [기준 APP](../apps/rag_api/auth/setup.py)은 disabled와 local만 허용한다. [#188](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/188)의 격리 Worker, [#173](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/173)의 설계와 별도로 AD 인증 어댑터, 시험 DC·LDAPS, SRV·TLS, 계정 GUID·승인·그룹 매핑이 연결된 후보가 필요하다.
- **실행** · 허용 그룹의 활성 계정으로 로그인하고 앱의 사용자·부서와 E08 결과를 대조한다. 같은 디렉터리에서 비할당, 비활성, 최초 변경 미완료, 승인 만료 사용자로 반복한다. 인증 실패는 F06에서 분리한다.
- **합격** · 디렉터리 인증에 성공해도 앱 승인 조건을 하나라도 충족하지 못하면 허용 세션·보호 자료가 없어야 한다. 허용 계정은 매핑한 역할만 얻어야 한다.

## E03 계정 신청·승인·등록

| 경로와 선행 조건 | 정상 실행 | 부정 시험과 합격 기준 |
| --- | --- | --- |
| 기존 LOCAL · 계정 쓰기가 허용된 시험 APP과 전용 DB 역할 | 부서장이 `POST /api/v1/auth/applications`로 등록(201) → 전사관리자가 대기 목록 조회 → `POST /api/v1/auth/applications/{user_id}/approve`로 직원 승인 → 최초 발급 암호로 로그인 | 승인 전 로그인 403, 부서장의 직접 승인 403, 같은 등록·승인 반복 409. 목록에 초기 암호가 없고 계정 1건과 `signup`·`approve` 감사 각 1건. [기존 계정 스모크](../infra/rehearsal/accounts-smoke.py) |
| [#123](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/123) 초기 자격증명 화면 · 합성 등록 응답, 격리 클립보드 | 등록 직후 전체 복사 → 아이디와 초기 비밀번호 두 줄이 표시값과 일치 → 숨기기 | 쓰기 거부 시 성공 표시 없이 수동 복사 안내, 버튼 복구. 숨기기·페이지 이탈 뒤에는 두 값과 상태 문구가 비고 패널이 닫혀야 한다. 숨긴 뒤 재복사·다시 표시 금지. 증빙은 일치 여부만 보관 |
| [#129](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129)·[#137](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137) HR 후보 · 대응 APP·DB 함수·전달 경로 | 신청 → 주부서 HR 부서장이 보완 요청 후 직원·신입 범위로 승인 → 설정 대기 → 24시간 일회용 링크로 본인이 최초 암호 설정 → 활성·로그인 확인. 전사관리자 경로도 별도 실행 | HR 겸직·타 부서장 승인과 상위 역할 부여 차단. 보완·거절·설정 전 로그인 거부. 만료·재발급 전 링크·소비한 링크 재사용 거부. 설정·활성화 1회, 감사 대조. #172의 기존 기능 보존 시험과 분리 |

## E04 등록·적재·검수·게시

**선행** · Intake와 Worker는 승인한 같은 이미지로 맞춘다. [DB 전환 순서](deployment.md)를 확인한다. 검수 요청·승인까지 시험하려면 `20261209_01` 성공 이력과 [#145](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/145) 문서 관리·[#147](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/147) 승인 API를 제공하는 APP, 처리 Worker가 필요하다. 지정 검수자 시험에는 `20261210_01`과 [#161](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/161)의 정책·권한·대응 이미지도 필요하다. 기본 v2.4와 가드만으로 검수 기능을 판정하지 않는다.

1. A로 검수가 필요한 FIN 원본을 `POST /admin/v1/ingestion/uploads`에 접수한다. 202와 `job_id`, `status_url`, `events_url`을 기록한다. 원본 바이트의 SHA-256을 버킷의 해당 VersionId로 다시 읽은 값과 접수 기록에 대조한다.
2. 아래 세 경로를 독립 실행한다. 진행 중 연결을 한 번 끊고 같은 작업으로 복구한다. 재업로드와 두 번째 작업 생성은 허용하지 않는다.
3. 검수 대기 중 일반 직원의 검색·원문·QA에서 새 판이 노출되지 않는지 확인한다. 반려용 별도 문서를 먼저 거절한다. 승인용 판에 `POST /admin/v1/documents/{doc_id}/versions/{version_id}/approve`를 요청한다. 지정 모드에서는 미지정 주체의 승인 거부도 확인한다.
4. Worker 결과, 활성 판 1개, 같은 판의 검색·인용과 감사 기록을 확인한다. 무권한 접수, 반복 승인, 누락된 객체 버전이나 해시 불일치에서 잘못된 게시 0건이어야 한다. [Intake](../tests/integration/test_pipeline_intake.py) · [Worker](../tests/integration/test_pipeline_worker.py) · [PIPE 스모크](../infra/rehearsal/pipe-smoke.py)

| 관측 위치 | 갱신과 복구 판정 |
| --- | --- |
| PIPE 직접 | `GET {events_url}`의 `text/event-stream`과 `event: status`를 확인한다. 단절 후 `GET {status_url}`의 ID·상태와 다시 연결한 이벤트를 대조한다. 종료·세션 만료도 확인한다. |
| [#119](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/119)·[#123](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/123) 기존 화면 | 각 후보에서 SSE 수신과 단절·재진입 시 해당 계정의 작업 표시를 따로 확인한다. PIPE API만 통과한 경우 브라우저 이벤트 처리는 미검증이다. |
| [#172](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172) WEB | [상태 카드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/ef4e97c9d2094f4ca415e9c6290b142fe599a223/apps/ui/templates/partials/upload_job.html)의 2초 간격 `GET /ui/documents/jobs/{job_id}` 폴링을 확인한다. 재진입 시 같은 ID로 재조회하고 카드가 종료되면 폴링을 끝낸다. 검수 대기 표시와 최종 게시 확인은 분리한다. |

## E05 검색·원문·RAG 응답

- **선행** · E04 게시 판, 인덱스, 고정 질문과 기대 근거를 준비한다. 모의 모델과 실모델은 실행 ID를 분리한다.
- **실행** · FIN 계정으로 `POST /api/v1/search/documents`에서 ‘소모품 정산’ 검색 → `GET /api/v1/documents/{doc_id}` → `POST /api/v1/qa/answers`에 ‘소모품 구매 비용의 정산 기한은?’ 질의. 현행 판 ID, 조항 및 인용을 대조한다.
- **부정·합격** · HR 계정과 무근거 질문으로 반복한다. 제한 문서의 본문·인용 노출 0건, 근거 부족과 모델 시간 초과를 구분한다. 실모델의 답은 승인 판의 기한과 일치해야 한다. [검색](../tests/integration/test_api_search.py) · [원문·감사](../tests/integration/test_api_documents.py) · [QA](../tests/integration/test_api_qa.py)

## E06 개정·복원·보관

- **선행** · [#172 최신 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172#issuecomment-7718290572)의 `WEB_DOCUMENT_REVISION_ENABLED` 기본값은 false다. [#145](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/145) APP의 `GET /admin/v1/documents/{doc_id}`가 필요하다. [#147 복원 API](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/147)와 대응 Worker, `20261209_02` 적용 이력, 청크 이관 결과 및 버전 관리되는 보관 버킷을 함께 확인한다.
- **실행** · 기본 비활성에서 개정 진입·제출 차단을 확인한다. 준비된 시험 후보에서 진입·제출 시마다 상세와 ACL을 재검사한다. 최초 판 게시 → 7영업일로 개정·승인 → 과거 판·청크 보관 VersionId·SHA-256 확인 → 되돌리기 작업 및 Worker 완료 확인 → 내림·되살리기와 결과 조회 → E05 재실행. 매 단계의 현행 포인터, 원본 및 보관 해시, 이력·감사를 기록한다.
- **부정·합격** · 동시·반복 복원, 타 부서, 누락·불일치 보관 버전을 서로 다른 복제본에서 시험한다. 오류 시 기존 포인터·ACL 보존, 중복 결과 0건. 정상 복원 후 현행 판 1개와 검색·인용·기한 일치. 내린 동안 일반 열람 0건.

## E07 관리자 기능

전사관리자·부서장·일반 사용자로 같은 대기 건의 목록, 상세, 허용된 승인·반려를 대조한다. 계정은 E03, 문서는 E04의 선행 조건을 따른다. 권한 없는 사용자는 메뉴와 직접 API 모두에서 변경할 수 없어야 한다. 성공은 행 1건과 승인자·대상·시각·결과, 거부는 쓰기 0건과 계약상 거부 감사로 판정한다. [WEB 역할 시험](../infra/web/tests/test_ui.py)

## E08 부서별 문서 ACL

[기대 열람표](../tests/integration/test_api_search.py)를 고정한다. 비회원은 공개만, FIN·HR 직원은 공개·전 직원과 자기 부서만, 겸직자는 지정한 추가 부서만 확인한다. 관리자는 해당 등급의 실제 권한표를 따른다. 같은 검색어로 E05를 반복하고 과거 판도 연다. 현행 문서와 과거 판 양쪽에서 허용된 자료만 열려야 한다. 비공개 본문·스니펫·인용·캐시 유출 0건, 공개 가능 안내와 숨김 거부를 구분한다. [ACL](../tests/unit/test_acl.py)

## E09 계정 전환과 세션 격리

1. E04의 A·B가 같은 브라우저를 쓴다. A로 탭 1에서 초안과 진행 중 작업 J를 만들고 새로고침한다. 같은 계정에서 J가 재조회되고 접수가 늘지 않아야 한다.
2. 탭 2에서 A 로그아웃 → B 로그인. 탭 1의 세션 변경·새로고침과 뒤로가기를 확인한다. A의 최근 기록·초안·작업·인계 데이터가 보이지 않아야 한다. B의 새 작업 K를 따로 만든다.
3. B에서 A의 `/ui/documents/new?job_id=J`, `/ui/documents/jobs/J`와 PIPE 상태·이벤트 URL을 직접 연다. A의 자료 노출 없이 거부해야 한다. 타 부서장에 대한 PIPE 기대값은 404다. 모든 작업 조회가 허용된 전사관리자를 B로 쓰지 않는다.
4. 같은 탭에서 다시 A로 로그인한다. A → B → A 이후 J만 복구하고 종료 상태에서 자동 조회를 멈춘다. 다른 프로필에서도 K가 섞이지 않아야 한다. [#172](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172)의 폴링과 기존 SSE는 E04에 따라 각각 기록한다.

## E10 비인가 API 직접 호출

[WEB·APP HTTP 계약](../infra/web/tests/test_app_contract.py)과 [PIPE 인증](../tests/unit/test_pipeline_auth.py)에서 정상 요청을 하나씩 고정한다. E03 승인, E04 접수·조회, E05 QA를 정상 계정으로 확인한 뒤 시험 세션 없음·만료·권한 부족·쓰기 Origin 불일치를 한 번에 한 조건씩 바꾼다. 익명 QA는 401, 미승인 QA는 403, 다른 부서장 작업은 404처럼 **경로별 계약값**을 대조한다. 공개 검색의 허용 범위도 확인한다. 오류 본문·로그에 보호 데이터가 없고 비인가 변경 0건이어야 한다.

## 기록과 종료

시험별로 `실행 ID / KST / 환경·SHA·Digest / DB 증분 / 실제 구성·대역 / 기대·관측 / 감사·무결성 / 결과·미검증 사유 / 근거`를 한 행에 남긴다. 정상·부정·복구가 전부 일치할 때만 해당 환경의 합격으로 기록한다. 권한 누출, 중복 게시, 이력 불일치 시 즉시 중지하고 [복구 절차](failure-recovery.md)에 따라 격리한다.
