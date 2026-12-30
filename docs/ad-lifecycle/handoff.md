# 로그인 모듈 및 하이브리드 연동 계약

이 문서는 기존 LOCAL 릴리스와 독립적으로 검토하는 AD 후보 계약이다. 로그인 화면, API 핸들러, 공통 AuthContext 및 문서 권한 코드를 수정하지 않았다.

## 기준과 차이

| 항목 | LOCAL | AD |
|---|---|---|
| 설치 | AD가 없는 회사의 기존 설정 | 사내 디렉터리를 쓰는 회사의 전용 설정 |
| 사용자 입력 | 기존 identifier와 password | 같은 입력. 서버가 확정한 도메인으로 UPN 구성 |
| 인증 | 기존 암호 검증 경로 | 인증서 검증, 사용자 식별 및 해당 사용자 Bind |
| 사용자 연결 | 기존 내부 user_id | 회사와 AD objectGUID를 내부 user_id에 유일하게 연결 |
| 접근 승인 | 기존 상태·세션·문서 권한 | DB 승인·유효기간·활성·처리 완료·최초 변경까지 확인한 뒤 같은 권한 판정 |
| 장애 | 기존 LOCAL 오류 경로 | AD 의존성이 실패하면 신규 로그인 중단. LOCAL 재시도 금지 |
| 비밀번호 | 현행 LOCAL 정책 | 만료·잠금은 AD 정책을 따른다. 업무톡에 AD 개인 비밀번호를 보관하지 않는다 |

하나의 설치 회사에 서버 설정 하나만 적용한다. 표시값 LOCAL과 AD를 내부 값 `local` 또는 `ad`로 변환한다. 미설정·복수 모드·알 수 없는 값은 배포 전 검증에서 거부한다. 브라우저·요청 본문·사용자 속성으로 모드를 결정하지 않는다. 현재 LOCAL 설치에는 후보 설정 파일과 AD 의존성을 추가하지 않는다.

## 코드와 계약 대조

