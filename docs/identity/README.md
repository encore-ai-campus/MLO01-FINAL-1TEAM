# 업무톡 사용자 관리 및 AD 프로비저닝 통합 설계

2026-12-14 KST · 설계 검토 초안 · 최초 조사 기준 [GitHub dev a3ad13b](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97)

이 문서는 기준 회사의 부서 코드, WEB 표시명, APP 계약, DB01 마스터와 AD 매핑을 연결한다. 12월 4일 계정·AD 조사와 회사별 인증 모드 결정, 12월 7일 사용자의 추가 정책 결정, Phase 1·2의 기존 설계 및 운영 증거를 참조한다. 확정 정책은 [속성 계약](attribute-mapping.md#확정-정책과-구현-검토-경계)에 모았다. 구현 착수와 운영 적용은 별도의 승인 범위다.

| 문서 | 검토 범위 |
| --- | --- |
| [조직 매핑](organization-mapping.md) | 실부서 9개, 전사 공통, 부서 분류, WEB 표시명, 조직·직급·직책 확인 범위 |
| [속성 매핑](attribute-mapping.md) | 현재 API·DB 필드, 인증 제공자, AD 속성 후보, 보존해야 할 키 |
| [OU와 보안 그룹](security-group-mapping.md) | 부서별 기존 시드 값, DC01 인벤토리 대조와 재사용 판정 |
| [계정 생명주기](account-lifecycle.md) | 상신·승인·생성·최초 인증, 이동·퇴직·동일인 재입사 |
| [정책 충돌](policy-conflicts.md) | DBA 공유팩, Plane 승인 정책, GitHub 구현 사이의 차이와 영향 |
| [서비스 계정과 위임](service-boundaries.md) | 12월 14일 회사 OU 전환, 조회·실행 분리, 이동 권한, 인증서 신뢰와 CRL 갱신 검토안 |
| [Phase 3 적용 전 검토](phase3-readiness.md) | 최신 개발 기준선, DB·API·화면 중복 검토, 격리 시험과 Worker 실행 조건 |
| [팀 검토](team-review.md) | 담당자별 승인 질문과 확인할 검증 증거 |

## 2026-12-14 적용 상태와 개발 기준

- 개발 기준은 [dev f3ab444](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/f3ab444d8acce0549e8b96f6143ac9be2a21428e)이다. 아래 12월 13일 실측은 당시 상태를 설명한다.
- DB01 팀 개발 DB의 **릴리스 3은 DEPLOYED**다. 기본 v2.4 네 증분(20261208_00~03)이 각각 한 번 적용됐다. [기본 매니페스트](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49118091656), [실행 승인](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49118231947), [서명 영수증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49198899434)과 [GitHub PR #139 — \[Feature\] v2.4 DB 증분(20261208_00~03)과 계약 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139#issuecomment-7685925528)의 최종 보고를 대조했다. 등록 영수증의 해시와 읽기 전용 배포 저널에서 릴리스 3 상태를 확인했다. 이 결과의 범위는 팀 개발 DB의 기본 증분이다. LOCAL 전용 함수·신청 원장이나 AD 작업 스키마는 별도 증빙이 필요하다.
- [GitHub PR #176 — fix(db): v2.4 PIPE 가드 보정 증분 20261208_04](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/176)는 dev에 병합됐다. 이번 저널 조회에서 릴리스 4의 DEPLOYED 행은 확인되지 않았다. **보호된 dev로의 병합은 릴리스 4의 DEPLOYED 증빙 확인 및 독립 승인 이후로 보류한다.**
- [회사 OU 전환 결과와 경로 검증](security-group-mapping.md#회사-ou-전환과-dn-검증)에 기존 구축과 후속 변경을 구분했다. API 컨테이너의 기본 신뢰와 전용 CA 시험 결과가 다르며 서비스 계정 인증은 승인 대기다. [인증과 업무 접근 판정](phase3-readiness.md#인증과-업무-접근-판정)을 별도로 확인한다.

## 2026-12-13 최초 조사 기준선

| 대상 | 확인 결과 |
| --- | --- |
| 최초 조사 당시 dev | `db/init.sql`은 v2.1 계열 기준 DDL이다. 기준 DDL에 있는 필수 이메일은 v2.2 증분에서 선택으로 바뀌고, `login_id`가 필수·유일로 추가된다. v2.3 증분은 별도 단계다. v2.4 릴리스 매니페스트·실행기와 실제 증분을 구분한다. LOCAL 인증 코드와 DB 제안은 존재한다. [초기 DDL](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/db/init.sql) · [v2.2 증분](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/infra/database/migrations/v2.1/20261202_01_rag_v22.sql) · [v2.3 증분](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/infra/database/migrations/v2.1/20261203_01_rag_v23.sql) · [GitHub PR #168 — feat(db): 서명 매니페스트 기반 DB01 마이그레이션 실행기](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/168) · [GitHub PR #139 — \[Feature\] v2.4 DB 증분(20261208_00~03)과 계약 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139) |
| DB01 팀 개발 대상 | 2026-12-13 20:23 KST 읽기 전용 재조회 및 20:06~20:08 KST 기준선 대조. PostgreSQL 17.12, v2.2와 v2.3 성공 이력. `department`, `user_account`, `auth_audit_log` 확인. 10개 활성 부서 행과 0개 계정 행을 관찰했다. `rag_auth` 로그인 역할은 존재했고, `rag_account_ops` 및 인증·계정운영·AD 프로비저닝 전용 객체는 대상에서 확인되지 않았다. |
| DB01 기존 서비스 DB | 같은 날 별도 읽기 전용 조회. `departments`, `users`, `auth_audit_logs`, 필수 이메일, 대문자 역할·상태·인증 제공자, 고정 부서 배열 제약을 확인했다. 기본 부서 10개 코드·이름은 팀 개발 대상과 일치한다. |
| WEB과 APP 후보 | 강한솔의 HR 가입 처리 PR과 v10 통합 PR의 고정 커밋을 비교했다. 한솔의 후보는 HR 승인 UI를 제공하며 v10 통합 후보는 현행 APP 권한에 맞춘 화면을 유지한다. 조직도 트리와 HR 조직 마스터는 별도 계약이 필요하다. [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137) · [GitHub PR #172 — feat(web): v10 그룹웨어 UI와 기존 인증·적재 계약 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172) |
| DC01 | 2026-12-13 20:35~20:43 KST에 내부 관리자 세션으로 확인했다. 도메인 범위에서 기본 OU 1개와 보안 그룹 48개를 확인했고 업무톡 전용 OU와 `AD_GRP_*` 그룹은 0개였다. 당시 최초 조사 이후 부서 OU·그룹이 생성됐다. 당시에는 회사 OU 전환 전이었다. AD 관리 센터의 내부 ADWS 조회는 성공했다. 636·3269 LDAPS 연결은 실패했고 Local Computer·NTDS 개인 인증서 저장소는 모두 비어 있었다. [DC01 조사 및 OU 설계](security-group-mapping.md) · [Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/) |

## 2026-12-13 DB 관찰과 후속 변경 경계

| 범위 | 확인 결과와 조정 사항 |
| --- | --- |
| 12월 13일 당시 DB01 적용 버전 | 20:23 KST 읽기 전용 조회에서 `20261202_01`과 `20261203_01` 성공만 확인했다. `login_id`는 필수이고 이메일은 선택이다. 이력과 물리 객체를 별도로 검증했다. |
| LOCAL 기반 계약 | `rag_auth` 로그인 역할은 존재한다. `upmutok_auth`의 `session`·`login_failure`·`failure_state`·`ip_limit`, `upmutok_accounts`, `rag_account_ops` 및 전용 소유 역할은 조사 대상에서 확인되지 않았다. 로그인 코드와 격리 픽스처의 병합만으로 실제 적용을 판정하지 않는다. [GitHub PR #100 — \[#99\] 업무톡 로그인 모듈 변경 분리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/100) · [GitHub PR #121 — \[통합 후보\] 업무톡 LOCAL 인증·문서 범위 QA·계정관리 화면 연동](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/121) |
| v2.4 기본 증분 | `20261208_00~03`의 주요 대상은 이전 청크·적재 예약 복구·보관 고정·호출 한도다. 기본 증분에서 LOCAL 전용 스키마, 비밀번호 설정 토큰, 신청 원장, `user_dept_grant` 생성은 확인되지 않았다. 12월 13일에는 `chunk_history`와 `api_rate`가 미확인이었다. 12월 14일 기본 증분 적용은 위 릴리스 3 영수증을 따른다. 공용 `public` 객체 소유권, 감사 함수 및 ACL을 LOCAL 지급과 대조한다. [GitHub PR #139 — \[Feature\] v2.4 DB 증분(20261208_00~03)과 계약 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139) · [GitHub PR #168 — feat(db): 서명 매니페스트 기반 DB01 마이그레이션 실행기](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/168) |
| 후속 LOCAL 후보의 중복 | LOCAL 기반 제안의 `register`·`pending`·`approve`를 설정 링크·HR 승인·신청 검토 후보가 순서대로 교체한다. 설정 링크가 기존 등록 함수 시그니처를 교체하므로 병행 설치는 피하고 APP 호출자와 같은 기준으로 통합한다. HR 검토 후보의 내용은 이전 설정 링크·HR 승인 제안을 포함하는 스택이다. [GitHub PR #129 — \[Feature\] 일회용 비밀번호 설정 링크 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129) · [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137) |
| 넘버링과 v2.5 통합 | 위 Draft 파일의 `20261208_01_password_setup_links.sql`, `20261208_02_hr_account_approval.sql`, `20261208_03_hr_application_review_v24.sql`은 목적이 다른 v2.4 기본 증분의 번호 `20261208_01~03`과 충돌한다. 승인된 후속본에만 고유 버전을 배정한다. v2.5 공유팩의 `must_change_password`·이용기간·`user_dept_grant`는 초기 활성화, 상태 전이, 세션 회수 및 인가 계약과 중첩된다. 별도 파일을 그대로 합치기 전에 권위 있는 경로를 하나로 선정하고 스키마·함수 시그니처·소유권·권한·회귀를 대조한다. |

## 기존 Phase 0~2 산출물

- Phase 0의 정책 및 계정 DB 실측을 기준으로 사용한다. [Plane 업무 MLO01FINAL-113 — \[소급\] Phase 0 — 인사관리·LOCAL·AD 프로비저닝 현황 조사 및 확정 정책 기록](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-113/) · [Plane 업무 MLO01FINAL-111 — \[소급\] DB01 사용자 계정 스키마 실측 및 AD 속성 매핑 조사](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-111/)
- Phase 1 상세 테이블, 권한 정의와 격리 검증의 기준은 기존 설계 업무에 남긴다. 이 문서 세트는 조직 행과 시스템 간 필드의 대조를 제공한다. [Plane 업무 MLO01FINAL-114 — Phase 1 — 인사관리 및 LOCAL·AD 프로비저닝 DB 상세 설계 검토 및 보완](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-114/) · [Plane 업무 MLO01FINAL-116 — Phase 1 — 네이티브 PostgreSQL 격리 검증 준비](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-116/)
- Phase 2의 LDAPS 정상화와 AD 착수 결정은 각각 기존 업무를 따른다. [Plane 업무 MLO01FINAL-118 — Phase 2 — DC01 LDAPS 인증서 발급·설치 및 정상화](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-118/) · [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/)

통합 기준 업무는 [Plane 업무 MLO01FINAL-112 — 업무톡 인사관리 및 LOCAL·AD 사용자 프로비저닝 시스템 구축](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-112/)이다. 이 설계에서 **미확정**은 자료에 값이 없거나 다른 시스템의 객체를 확인할 증거가 아직 부족하다는 뜻이다.
