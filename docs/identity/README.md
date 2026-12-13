# 업무톡 사용자 관리 및 AD 프로비저닝 통합 설계

2026-12-13 KST · 설계 검토 초안 · 기준 [GitHub dev a3ad13b](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97)

이 문서는 기준 회사의 부서 코드, WEB 표시명, APP 계약, DB01 마스터와 AD 매핑을 연결한다. Phase 0에서 확정한 정책과 Phase 1·2의 상세 설계 및 운영 증거를 참조한다. 구현 착수와 운영 적용은 별도의 승인 범위다.

| 문서 | 검토 범위 |
| --- | --- |
| [조직 매핑](organization-mapping.md) | 실부서 9개, 전사 공통, 부서 분류, WEB 표시명, 조직·직급·직책 확인 범위 |
| [속성 매핑](attribute-mapping.md) | 현재 API·DB 필드, 인증 제공자, AD 속성 후보, 보존해야 할 키 |
| [OU와 보안 그룹](security-group-mapping.md) | 부서별 기존 시드 값, DC01 인벤토리 대조와 재사용 판정 |
| [계정 생명주기](account-lifecycle.md) | 상신·승인·생성·최초 인증, 이동·퇴직·동일인 재입사 |
| [정책 충돌](policy-conflicts.md) | DBA 공유팩, Plane 승인 정책, GitHub 구현 사이의 차이와 영향 |
| [팀 검토](team-review.md) | 담당자별 승인 질문과 확인할 검증 증거 |

## 시스템 기준선

| 대상 | 확인 결과 |
| --- | --- |
| 최신 GitHub dev | `db/init.sql`은 v2.1 계열 기준 DDL이다. 기준 DDL에 있는 필수 이메일은 v2.2 증분에서 선택으로 바뀌고, `login_id`가 필수·유일로 추가된다. v2.3 증분은 별도 단계다. v2.4 릴리스 매니페스트·실행기와 실제 증분을 구분한다. LOCAL 인증 코드와 DB 제안은 존재한다. [초기 DDL](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/db/init.sql) · [v2.2 증분](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/infra/database/migrations/v2.1/20261202_01_rag_v22.sql) · [v2.3 증분](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/infra/database/migrations/v2.1/20261203_01_rag_v23.sql) · [GitHub PR #168 — feat(db): 서명 매니페스트 기반 DB01 마이그레이션 실행기](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/168) · [GitHub PR #139 — \[Feature\] v2.4 DB 증분(20261208_00~03)과 계약 시험](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139) |
| DB01 팀 개발 대상 | 2026-12-13 20:06~20:08 KST 읽기 전용 조회. PostgreSQL 17.12, v2.2와 v2.3 성공 이력. `department`, `user_account`, `auth_audit_log` 확인. 10개 활성 부서 행과 0개 계정 행을 관찰했다. `rag_auth` 로그인 역할은 존재했고, `rag_account_ops` 및 인증·계정운영·AD 프로비저닝 전용 객체는 대상에서 확인되지 않았다. |
| DB01 기존 서비스 DB | 같은 날 별도 읽기 전용 조회. `departments`, `users`, `auth_audit_logs`, 필수 이메일, 대문자 역할·상태·인증 제공자, 고정 부서 배열 제약을 확인했다. 기본 부서 10개 코드·이름은 팀 개발 대상과 일치한다. |
| WEB과 APP 후보 | 강한솔의 HR 가입 처리 PR과 v10 통합 PR의 고정 커밋을 비교했다. 한솔의 후보는 HR 승인 UI를 제공하며 v10 통합 후보는 현행 APP 권한에 맞춘 화면을 유지한다. 조직도 트리와 HR 조직 마스터는 별도 계약이 필요하다. [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137) · [GitHub PR #172 — feat(web): v10 그룹웨어 UI와 기존 인증·적재 계약 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172) |
| DC01 | 기존 Phase 2 증거에서 도메인 RootDSE 응답과 LDAPS 서버 인증서 미구성을 확인했다. 이 조사에서 도메인 네이밍 컨텍스트 아래의 OU·보안 그룹 본문을 인증 조회할 수 있는 세션은 확보되지 않았다. 실제 DN·GUID, 범위, 재사용 및 신규 생성 판정은 미확정이다. [Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/) |

## 기존 Phase 0~2 산출물

- Phase 0의 정책 및 계정 DB 실측을 기준으로 사용한다. [Plane 업무 MLO01FINAL-113 — \[소급\] Phase 0 — 인사관리·LOCAL·AD 프로비저닝 현황 조사 및 확정 정책 기록](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-113/) · [Plane 업무 MLO01FINAL-111 — \[소급\] DB01 사용자 계정 스키마 실측 및 AD 속성 매핑 조사](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-111/)
- Phase 1 상세 테이블, 권한 정의와 격리 검증의 기준은 기존 설계 업무에 남긴다. 이 문서 세트는 조직 행과 시스템 간 필드의 대조를 제공한다. [Plane 업무 MLO01FINAL-114 — Phase 1 — 인사관리 및 LOCAL·AD 프로비저닝 DB 상세 설계 검토 및 보완](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-114/) · [Plane 업무 MLO01FINAL-116 — Phase 1 — 네이티브 PostgreSQL 격리 검증 준비](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-116/)
- Phase 2의 LDAPS 정상화와 AD 착수 결정은 각각 기존 업무를 따른다. [Plane 업무 MLO01FINAL-118 — Phase 2 — DC01 LDAPS 인증서 발급·설치 및 정상화](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-118/) · [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/)

통합 기준 업무는 [Plane 업무 MLO01FINAL-112 — 업무톡 인사관리 및 LOCAL·AD 사용자 프로비저닝 시스템 구축](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-112/)이다. 이 설계에서 **미확정**은 자료에 값이 없거나 다른 시스템의 객체를 확인할 증거가 아직 부족하다는 뜻이다.
