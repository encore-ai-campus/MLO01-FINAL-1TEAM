# 팀 개발 DB 읽기 전용 접속 운영 가이드

## 범위

- 대상: DB01의 `rag_v21_teamdev` 전용 개발 환경.
- 공동 조회 계정: `rag_teamdev_ro`; 최대 동시 세션 12개(계정 전체 기준).
- 승인된 팀원 PC 4대의 IPv4 /32만 직접 접속 허용. 실제 주소 목록과 비밀번호는 보호된 운영 기록에서 관리하며 저장소에 기록하지 않는다.
- 기존 `rag_dev`, APP01, PIPE01 및 서비스 역할의 권한은 변경하지 않는다.
- 이 가이드는 승인된 관리자의 수동 작업 기록이다. CI/CD 또는 기존 스키마 배포에서 자동으로 실행하지 않는다.

## 개발 환경과 운영 승인 기준

2026-12-02 기준 FW01(OPNsense)은 종료 상태다. 개발 DB의 접근은 DB01의 HBA, Docker `DOCKER-USER`와 PostgreSQL ACL이 통제한다. FW01을 사용하는 최종 네트워크 경로는 별도 승인과 현장 검증이 필요하다.

| 구분 | 요구사항 |
| --- | --- |
| 현재 개발 예외 | 승인된 PC의 IPv4 /32, 지정 DB·계정, 합성 데이터 또는 검토를 마친 비식별 데이터만 허용한다. 공동 계정과 비암호화 접속은 개발 예외로 기록한다. 예외 책임자·만료일·검토 결과를 비공개 운영 기록에 남긴다. 근거가 없거나 만료되면 접근 확대와 신규 적재를 보류한다. |
| 실제 업무 데이터 적재 전 | 원본 테이블의 광범위한 조회 권한을 필요한 행·열만 제공하는 전용 뷰로 대체하고, 불필요한 직접 권한을 제거한다. 원문·청크 본문·내부 객체 URI·오류 상세·검토 페이로드가 거부되는지 검증한다. 암호화, 개인별 로그인 및 DB 접속·종료 로깅을 검증한 뒤 승인받는다. |
| 최종 운영 | 승인된 네트워크 경로와 `hostssl`, 클라이언트 `verify-full`, 개인별 로그인 및 공통 `NOLOGIN` 조회 역할을 사용한다. 감사 로그의 접근권·보존 기간과 접근 철회 책임자를 정한다. 재시작 뒤 허용·거부와 기존 서비스의 신규 연결을 검증한다. |

현재 13개 테이블 권한은 현장 구성 기록이다. 열 단위 필터가 없으므로 `document_version.raw_markdown`, `chunk.content`, `document_ingest_queue.object_uri`·`error_message`, `review_task.payload_json`도 조회 가능하다. 개발 DB에 승인되지 않은 원문·개인정보·비밀을 적재하거나 내보내지 않는다. 뷰와 실제 ACL 적용은 이 문서의 수동 작업 범위와 별도로 승인한다.

## 계정 및 권한 구성

새 역할을 생성하기 전에 기존 역할, 역할 멤버십, DB 이름, 소유권 및 유효 권한을 확인한다. 동일 역할이 이미 있으면 신규 생성 절차를 반복하지 말고 현재 권한을 검토한다. 아래 명령은 신규 구성 예시이며 기존 배포에서는 검증만 수행한다.

DB01의 Bash에서 관리자 콘솔을 연다.

```bash
sudo docker exec -it -u postgres rag-postgres \
  psql -X -v ON_ERROR_STOP=1 -d rag_v21_teamdev
```

```sql
BEGIN;
CREATE ROLE rag_teamdev_ro NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
  NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 12;
GRANT CONNECT ON DATABASE rag_v21_teamdev TO rag_teamdev_ro;
GRANT USAGE ON SCHEMA public TO rag_teamdev_ro;
ALTER ROLE rag_teamdev_ro IN DATABASE rag_v21_teamdev
  SET default_transaction_read_only = on;

GRANT SELECT ON TABLE
  public.department, public.document, public.document_version,
  public.chunk, public.knowledge_assertion, public.law_chunk,
  public.law_reference, public.ontology_concept, public.ontology_relation_type,
  public.document_ingest_queue, public.pipeline_checkpoint,
  public.data_sync_log, public.review_task
TO rag_teamdev_ro;
COMMIT;
SET password_encryption = 'scram-sha-256';
\password rag_teamdev_ro
\q
```

