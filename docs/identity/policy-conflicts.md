# 정책 충돌과 변경 영향

비교 기준은 2026-12-08 DBA 팀 공유팩의 회신서 22차·23차와 v2.5 ERD, Plane의 확정 정책, 최신 dev 및 확인한 Draft PR이다. 공유팩은 팀 보관 사본에서 대조했다. 아래 차이에서 선택이 필요한 결정은 팀 검토를 기다린다.

## 1. 승인 이전 실제 계정 생성

- **DBA 공유팩 23차 §1.** 소속 부서장이 이름·입사일 등으로 사전등록하면 실제 `user_account`가 pending으로 만들어진다.
- **Plane 확정 정책.** 신청과 실제 계정을 분리하며 인사팀 승인 이후 생성한다.
- **GitHub.** dev의 `register` 함수는 `user_account`에 삽입한다. HR 변경 후보도 등록 API에서 `register` 함수를 쓰고 계정 UUID 기반 검토를 유지한다.
- **영향.** UI는 신청 ID·상태와 계정 번호를 구분해야 한다. APP은 승인 대상 식별자와 기존 상태조회·등록 응답의 호환을 검토해야 한다. DB는 신청 원장·결정 및 승인 후 생성 경계, 기존 pending 행의 이관 기준이 필요하다. [Plane 업무 MLO01FINAL-112 — 업무톡 인사관리 및 LOCAL·AD 사용자 프로비저닝 시스템 구축](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-112/) · [dev 등록 DB 제안](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/infra/database/proposals/v2.2/local-account-operations.sql#L17) · [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137)

## 2. 인사팀 부서장과 전사 관리자 승인

- **DBA 공유팩 22차 가입 승인 절과 23차 §1.** 전사 ADMIN 또는 HR 주부서 `dept_manager`가 승인한다. HR 주부서 부서장의 승인 대상을 직원·신입으로 제한한다. HR이 추가 부서에만 들어 있는 계정에 승인권을 부여하지 않는다.
- **Plane 확정 정책.** 새 인사 흐름의 승인자는 인사팀 부서장이다. 시스템 관리자의 권한과 인사 승인 권한을 분리한다.
- **GitHub.** dev는 ADMIN만 대기 조회·승인을 수행한다. PR #137의 `can_approve_applications`는 ADMIN 또는 HR 주부서 부서장을 허용하며, 하위 처리에서 역할 부여 범위를 제어한다.
- **영향.** UI 탭과 액션 노출, APP 행위자·주부서·대상 역할 검증, DB 함수의 승인자 검사와 감사가 같은 경계를 사용해야 한다. 현행 ADMIN 경로가 남을 조건과 예외의 승인 근거는 미확정이다. [Plane 업무 MLO01FINAL-113 — \[소급\] Phase 0 — 인사관리·LOCAL·AD 프로비저닝 현황 조사 및 확정 정책 기록](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-113/) · [dev 승인 경로](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_api/auth/account_operations.py#L81) · [PR #137 후보의 승인 판정 코드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/9e2088d17fdca7b53aae2993da8938e6e34f7147/apps/rag_api/auth/routes.py#L88)

## 3. 임시 비밀번호 방식

- **DBA 공유팩 23차 §1.** 초기 비밀번호를 초기 로그인 ID와 동일하게 정하고 최초 변경을 강제한다.
- **Plane 확정 정책.** 승인 뒤 임시 자격증명을 발급하고, 평문을 DB·로그에 보관하지 않으며, 최초 변경 전 일반 업무를 차단한다. 활성화용 메일 발송은 사용하지 않는다. 웹 기반 본인 확인·전달·만료·재발급, 일회용 설정 링크 채택은 검토 사항이다.
- **GitHub.** dev는 쓰기 허용 시 등록에서 독립 난수 초기 비밀번호를 만들고 등록자에게 한 번 반환한다. PR #129는 비밀번호 대신 24시간 일회용 설정 링크를 승인 후 발급하는 Draft다.
- **영향.** UI의 사전 발급·복사·최초 변경 화면, APP 응답의 비밀 노출 범위·만료·재발급과 DB의 해시 또는 토큰 소비 계약이 달라진다. LOCAL과 AD에서 각각 사용할 전달·변경 방식을 승인한다. [Plane 업무 MLO01FINAL-136 — Phase 1 — LOCAL·AD 최초 비밀번호 변경 강제 및 자격증명 보안](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-136/) · [dev 자격증명 발급 코드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_api/auth/account_operations.py#L68) · [GitHub PR #129 — \[Feature\] 일회용 비밀번호 설정 링크 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129)

## 4. 최초 활성화

- **DBA 공유팩 23차 §1~2.** 승인 시 active, 입사일 KST 기준에 따라 로그인 개시, 초기 비밀번호 변경 전 업무 접근 차단을 정의한다. 종료일 후 앱 차단과 후속 비활성 배치를 구분한다.
- **Plane 확정 정책.** 승인, 계정 생성 및 최초 변경 완료와 정상 업무 진입을 각각 확인한다. 상태 이름과 입사일 효력 조건은 상세 검토 범위다.
- **GitHub.** dev는 ADMIN 승인에서 active로 바꾸고 별도 최초 변경 가드가 없다. PR #129는 일회용 설정 토큰 완료 트랜잭션에서 활성화한다.
- **영향.** UI의 승인·생성·설정 완료 표시, APP 일반 접근 차단 및 재처리, DB 상태와 중복 활성화 방지 규칙이 필요하다. AD 생성·활성·첫 변경의 선후도 확정한다. [Plane 업무 MLO01FINAL-114 — Phase 1 — 인사관리 및 LOCAL·AD 프로비저닝 DB 상세 설계 검토 및 보완](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-114/) · [dev 승인 DB 제안](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/infra/database/proposals/v2.2/local-account-operations.sql#L58) · [GitHub PR #129 — \[Feature\] 일회용 비밀번호 설정 링크 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129)

## 5. LOCAL과 AD 생성 분기

- **DBA 공유팩.** v2.5 사전등록·초기 비밀번호·세션 규칙은 업무톡 DB 중심이다. 실제 AD 생성·연결 계약은 공유팩에서 확인되지 않았다.
- **Plane 확정 정책.** 회사별 단일 모드에서 승인 뒤 생성하며 회사는 설치 설정으로 자동 할당한다. LOCAL ID는 기존 규격을 유지한다. AD는 login_id와 sAMAccountName을 일치시키고 20자 이내로 제한한다. UPN은 login_id@AD도메인으로 구성한다. AD 장애 시 LOCAL 자동 전환을 금지한다. AD는 별도 Worker·최소 위임·OU 및 관리 그룹, 퇴직과 동일인 재입사, 역동기화 금지를 적용한다.
- **GitHub·DB01.** dev 설정은 `disabled/local`만 받는다. DB01 스키마의 `local/ad` 값과 외부 식별자 필드는 확인됐고, 대상에서 AD 연결·Worker 객체는 확인되지 않았다.
- **영향.** UI는 공통 승인·생성 상태를 표시한다. APP은 선택된 모드와 제공자 경계, DB는 조직 목표·디렉터리 연결·실행·감사 계약을 검토한다. DC01 정상화와 구현 착수 승인 여부는 기존 Phase 2 업무에서 판단한다. [dev 인증 모드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_api/auth/setup.py#L22) · [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/)

## 6. 겸직과 기간 한정 열람

- **DBA 공유팩 23차 §3.** `user_dept_grant`에 시작·종료·회수와 사유를 둔다. 기간 한정 문서 열람이며 HR 승인권은 포함하지 않는다.
- **Plane 확정 정책.** 조직에 따른 관리 그룹 배정은 AD 공통 정책에 포함된다. 겸직·임시 문서 열람의 AD 반영 경계 및 관리·수동 멤버십 회수는 미확정이다.
- **GitHub·DB01.** 현재 `extra_depts`는 기간 없는 배열이다. 권한·직책·유효기간을 포함한 사람의 공식 배정 모델과는 별도 결정이 필요하다.
- **영향.** WEB은 실제 소속·추가 문서 열람을 구분해 표시해야 한다. APP은 유효 기간·회수·HR 승인권의 경계를 검사한다. DB는 이력, 기존 배열의 이관 및 감사 계약을 확인한다. AD 그룹 연결 여부, 만료 회수 및 별도 소유자 승인은 [OU와 보안 그룹](security-group-mapping.md)에서 대조한다. [현재 AuthContext](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_shared/auth_context.py) · [Plane 업무 MLO01FINAL-114 — Phase 1 — 인사관리 및 LOCAL·AD 프로비저닝 DB 상세 설계 검토 및 보완](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-114/)
