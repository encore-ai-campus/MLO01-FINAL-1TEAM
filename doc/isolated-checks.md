# 격리 검증 결과와 재현 방법

[통합 시험](integration-tests.md) · [장애·복구](failure-recovery.md) · [고정 입력 측정](performance.md) · [현장 적용 기록](database.md)

## 어디까지 확인했나

기준 소스는 [`dev` `f3ab444`](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/f3ab444d8acce0549e8b96f6143ac9be2a21428e)와 실행 코드가 같은 문서 브랜치 `4967762`다. 아래는 04 작업 사본의 로컬 실행 결과다. GitHub Actions와 현장 배포의 근거는 [CI](ci.md)와 [배포](deployment.md)에 따로 기록한다.

| 실행 단위 | 관측 결과 | 확인 범위와 한계 |
| --- | --- | --- |
| Linux 단위·정적 보안·WEB | 2,034 통과, 2 건너뜀. 하위 검사 28 통과 | 테스트 대역과 일부 WEB↔APP 루프백. 정제 원문·기대 청크 및 고정 말뭉치가 없어 `test_chunking`과 `test_chunking_corpus`에서 각 1건 제외 |
| PostgreSQL 통합 | 203 통과, 건너뜀 0 | 실제 PostgreSQL·APP 라우트·Intake·Worker. ASGI 전송, 합성 요청자, FakeS3·가짜 임베딩·LLM. 운영 서비스별 DB 권한과 네트워크 경로는 별도 |
| 릴리스·DB·APP | 42 + 29 + 31 통과 | 격리 저널, 승인·서명 계약, 마이그레이션·이미지 전환·복원 모의 시험. 운영 서명·서버 교체 없음 |
| 별도 [AD Worker 후보 #188](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/188) `0f70b49` | 격리 단위 23 통과 | 후보의 `apps/ad_worker`와 `tests/unit/test_ad_worker.py`만 임시 디렉터리로 추출. 합성 디렉터리와 SQLite 저널. LDAP Bind·디렉터리 쓰기·실제 앱 세션은 미검증 |
| MON 규칙 | promtool 3.5.3 두 파일 모두 성공 | [일반](../infra/monitoring/tests/rules.test.yml)·[PKI](../infra/monitoring/tests/pki-rules.test.yml) 합성 시계열. 실제 알림 수신·해제 미검증 |

아래 절차로 새 클러스터에서 통합 203건과 성능 측정 3회를 재실행해 재현을 확인했다. 최초와 재실행 결과는 한 번만 집계했다.

기준 소스의 기존 시험은 **2,339건 통과**다. 하위 검사, 후보 #188, 재시도, 아래 별도 시나리오와 성능 표본은 합산하지 않았다. Windows에서 먼저 실행한 4건은 SIGALRM 미지원과 경로 구분자 차이로 실패했다. 동일 소스를 Linux에서 전체 재실행한 결과를 채택했다.

## 시험 ID별 판정

| 시험 | 이번에 실행한 구간 | 아직 확인할 구간과 이유 |
| --- | --- | --- |
| E01·E03·E07·E10 | 합성 PostgreSQL 별도 DB에서 실제 `rag_auth`·`rag_account_ops` 역할과 APP 인증 라우트를 연결했다. 익명 등록 401, 전사관리자 등록 403, 부서장 등록 201, 중복 등록 409, 승인 전 로그인 403, 부서장 승인 403, 전사관리자 승인 200, 재승인 409, 직원 로그인·조회 200, 로그아웃 204 후 조회 401. `signup`·`approve` 감사 각 1건 | 수동으로 연결한 시험 풀과 ASGI 클라이언트 사용. 실제 HTTPS·WEB·배포 설정, HR 승인·링크·최초 암호 설정은 별도 후보와 쓰기 계약 필요 |
| E02 | #188 승인·기간·상태 경계와 처리 재시도 단위 시험 | AD 지원 APP과 격리 시험 도메인 미연결 |
| E03·E09 | 임시 Edge에서 #123 `63146ef`의 `console.js`와 합성 DOM·등록 응답·Clipboard 대역으로 전체 복사 문자열, 쓰기 거부 안내, 숨김 뒤 값 제거 확인. #172 `ef4e97c`의 `ui.js`와 합성 계정으로 두 탭 BroadcastChannel 변경, A → B → A, B의 자동 복구 없음과 A의 동일 `job_id` URL 복구 확인 | 브라우저의 실제 계정 인증·클립보드 권한·폴링 종단, 기존 #119·#123 SSE 단절 복구, 뒤로가기와 계정 간 자료 격리는 통합 환경에서 재실행 |
| E04·E06·E09 | [접수 단위](../tests/unit/test_ingestion.py)의 SSE 종료·타 부서장 상태 및 이벤트 404·버전 ID 부재 차단. [Worker 통합](../tests/integration/test_pipeline_worker.py)의 접수→게시→검색, 개정·과거 판 보관, 해시 오류·원본 누락, 작업 인계. [Intake 감사](../tests/integration/test_pipeline_intake.py)에서 거부 기록 확인 | 실제 RustFS 버전 고정·복구와 검수·지정·복원은 후속 SQL·APP·Worker가 필요하다. [#172 측 접수 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172#issuecomment-7718290572)은 별도 근거이며 Worker 게시 전까지의 결과다 |
| E05·E08·E10 | [검색](../tests/integration/test_api_search.py)·[원문](../tests/integration/test_api_documents.py)·[QA](../tests/integration/test_api_qa.py)에서 요청자별 ACL, 현행·과거 판 열람, 접근 감사, 근거·인용 집합, 미승인·익명 거부와 시간 초과 처리 확인 | 합성 요청자와 모의 모델을 사용했다. 실제 계정·실모델의 응답 품질, 프록시·캐시까지의 권한 검증 필요 |

## 시험 환경 재구성

전용 Linux 작업 사본에서 Python 3.14와 [기본 의존성](../requirements.txt), [WEB 의존성](../infra/web/requirements.txt)을 한 가상환경에 설치한다. [RAG CI](../.github/workflows/rag-ci.yml)가 지정한 KURE-v3 `5b0494e8`의 `tokenizer.json`을 `EMBED_TOKENIZER_PATH`로 지정한다. 사용한 파일의 SHA-256은 `bed0c218bf2a85500014ecadb69d0f83c94b30526235f4bf2cac6d5c40bb5ced`다.

```bash
python -B -m pytest -q -p no:cacheprovider tests/unit tests/security infra/web/tests -ra
python -B -m unittest infra.release.test_release infra.release.test_publish_teamdev_v22 infra.release.test_db01 infra.release.test_db_timeline
python -B -m unittest discover -s infra/database/tests -p 'test_*.py'
python -B -m unittest discover -s infra/app/tests -p 'test_*.py'
(cd infra/monitoring && promtool test rules tests/rules.test.yml tests/pki-rules.test.yml)
```

### PostgreSQL과 통합 시험 203건

[고정된 이미지](../infra/database/compose.yml)의 PostgreSQL 17.12, vector 0.8.7, pg_textsearch 1.5.1을 사용했다. Docker 엔진을 시작하지 않고 이미지에서 확인한 바이너리를 별도 Linux 경로에 설치했다. `initdb`·`pg_ctl`·`psql`·`pg_dump`가 이 버전인지 확인한다. 관리자 권한이 없는 별도 Linux 사용자로 저장소 루트에서 실행한다.

`db/init.sql` 단독 실행 시 `user_account.login_id`가 없어 계정 준비가 중단됐다. [DB 리허설](../infra/database/tests/rehearse-versioned.sh)의 역할·소유권 준비 및 [통합 시험용 덤프 방식](../infra/rehearsal/bootstrap-v22.sh)을 조합했다. `rag_v21_teamdev`는 기존 SQL의 대상명 검사 때문에 **새 클러스터에 만든 빈 DB 이름**이다. TCP 수신을 끄고 임시 전용 소켓과 데이터 디렉터리가 일치할 때만 SQL을 실행한다. 소스에 포함된 7개 증분(`20261202_01`부터 `20261208_04`까지)을 이 사본에서만 사용했다. 현장 승인·릴리스 이력 등록은 수행하지 않는다.

아래 블록은 새 Bash 셸에서 순서대로 실행한다. `tests/integration`은 [세션 고정물](../tests/integration/conftest.py)이 별도 DB를 생성하고 끝나면 정리한다. 성능 측정도 같은 셸을 사용한다. 셸 종료 시 시험 서버가 정지하며 임시 경로 `$D`는 증빙 추출 후 폐기한다.

```bash
set -euo pipefail
unset PGHOST PGHOSTADDR PGPORT PGSERVICE PGDATABASE PGOPTIONS DATABASE_URL RAG_TEST_DATABASE_URL RAG_INIT_SQL
D=$(mktemp -d "$HOME/qa04-db17-XXXXXXXX")
mkdir "$D/socket"
export PGHOST="$D/socket" PGUSER=postgres
initdb -D "$D/data" -U postgres --locale=C.UTF-8 --auth-host=reject --auth-local=trust > "$D/init.log"
pg_ctl -D "$D/data" -l "$D/postgres.log" -o "-c listen_addresses='' -k $PGHOST -c shared_preload_libraries=pg_textsearch -c timezone=Asia/Seoul -c jit=off" -w start
trap 'pg_ctl -D "$D/data" -m fast -w stop' EXIT
test "$(psql -Xd postgres -Atqc 'show data_directory')" = "$D/data"
psql -Xq -v ON_ERROR_STOP=1 -d postgres <<'SQL'
CREATE ROLE rag_app LOGIN;
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE ROLE rag_auth LOGIN;
CREATE ROLE rag_db_migrator NOLOGIN NOINHERIT;
CREATE DATABASE rag_v21_teamdev TEMPLATE template0;
SQL
sql(){ psql -Xq -v ON_ERROR_STOP=1 -d rag_v21_teamdev "$@"; }
sql -f db/init.sql -f infra/database/schema-v2.1-roles.sql > "$D/schema.log"
sql -c "GRANT USAGE, CREATE ON SCHEMA public TO rag_db_migrator; ALTER TABLE public.document OWNER TO rag_db_migrator"
sed '/^ALTER TABLE public.auth_audit_log OWNER TO /d' infra/rehearsal/fixtures/prepare-rag-v22-owners.sql | sql
files=(infra/database/migrations/v2.1/*.sql)
[[ ${#files[@]} == 7 && ${files[6]} == */20261208_04_pipeline_intake_audit.sql ]]
for f in "${files[@]}"; do
 echo "${f##*/}"
 if [[ $f == *20261208_00* ]]; then sql -f infra/database/releases/rag-v2.4.prepare.sql; fi
 sql --single-transaction -c 'SET ROLE rag_db_migrator' -f "$f" >> "$D/schema.log"
done
pg_dump -U postgres --no-owner --inserts rag_v21_teamdev | sed '/^\\/d' > "$D/fixture.sql"
printf '\nSET search_path = public;\n' >>"$D/fixture.sql"
wc -c "$D/fixture.sql"
export QA_SOCKET="$D/socket" RAG_INIT_SQL="$D/fixture.sql"
export RAG_TEST_DATABASE_URL="postgresql://postgres@/postgres?host=$QA_SOCKET"
python -B -m pytest -q -p no:cacheprovider tests/integration -ra
```

### 인증·브라우저 재현

- E01·E03은 위 통합 DB와 별도로 빈 v2.1 DB를 만든다. [LOCAL 준비 SQL](../infra/rehearsal/fixtures/prepare-local-auth.sql)과 [인증 고정물](../infra/rehearsal/fixtures/local-auth-v22.sql)을 적용한다. `rag_account_ops` LOGIN과 `rag_account_owner` NOLOGIN을 따로 만들고 [계정 작업 후보](../infra/database/proposals/v2.2/local-account-operations.sql)를 단일 트랜잭션에서 적용한다. 두 접속 역할에 시험 DB 연결만 허용하고 HR 소속 부서장·전사관리자를 시드한다. [인증 설정](../apps/rag_api/auth/setup.py)의 두 풀을 해당 역할의 소켓에 연결한 뒤 동일한 HTTPS Origin의 독립 ASGI 클라이언트 3개로 [등록 순서](integration-tests.md)를 실행한다.
- 브라우저 재현은 오프라인 컨텍스트에서 위 두 커밋의 정적 파일을 각각 원본 그대로 로드한다. 등록 응답은 `201 pending`으로 고정하고 클립보드 쓰기 성공과 거절을 한 번씩 반환한다. 계정 전환은 탭 2에서 `upmutok.session-change`를 보내고 탭 1의 재로딩 후 새 계정 ID와 주소를 대조한다. 테스트 대역에서 직접 URL 차단을 성공 처리하지 않는다. 실제 PIPE 권한과 UI 표시를 각각 확인한다.