13개 테이블만 명시적으로 허용한다. 사용자 계정, 인증 감사 로그, 답변 피드백 및 각 파티션의 직접 조회는 허용하지 않는다. 신규 테이블에 자동 SELECT 권한을 부여하지 않는다. 읽기 전용 기본 트랜잭션은 보조 수단이며 실제 변경 제한은 객체 권한으로 강제한다. PostgreSQL의 PUBLIC 권한 및 함수 권한도 별도 검토 대상이다. DB 직접 조회는 애플리케이션의 문서별/부서별 접근 제어를 거치지 않으므로 승인된 개발 데이터로 제한한다.

## HBA와 방화벽

기존 HBA를 백업하고 승인된 각 클라이언트별로 다음 형식의 규칙을 IPv4/IPv6 전체 거부 규칙 앞에 추가한다. 아래는 실제 값이 아닌 자리표시자이며 기존 서비스 규칙을 교체하지 않는다.

```conf
host rag_v21_teamdev rag_teamdev_ro <APPROVED_CLIENT_IPV4>/32 scram-sha-256
```

```bash
sudo docker exec -u postgres rag-postgres psql -X -d postgres \
  -c "SELECT rule_number,database,user_name,address,auth_method,error FROM pg_hba_file_rules ORDER BY rule_number;"
sudo docker exec -u postgres rag-postgres psql -X -d postgres \
  -c "SELECT pg_reload_conf();"
```

DB01의 기존 `rag-db-firewall.service`는 Docker 서비스와 연동된 oneshot 서비스이며 `/usr/local/sbin/rag-db-firewall`을 실행한다. 해당 스크립트를 백업한 뒤 이미 허용된 주소를 중복 등록하지 않고 새로 승인된 주소만 기존 `add_rule` 형식으로 추가한다. 실제 목적지 주소를 포함한 환경별 설정은 서버에서 관리한다.

```bash
# 예시: 자리표시자를 승인된 IPv4로 대체한 뒤 기존 스크립트에 반영
add_rule -s <APPROVED_CLIENT_IPV4>/32 "${match[@]}" -j RETURN
```

기존 목적지 TCP 5432 및 conntrack 원래 목적지 매칭을 유지한다. 전체 DROP 규칙보다 모든 허용 규칙이 먼저 평가되는지 확인한다. 기존 스크립트는 규칙 존재 여부만 확인하므로 잘못된 순서를 자동 교정한다고 가정하지 않는다.

적용 전 `SHOW hba_file`로 현재 경로를 확인하고 PostgreSQL 데이터 볼륨이 해당 파일을 보존하는지 점검한다. `pg_hba_file_rules`에는 구문 오류가 없어야 하며 먼저 일치하는 규칙이 승인 범위와 맞아야 한다. systemd 유닛과 원본 스크립트의 위치·적용 순서·백업을 운영 기록에 남긴다. 구성 반영 뒤에는 기존 연결과 별도로 APP01·PIPE01에서 `rag_dev` 신규 연결도 확인한다.

영구 복원 확인은 승인된 격리 환경에서 Docker 재시작과 호스트 재부팅을 각각 시험한다. 초기 게시 시점부터 규칙이 적용되는지, 허용 규칙이 DROP 앞에 있는지, 승인 PC는 허용되고 미승인 PC는 차단되는지 확인한다. IPv6 리스너가 있다면 IPv6 차단도 검증한다. 복원 또는 기존 서비스 연결 검증에 실패하면 신규 허용 확대를 중지하고 승인받은 백업 정책으로 되돌린다.

```bash
sudo bash -n /usr/local/sbin/rag-db-firewall &&
sudo systemctl restart rag-db-firewall.service
sudo systemctl is-enabled rag-db-firewall.service
sudo systemctl is-active rag-db-firewall.service
sudo iptables -L DOCKER-USER -n -v --line-numbers
```

승인 범위와 암호 설정을 확인한 뒤에만 역할 로그인을 활성화한다.

```bash
sudo docker exec -u postgres rag-postgres psql -X -v ON_ERROR_STOP=1 -d postgres \
  -c "ALTER ROLE rag_teamdev_ro LOGIN;"
```

## pgAdmin 접속

| 설정 | 값 |
| --- | --- |
| Host | 관리자에게 별도 안내받은 DB01 주소 |
| Port | 5432 |
| Maintenance database | rag_v21_teamdev |
| Username | rag_teamdev_ro |
| Password | 별도 비공개 전달 |
| SSH Tunnel | 사용 안 함(승인된 개발망 직접 접속) |
| SSL mode | 현 개발 환경에서는 Disable(임시 예외) |

