# DB 스키마 v2.1

팀 개발 DB의 이후 변경은 [Database CI/CD](db-cicd.md)의 버전별 SQL 절차를 따른다.

관련 작업은 [기획 이슈 #67](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/67)과 [전환 이슈 #74](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/74)에서 추적한다.

## 원본과 배포용 파일

| 파일 | SHA-256 |
| --- | --- |
| 최신 전달 원본 init_v2.1.sql | `90f0f42c7eb6697fd61e4607e41866629e02ad1c99c1645cafda4030fbae0f9` |
| 이전 전달 원본 init_v2.1.sql | `246f9828945b0c8da742631ec63fd708d4eb01079a9134b218cc587cd650cd0a` |
| db/init.sql | `79ec7365a34dace6795692218517ac00ac67d45baca29f273c4fa89268db45ac` |
| db/legacy/init-v1.12.sql | `661b0b2f8af5c9c05eab0ebe5311dea02a5b2dda78f7ccf690a46064fd10e1f1` |

배포용 SQL은 15차 공식 회신 기준 DDL과 서버 초기화에 필요한 기본 데이터를 보존한다. 시연 계정 14개, 해당 감사 로그 시드 및 계정 관련 주석을 제거하고 LF로 정규화했다. 기존 v1.12 파일은 복구 비교와 APP CI의 기존 이미지 검증에 사용한다. 운영 백업은 별도 보안 경로에 보관한다.

2026-12-01 최신 전달 원본과 배포용 SQL을 줄 단위로 대조했다. 차이는 `user_account`의 시연 계정 14행, `auth_audit_log`의 시연 이력 2행 및 주변 설명·공백이다. 저장소에는 배포용 SQL과 해시만 기록한다. 시연 계정이 필요한 경우 승인된 별도 시연 DB에서 담당자가 비공개 입력으로 자격증명을 생성하고 애플리케이션의 승인된 해시·가입 절차를 사용한다.

`document.doc_type=benchmark_reference`는 문서 유형을, `document.knowledge_pack=benchmark`는 검색 팩을, `document_ingest_queue.source_type=benchmark`는 적재 출처를 나타낸다. builder는 별도 큐 출처이며 원문 헤더에서 문서 유형을 결정한다. 회신이 규정한 감사 액션은 원본 DDL의 varchar 형식에서 강제되지 않으므로 스키마 적용과 같은 트랜잭션에서 서비스용 트리거를 설치한다.

## 서비스 권한

| 계정 | 신규 스키마 권한 |
| --- | --- |
| `rag_app` | API 데이터 조회, 사용자·문서 일부 열 변경, 감사 및 피드백 작성. 큐 읽기 전용. 사용자 비밀번호 필드는 조회에서 제외한다. |
| `rag_pipeline` | 문서, 버전, 청크, 관계 및 큐의 적재와 지정된 갱신. 시작 시 입력 검증에 필요한 부서 코드·활성 상태만 조회한다. 부서 소유자 변경 금지. 감사 로그는 정합성 점검용 조회 및 `doc_upload` 작성만 허용한다. |
| `rag_batch` | 관리 대상 테이블 및 파티션의 조회와 PostgreSQL 17 `MAINTAIN`. 아카이빙 완료 증거와 삭제 범위가 승인되기 전까지 행 삭제 및 파티션 분리 권한을 부여하지 않는다. |
| `rag_admin`, `rag_monitor` | 기존 역할 속성, 멤버십 및 운영 DB 권한 유지. 신규 DB의 실제 접근은 전환 전 별도로 확인한다. |

서비스 롤에 관리자 속성, 소유권, 다른 역할과의 멤버십을 허용하지 않는다. 새 데이터베이스의 CONNECT와 TEMP, 관리 대상 테이블의 권한, public 스키마의 CREATE를 PUBLIC에서 제거한다. 기존 역할 다섯 개에 새 DB 연결을 명시적으로 허용한다. 감사 로그는 애플리케이션의 역할별 액션을 강제하며, 파티션 직접 쓰기는 허용하지 않는다. 로그인·승인 필드의 쓰기 주체와 배치의 WORM 보관 증명 및 삭제 범위는 통합 전 확정해야 한다.

## DB01 읽기 전용 점검과 격리 리허설

DB01의 배포 경로는 `/opt/database`, 컨테이너는 `rag-postgres`다. 관리자 권한이 허용되면 원본과 대상 DB를 분리한 상태로 진행한다.

DB 컨테이너의 기본 구성은 `compose.yml`, `init-extensions.sql`, `pg_hba.conf.template`에서 관리한다. `.env.example`을 참고해 실제 설정과 인증정보는 서버의 보호된 로컬 파일에 보관한다. 방화벽, HBA, TLS, 컨테이너 볼륨 또는 계정 설정 변경은 이번 전환 작업에 포함하지 않는다.

1. 신뢰된 Linux 체크아웃에서 `sudo bash infra/database/deploy-schema.sh --check`로 버전, 확장, HBA 파싱 상태, 접속 수, 기존 테이블 개수와 역할 정보를 확인한다. 서비스 연결을 강제로 끊지 않는다.
2. 별도 승인 아래 기존 `rag_dev`의 읽기 전용 일관 스냅샷을 `pg_dump -Fc`로 생성한다. 운영 역할 속성·멤버십·ACL과 확장 버전은 비밀번호를 제외하여 별도 기록한다. 개인 경로에서 `sha256sum`과 `sha256sum -c`를 실행한다.
3. 동일 이미지와 preload 설정의 격리 클러스터에서 새 복구 DB를 만든다. TimescaleDB 설치 후 `timescaledb_pre_restore()` → `pg_restore --exit-on-error` → `timescaledb_post_restore()` 순으로 복구한다. 구조, 행 수, 주요 데이터 해시와 ACL을 원본 스냅샷과 비교한다. 장애 시에도 복구 상태를 종료한다.
4. 별도 격리 데이터베이스 `rag_v21_<식별자>`를 빈 상태로 준비하고 기존 관리자 정책에 따라 검증용 역할을 구성한다. `sudo bash infra/database/deploy-schema.sh --check rag_v21_<식별자>`와 `--apply rag_v21_<식별자>`를 실행한다. 스크립트는 그 DB의 백업과 체크섬을 보존하고 복원 시험 후 DDL, 권한, 검증 SQL을 한 트랜잭션에 적용한다. `rag_dev` 대상 적용은 차단한다.
5. Database CI는 합성 v1.12 데이터로 체크섬, 복구, 기존 테이블 8개 이관, 롤백, 서비스 역할 허용·거부를 리허설한다. 이관 시험의 분류표는 합성 문서에만 적용한다. 운영 데이터는 ACL 분류, 계정 이관, 과거 감사 액션 보존, 피드백 참조, 온톨로지·부서 시드 충돌, 누락·중복을 별도로 검증한다.

`profile-v1.12-restore.sql`은 격리 복구 DB `rag_legacy_restore`의 읽기 전용 점검용이다. 이전 대상 행 수와 문서 ACL, 과거 감사 액션, 그래프 데이터, 끊어진 참조의 건수만 출력한다. 이 결과를 바탕으로 데이터 담당자가 실제 변환 규칙을 검토한다.

매핑 승인과 격리 이관 뒤에는 `reconcile-v1.12-shadow.sql`로 원본과 대상의 키 및 값을 비교한다. 이 쿼리는 `rag_v21_*`와 로컬 격리 복구본으로 연결된 `legacy_fixture` 외부 테이블만 허용한다. 결과는 누락과 불일치 건수이며, 의도적으로 바뀐 부서·온톨로지 시드도 검토 목록에 남는다. 이 검증과 별도로 A급 분류 승인 및 신규 필드 매핑을 확인한다.

DB01에서 기존 백업을 격리 복구하려면 신뢰된 체크아웃에서 `sudo bash infra/database/restore-v1.12-backup.sh /opt/database/v21-source-backup.<식별자>`를 실행한다. 원본 컨테이너를 읽기 전용으로 확인하고, 백업과 이미지가 일치할 때 네트워크가 없는 임시 컨테이너에서 복구한다. 운영 권한과 소유권은 별도 검증 대상으로 남으며, 복구 결과는 백업 디렉터리 안에 저장한다.

시드 전용 리허설은 위 명령 끝에 `--verify-seeds`를 붙인다. 한 번의 관리자 인증으로 실제 `rag_dev`의 역할 속성과 유효 권한을 읽기 전용으로 기록하고, 복구 컨테이너에 v2.1 섀도 DB와 검증용 역할을 만든다. 같은 실행에서 v2.1 DDL 체크섬, 신규 DB 정책, 복구본 시드와 연결 쌍을 검증한다. 실제 역할의 자격증명으로 로그인하거나 운영 계정·권한을 변경하지 않는다.

## 전환과 복구

### DB01 복구 결과와 시드 전용 경로

DB01 운영자가 완료한 격리 복구에서 백업 SHA-256과 이미지 digest가 일치했고 참조 오류는 0건이었다. 복구본에는 부서 10개, 온톨로지 개념 12개가 있었으며 12개 모두 문서 연결 ID를 보유했다. 사용자·문서·버전·청크·감사·피드백은 모두 0건이었다. 이 기록은 복구 시점의 증빙이며 운영 역할 소유권이나 접근 권한을 입증하지 않는다.

최종 스냅샷도 시드 전용인 경우, 별도 빈 DB에 승인된 v2.1 초기화 SQL을 적용한다. 과거 부서·온톨로지 행 전체를 덮어쓰지 않고, 복구본과 부서 식별자·권한 속성·개념 소관 및 계층·문서 연결 쌍을 비교한다. 통상적인 운영 데이터 이관, A급 문서 재분류 및 과거 감사 이벤트 변환은 최종 스냅샷에서도 해당 데이터가 0건일 때 생략한다.

1. 최종 스냅샷에서 프로파일을 다시 생성한다. 시드 밖의 업무 행, 사용자 추가 또는 예상하지 않은 시드 키가 발견되면 시드 전용 경로를 중단한다.
2. 로컬 격리 PostgreSQL 인스턴스에 `rag_legacy_restore`와 초기화된 `rag_v21_*`를 준비한다. 섀도 DB에 관리자 자격으로 `psql -X -v ON_ERROR_STOP=1 -d rag_v21_<식별자> -f infra/database/verify-v1.12-seed-transition.sql`을 실행한다. 비교용 외부 테이블은 트랜잭션이 끝날 때 정리된다.
3. 기대 결과는 부서 10개, 온톨로지 개념 13개, 저장소 기준 연결 쌍 23개다. 급여 `CON-HR-002`의 기존 `IT-HR-007` 연결만 HR 전용 B급 하위 개념 `CON-HR-002B`로 이동한다. 나머지 연결은 같은 개념에 남는다. `related_doc_ids`는 향후 적재할 문서의 ID이고, 문서가 0건이므로 실재 문서 FK인 `source_doc_id`에 복사하지 않는다. 운영 복구본에서 연결 쌍이 다르면 자동 수정 없이 원인을 확인한다.
4. 기존 계정 권한은 변경 없이 보존한다. 새 DB에서 후보 앱을 `rag_app`·`rag_pipeline`으로 각각 기동해 읽기와 적재·감사의 허용·거부를 확인하고, 모니터링과 관리자 접근을 별도로 검증한다.

### 승인 후 서비스 전환

기존 APP01 이미지는 v1.12 복수형 테이블을 사용한다. 새 DB로 연결을 바꾸기 전에 백엔드 PR의 병합 순서와 신규 이미지의 권한별 통합 테스트를 확인한다. 종속 스택은 #55 → #58 → #60 → #62 → #64 → #66 → #68 → #70 → #72 순으로 검토한다. 호환되는 백엔드와 v2.1 스키마의 후보를 같은 CI에서 확인한다.

저장소의 v2.1 초기화 파일 병합은 운영 전환과 별개다. APP CI와 v1.12 소비자는 `db/legacy/init-v1.12.sql`을 사용한다. 신규 백엔드 개발은 Database CI가 사용하는 v2.1 격리 실행 구성으로 시작할 수 있다. 팀용 DB01 개발 DB는 기존 서비스 연결과 분리해 준비한다.

### DB01 팀 개발 DB 준비

팀원 PC의 pgAdmin 직접 조회는 [팀 개발 DB 읽기 전용 접속 운영 가이드](teamdev-readonly.md)를 참고한다. 승인된 클라이언트의 개별 주소, 자격증명은 비공개 운영 기록에서 관리한다. 개발 DB 초기화 및 서비스 배포와는 별도의 관리자 승인 작업이다.

검토한 커밋을 DB01의 보호된 작업 경로에 배치한 후 `sudo bash infra/database/prepare-v2.1-development.sh --check`를 한 번 실행한다. 운영 DB의 업무 테이블 전체 건수, 역할 속성과 유효 권한, HBA와 현재 연결을 읽기 전용으로 확인한다. 운영 백업을 다시 복원할 필요 없이 기존 섀도 리허설 결과를 재사용할 수 있다.

신규 DB 생성이 승인되고 기존 HBA가 대상 DB와 계정에 대한 승인된 접속을 수용하는 경우에만 `sudo bash infra/database/prepare-v2.1-development.sh --create-dev rag_v21_teamdev`를 실행한다. 이 모드는 같은 읽기 전용 조사를 먼저 실행하고 신규 DB의 공개 접속 권한을 닫은 상태에서 검토된 배포 스크립트로 초기화한다. SQL 검증에 실패한 신규 DB는 접속을 비활성화하여 조사용으로 보존한다. 초기화는 소스 백업의 데이터 복사를 수행하지 않는다.

현재 저장소 HBA 템플릿은 `rag_dev`에만 APP01·PIPE01 접속을 허용한다. 활성 정책이 같으면 새 DB의 별도 접속 정책 승인이 필요하다. 승인 전까지는 Database CI의 격리 PostgreSQL이나 팀원의 로컬 격리 환경을 사용한다. APP01·PIPE01의 기존 환경에 값을 덮어쓰기 전에 후보 프로세스에서 실제 로그인, 검색·적재 및 최소 권한을 검증한다. 개발 DB를 중지할 때는 후보 클라이언트를 정상 종료한 후 관리자에게 해당 DB의 신규 접속 차단을 요청한다.

운영 Docker 호스트와 분리된 개발 환경에서는 아래 명령으로 승인 대기 없이 v2.1을 초기화할 수 있다. 로컬 루프백 `54329`는 테스트 전용이다. 작업 중인 컨테이너가 이미 있는 환경에서는 별도 Docker 환경을 사용한다.

```bash
bash infra/database/tests/start-fixture.sh
docker exec -i --user postgres rag-postgres psql -Xw -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
CREATE ROLE rag_app LOGIN;
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE DATABASE rag_v21_local_dev TEMPLATE template0;
SQL
{
  printf 'BEGIN;\n'
  sed '/^BEGIN;$/d; /^COMMIT;$/d' db/init.sql
  cat infra/database/schema-v2.1-roles.sql infra/database/schema-v2.1-verify.sql
  printf '\nCOMMIT;\n'
} | docker exec -i --user postgres rag-postgres psql -Xw -v ON_ERROR_STOP=1 -U postgres -d rag_v21_local_dev
```

로컬 애플리케이션으로 접속할 때는 격리 컨테이너의 `psql`에서 `\\password rag_app` 또는 `\\password rag_pipeline`으로 로컬 전용 자격증명을 생성한다. 운영 계정의 자격증명을 복사하지 않는다.

승인 후 전환 시점에는 작성 클라이언트를 정상적으로 멈추고 최종 스냅샷과 증분 이관 결과를 검증한다. 기존 DB와 이전 이미지 digest를 보존한 채 검증된 새 DB와 이미지의 연결 설정을 전환한다. 승인된 API, 적재 및 모니터링 검증을 통과한 뒤 쓰기를 재개한다.

1. 승인된 유지보수 창에서 APP01 타이머를 중지하고 배포 작업이 종료됐는지 확인한다. 운영 DB, 기존 APP 이미지 ID·digest·롤백 태그, root 전용 기존 `.env`와 승인 파일의 사본을 각 서버의 보호 경로에 보관한다. PIPE01의 작업 입력을 정상적으로 멈춘 뒤 최종 스냅샷과 시드 전용 검사를 수행한다.
2. 서비스 교체 전에 후보 이미지의 커밋·digest·attestation을 검증한다. 격리하거나 게시 포트가 없는 일회용 컨테이너에서 `RAG_DB_CONTRACT=v2.1`, `RAG_DB_NAME=rag_v21_<식별자>`, 후보 DB의 `DATABASE_URL`을 사용해 `infra/app/verify_database.py`를 실행한다. 후보 이미지·연결 설정은 기존 운영값과 분리한다. 실제 `rag_app`·`rag_pipeline` 인증 및 DB 유효 권한, 검색, 적재·감사, Exporter 연결을 확인한 뒤 전환한다.
3. 기존 APP01의 롤백은 이미지만 복구한다. DB 주소를 바꾸는 전환에 실패하면 작업 입력을 계속 막고, 기존 `.env`와 이미지 승인 파일을 먼저 복원한 다음 [APP01 롤백](../app/README.md#rollback-and-history)으로 이전 이미지를 복구한다. PIPE01과 Exporter의 DB 대상도 승인 전 기록으로 되돌린 다음 각각 확인한다.
4. 새 DB에서 이미 쓰기가 발생했다면 재개 전에 해당 변경분을 별도로 보존하고 재처리 또는 역이관 범위를 승인받는다. 커밋 결과가 불명확하면 쓰기를 멈춘 채 DB 상태를 읽기 전용으로 확인하고 백업과 단계별 로그를 보존한다.

### DB01 LOCAL — rag-v2.4.5

A `rag-v2.4.3` 12건 이후 호환 서비스 전환을 확인하고 B `rag-v2.4.4` 16건까지 적용한다.
LOCAL 발행의 직접 선행 조건은 B의 서명된 DEPLOYED 영수증과 일치하는 이력이다.
`20261223_03`은 비워 둔다. `rag-v2.4.5.json`에는 `20261223_04_local_auth.sql` 한 건만 포함한다.
`rag-v2.4.5.prepare.sql`은 정식 실행기의 검토된 트랜잭션 안에서만 사용한다.
격리 시험은 `tests/rehearse-versioned.sh`에서 B 이후 백업을 복원해 LOCAL 적용과
감사 권한, 세션 회수, 이력 17건을 확인한다. 실제 계정 공급과 인증 활성화는 별도 승인 대상이다.