- [GitHub PR #201 — feat(web): WEB01·WEB02 공통 LOCAL 로그인 및 그룹웨어 세션 연동](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/201)의 [화면 계약](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/d3b79259ad07a4cc1d3c20a3bba507cbeca3712c/apps/ui/static/login/local-auth.js)은 `POST /api/v1/auth/login`에 `{identifier, password}`를 보내고 `authenticated=true` 뒤 `GET /api/v1/auth/me`를 확인한다. 입력에 @를 허용하지 않는다. 현재 화면은 ID 64자와 암호 UTF-8 72바이트 제한을 둔다. AD ID의 20자 상한은 서버에서 추가 검증한다. 기존 AD 암호가 더 긴 경우 절단하지 않는다. AD 전용 입력 정책은 로그인 담당자가 별도 검토한다.
- [GitHub PR #200 — feat(db): LOCAL 인증 단독 릴리스 후보와 복원·로그인 감사 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/200)의 [세션 SQL](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/8e298f5107cd65f6fb38bf591cfa851a9510bc7b/infra/database/migrations/v2.1/20261223_04_local_auth.sql)은 사용자 UUID FK, 현재 세션 유일성, 비활성 상태로 변경하거나 암호 해시·인증 공급자가 바뀌면 세션을 폐기하는 트리거를 포함한다. 부서·직급·역할 단독 변경, AD 내부 잠금·암호 변경은 이 트리거만으로 감지할 수 없다. 인사 효력 적용 시 세션 폐기 또는 버전 대조가 필요하다. 해당 SQL이 운영 DB에 적용됐다는 전제는 두지 않는다.
- [공통 AuthContext](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/6787c137c18cff159688267ad6de5dba003b16ed/apps/rag_shared/auth_context.py)는 DB의 `user_id`, `dept_code`, `extra_depts`, `role`, `status`, `active_pack`, `snapshot_at`을 사용한다. 화면의 employee/dept_manager/admin은 내부의 EMPLOYEE/DEPT_MANAGER/ADMIN에 대응한다. NEW_HIRE는 현행 화면 허용 목록에 없다. 화면이나 LDAP에서 전달받은 역할을 신뢰하지 않는다. 앱 세션의 발급·검사·로그아웃은 기존 모듈이 계속 담당한다.

## AD 로그인 후보

1. 서버가 설치 회사와 공급자를 확정한다. 요청 속도 제한을 적용한 뒤 회사와 정규화 ID에 대응하는 내부 사용자 한 명을 찾는다. 빈 암호를 거부한다.
2. 도메인 컨트롤러의 이름·체인·폐기 상태를 검증한다. 조회 전용 계정으로 지정 범위의 사용자와 GUID를 대조한다. 이름·이메일·동일 ID만으로 새로 연결하지 않는다.
3. 분리한 TLS 연결에서 해당 사용자의 AD 인증을 수행한다. 서비스 계정 Bind 성공을 개인 인증으로 취급하지 않는다. 장애 시 다른 공급자로 전환하거나 개인 암호로 자동 재시도하지 않는다.
4. 인증 결과와 함께 DB의 현재 승인, 활성, 효력일, 퇴직·차단, 계정 연결, 처리 완료와 최초 변경을 다시 확인한다. 세션을 만들기 직전에 동일 사용자의 최신 인사 버전과 폐기 상태를 같은 트랜잭션에서 대조한다. 판정 도중 퇴직했으면 거부한다.
5. 통과한 경우에만 기존 세션과 `AuthContext`를 사용한다. 기존 문서 ACL과 팩 조건을 적용한다. 그룹 멤버십은 DB가 승인한 결과의 검증에만 사용한다.

| 상황 | 외부 계약 후보 | 내부 처리 |
|---|---|---|
| 전체 통과 | 200 및 authenticated=true, 이어서 /me 200 | 서버 세션, 내부 UUID, 역할·표시 이름. 기존 쿠키 규격 보존 |
| 암호 오류, 미등록, 잠금, 만료 | 401 공통 인증 실패 | 사유는 접근 제한된 분류 코드만 기록. 도메인 잠금 정책 존중, 자동 재시도 금지 |
| 미승인·비활성·기간 외·연결 불일치 | 403, 일반 기능 진입 불가 | 세션 발급 금지. 본인 확인 전에는 사용자 존재 여부를 공개하지 않는다 |
| 최초 변경 필요 | 검증된 사용자에게만 제한 절차 후보, 일반 세션은 403 | `change_only`. 실제 AD가 암호 변경 전 Bind를 거부하면 성공으로 간주하지 않는다. 승인된 별도 변경 경로 필요 |
| 속도 제한 | 429와 Retry-After | 기존 제한 사용 |
| VPN·DNS·CA·CRL·TLS·AD 불가 | 503, 재시도 안내 | 사용자 암호 오류 횟수로 집계하지 않는다. 인증서 검증 우회 금지 |
| 폐기·만료 세션 | /me 401. 로그아웃은 기존 204 또는 401 유지 | 기존 세션 무효화. 유효하지 않은 세션에서 권한 부여 금지 |

`lab_access.evaluate`는 인증 관측값에서 접근 결과만 계산한다. 실제 HTTP 응답, 사용자 Bind, `/me`, 세션 쿠키, 속도 제한과 암호 변경 화면은 구현하지 않는다. API 담당자가 별도 후보 패치에서 검증할 경계다.

## AWS APP과 사내 AD

| 의존성 | IaC 작업방에 전달할 조건 | 장애 시 판정 |
|---|---|---|
| 사설망 | APP 서브넷과 사내 DNS·DC 사이 Site-to-Site VPN, 양방향 경로와 중복 CIDR 검사. 터널 장애 전환 시험 | 신규 AD 인증 503. 쓰기 결과가 불명확하면 확인 대기 |
| DNS | Route 53 Resolver 아웃바운드 엔드포인트와 사내 AD 접미사별 전달 규칙, 사내 DNS에 한해 TCP/UDP 53. 기본 외부 조회와 순환 전달 검증 | IP 고정이나 공개 DNS로 대체하지 않는다 |
| 신뢰 | 인증 API와 Worker에 공개 루트와 서명 검증한 최신 CRL을 읽기 전용으로 각각 공급. 컨테이너 재생성 후에도 FQDN과 DNS SAN, EKU, 체인, 폐기 확인 | CRL 만료·미신뢰·이름 불일치는 연결 차단. 검증한 이전 버전이 아직 유효할 때만 복구 |
| LDAP | APP에서 승인 DC로 TCP 636. GC 조회 3269와 389 StartTLS는 필요할 때만 별도 허용. 389는 TLS 성공 전 Bind 금지 | 일반 LDAP로 강등하지 않는다. GC를 사용자 변경 경로로 쓰지 않는다 |
| 시간과 가용성 | 각 노드 시계와 DNS·TLS·CRL 지연 측정. 별도 장애 영역의 두 번째 DC 및 DNS 검토 | 대체 DC의 인증서, 복제 상태와 최신 GUID를 확인한다. 응답이 유실된 쓰기 재전송 금지 |

기존 세션 정책은 승인 후 확정한다. 권고안은 DB에서 폐기와 권한 버전을 매 요청 확인하고 유효한 기존 세션을 원래 만료까지만 허용하는 방식이다. 장애 중 연장·권한 상승·재인증 필수 작업은 중단한다. DB 접근이 끊기거나 퇴직·휴직·잠금 사실을 확인하면 차단한다. AD에서만 발생한 잠금은 VPN 단절 중 즉시 확인할 수 없다. 이 위험을 허용할 수 없는 회사는 장애 중 기존 세션도 차단하는 안을 선택한다. VPN 복구 후 신뢰와 복제 상태를 확인하고 최신 승인 버전으로 대기 작업을 재개한다.

설계 참고 자료는 [AWS의 사내 DNS 전달 방식](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/resolver-forwarding-outbound-queries.html)과 [Microsoft의 LDAPS 인증서 요건](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/configure-ldap-signing-certificates)이다. Terraform·Ansible과 네트워크 정책은 이 후보에서 변경하지 않는다.