기본 Maintenance database인 postgres를 사용하면 HBA 정책에 의해 차단된다. 현재 DB TLS는 비활성화되어 SQL과 응답이 암호화되지 않는다. SCRAM-SHA-256은 전송 암호화를 대체하지 않는다. 운영 환경으로 확대하지 말고 TLS를 별도로 구성하여 검증한다. 공동 계정은 개인별 감사 추적을 제한하므로 향후 개별 로그인 역할을 권장한다.

## 검증 및 작업 기록

2026-12-02 기준 운영자 확인 결과:

- 24개 테이블/파티션 중 13개 SELECT 허용, 11개 차단. 검사한 INSERT/UPDATE/DELETE/TRUNCATE/TRIGGER/MAINTAIN 유효 테이블 권한은 모두 없음.
- 관리자 세션의 SET ROLE 검사에서 department 조회 성공, user_account 조회 거부, READ WRITE 트랜잭션에서 department DELETE 거부 후 ROLLBACK 확인.
- HBA 구문 오류 없음, 리로드 신호 성공, 방화벽 허용 규칙이 DROP 앞에 위치함을 확인.
- 방화벽 서비스 영구 스크립트 반영 및 서비스 활성 상태 확인. 실제 서버 재부팅 후 복원 시험은 미실시.
- 역할 LOGIN 및 CONNECTION LIMIT 12 확인.
- 승인된 PC 4대의 원격 접속 성공은 운영자/팀원 회신 기준. 각 클라이언트의 전체 SQL 검증 출력은 별도로 수집하지 않음.
- 팀원 주소 정정에 따라 이전 주소의 HBA 및 실행 중인 방화벽 규칙을 제거하고 영구 설정을 교체했다. 이전 주소의 잔존 DB 세션 0건 및 최종 승인 주소의 접속 성공을 확인했다(접속 성공은 회신 기준).
- DB 접속/종료 로그는 비활성 상태로 확인됨. 로그 정책과 TLS는 별도 개선 과제.

재검증은 승인된 PC의 pgAdmin Query Tool에서 수행한다.

```sql
SELECT current_database(), current_user, inet_client_addr(),
       current_setting('transaction_read_only');
SELECT dept_code FROM public.department LIMIT 5;
SELECT has_table_privilege(current_user, 'public.user_account', 'SELECT');
SELECT has_table_privilege(current_user, 'public.department',
                           'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,MAINTAIN');
```

마지막 두 결과는 false여야 한다. 연결 세션은 관리자 권한으로 pg_stat_activity에서 확인한다.

승인 클라이언트의 실제 로그인으로 `rag_v21_teamdev` 허용, 다른 DB 접속 거부, 금지된 행·열과 민감 테이블 조회 거부, 읽기-쓰기 트랜잭션에서도 변경 거부를 확인한다. 카탈로그 검사에는 직접 권한, `PUBLIC`·상속·`SET ROLE` 경로, 소유권, 스키마 CREATE·DB TEMP, 함수 EXECUTE를 포함한다. TLS 전환 뒤에는 인증서 검증과 비TLS 접속 거부까지 확인한다.

## 접속 철회 및 복구

접근 철회 시 해당 PC의 HBA 허용 규칙과 영구 방화벽 스크립트 항목을 제거하고, 현재 iptables에도 해당 허용 규칙을 명시적으로 삭제한다. 기존 add_rule 방식은 삭제된 정책을 자동으로 제거하지 않는다. 다른 서비스가 사용하는 IP의 공용 방화벽 허용은 유지한다. HBA 재검증 및 리로드, 규칙 순서 확인을 수행한다. 기존 세션은 즉시 종료되지 않을 수 있으므로 필요한 경우 별도 승인으로 해당 세션만 종료한다. 전체 역할을 중지할 때는 ALTER ROLE rag_teamdev_ro NOLOGIN으로 신규 로그인을 차단하고 필요한 경우 기존 세션을 별도 처리한다. 기존 운영 DB 및 서비스 계정은 수정하지 않는다.

회수 완료는 대상의 신규 접속 실패와 해당 DB·계정·출발 주소의 잔존 세션 0건을 함께 확인한 시점이다. 공유 자격증명이 회수 대상에게 전달됐으면 승인된 절차에 따라 교체하고 남은 대상에게만 재배포한다. 마지막으로 승인 클라이언트와 APP01·PIPE01의 신규 연결을 확인하고 결과를 기록한다.
