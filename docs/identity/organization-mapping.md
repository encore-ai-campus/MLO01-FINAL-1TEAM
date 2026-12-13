# 조직 및 부서 매핑

## 자료에서 확인한 계층

김건우의 기준 회사 조직 분류는 전사 공통 1개 범주, 행정 5개 실부서, 사업 4개 실부서다. 서버는 설치 시 지정된 회사를 자동 할당한다. 실제 회사명·회사 코드·직속 상위 본부의 코드, 하위 팀의 공식 보고 라인과 사람별 상급자 식별자는 미확정이다. 상급자 지정은 최상위 조직 책임자에 한해 예외를 허용한다. 확인된 트리는 아래 자료의 분류 범위까지다. [Plane 업무 MLO01FINAL-3 — \[W1-R1-02A\] \[컨텐츠\] 기준 회사 9개 부서 조직도 및 부서별 대표 사규 목록 확정](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-3/)

```text
기준 회사 (법인명·회사 코드 미확정)
├─ 전사 공통 분류 (common)  COMMON
├─ 행정 분류 (admin)       HR, FIN, LGL, OPS, CX
└─ 사업 분류 (business)    PLN, ENG, INF, SLS
```

`layer_group`은 DB 분류값이다. 상위 조직의 부서 키나 AD 부모 OU로 변환하는 규칙은 미확정이다. 팀 개발 DB는 `tf` 분류를 허용하지만 조회 시 해당 마스터 행은 없었다. `COMMON`은 공통 콘텐츠 마스터다. `PUBLIC`과 `ALL_EMP`는 문서 접근 범위 코드이며, 사용자 OU 설계에서도 COMMON을 실부서별 사용자 OU 생성 대상에서 제외하는 후보를 검토한다. [dev 부서 DDL·시드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/db/init.sql#L39) · [dev 인증 컨텍스트](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_shared/auth_context.py)

## 부서별 연결

DB01 팀 개발·기존 서비스 DB에서 아래 10개 기본 이름, 코드, 분류, 활성 상태를 대조했다. 웹 기본 표시는 `default_name`이고 활성 팩에 라벨이 있으면 그 표시를 사용한다. `/api/v1/ui/context.departments`의 객체 키가 부서 코드다. 계정 승인 API는 `dept_code`, 상신 결과는 `requested_dept_code`를 사용한다. 현재 상신 요청의 부서는 부서장 세션과 DB 함수에서 정한다. 실제 DN·보안 그룹 및 AD 재사용 판정은 같은 코드로 [OU·보안 그룹 표](security-group-mapping.md#부서별-dc01-매핑-후보)와 연결한다.

| 코드 | 공식 기준명·기본 UI명 | DB 분류 | 상위 조직 코드 | IT 서비스 / 이커머스 UI 라벨 | v10 OJT 화면 묶음 |
| --- | --- | --- | --- | --- | --- |
| HR | 인사·노무 | 행정 | 미확정 | 인사·노무 / 인사·노무 | 경영·지원 |
| FIN | 재무·회계·세무 | 행정 | 미확정 | 재무·회계·세무 / 재무·회계·세무 | 경영·지원 |
| LGL | 법무·컴플라이언스 | 행정 | 미확정 | 법무·컴플라이언스 / 법무·컴플라이언스 | 경영·지원 |
| OPS | 경영운영·총무 | 행정 | 미확정 | 경영운영·총무 / 경영운영·총무 | 경영·지원 |
| CX | 고객운영·CS | 행정 | 미확정 | 고객운영·CS / 고객운영·CS | 사업·고객 |
| PLN | 기획·전략 | 사업 | 미확정 | 서비스기획·전략 / 상품기획·MD | 프로덕트·기술 |
| ENG | 제작·개발 | 사업 | 미확정 | 소프트웨어개발 / 플랫폼개발·소싱 | 프로덕트·기술 |
| INF | 인프라·보안 | 사업 | 미확정 | 클라우드인프라·보안 / 물류인프라·SCM | 프로덕트·기술 |
| SLS | 영업·마케팅 | 사업 | 미확정 | B2B영업·마케팅 / 셀러영업·퍼포먼스마케팅 | 사업·고객 |
| COMMON | 전사 공통 | 공통 | 미확정 | 전사 공통 / 전사 공통 | 전사·대외 공개 |

`CX`는 DB 기준 행정이고 v10 OJT 화면에서는 사업·고객에 표시된다. `public.department.dept_code`, `default_name`, `layer_group`, `pack_labels_json`을 재사용한다. 기존 서비스 DB는 `public.departments`와 `pack_labels`를 사용한다. 회사·조직 부모 키와 직급의 저장 위치는 Phase 1에서 검토 중이다. [dev 부서 라벨 로더](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/rag_api/settings/departments.py) · [dev WEB 계정 화면](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/a3ad13b548c63f3554dbecbf6a9532cd6aa59a97/apps/ui/templates/account-registration.html) · [GitHub PR #172 — feat(web): v10 그룹웨어 UI와 기존 인증·적재 계약 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172) · [v10 OJT 묶음 코드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/0b9f397572b0f824c42f85ee8ca66a5c6c36ba41/apps/ui/templates/admin_ops.html#L130)

## 직급·직책과 역할

| 항목 | 확인 내용 |
| --- | --- |
| 직급과 직책 | Pages 05의 팀장·본부장·대표이사 표기는 전결 시나리오의 직책 예시다. 직급과 업무톡 서비스 역할은 분리한다. 직급 코드, 직책 코드, 서열, 적용 회사·부서 및 상급자의 실제 조직 기준은 미확정이다. |
| `admin` | 시스템·계정 운영 화면의 역할이다. 병합 dev에서 가입 대기 조회·승인 담당이다. 인사팀 승인과의 경계는 [정책 충돌](policy-conflicts.md)에서 검토한다. 문서 ACL은 별도이며 A급 문서는 허용 부서 조건이 적용된다. |
| `dept_manager` | 현행 등록은 소속 부서 경계로 제한한다. 정책상 소속 부서장은 상신하고, 인사팀 부서장은 승인한다. HR 한시 열람·겸직만 있는 계정의 승인권은 자료에서 배제한다. |
| `employee`·`new_hire` | 기존 일반 직원·신입 역할이다. 승인 화면의 현재 역할 선택값이며, 실제 인사 직급이나 AD 보안 그룹과의 관계는 승인된 매핑이 필요하다. |
| 겸직·추가 부서 | 주부서는 한 곳이고 추가 부서는 별도로 관리한다. 기존 DB의 주부서는 `dept_code`, 추가 부서는 `extra_depts` 배열이다. 팀 개발 DB에서 `PUBLIC`·`ALL_EMP`가 배열에 들어가지 못한다. 12월 8일 회신서 23차는 기간·사유·회수 시각이 있는 `user_dept_grant`를 제안한다. 기간 한정 문서 접근과 실제 근무 배정의 구분, AD 반영 범위는 미확정이다. |

[Plane Pages 05 — 사용자 3종 이용 시나리오 및 대표 질문 확정서 v2.0](https://explore-york-mask-involve.trycloudflare.com/team2/projects/f83d32bc-f71c-4415-8330-f3dab39d79da/pages/a88b1c11-2ffa-4478-a756-e8c229c39829) · [Plane 업무 MLO01FINAL-9 — \[W1-R1-04B\] \[DB 메인\] 회원·부서·감사기록·오류신고 DB 구조(ERD) 설계 및 서브담당 공유](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-9/) · [GitHub PR #70 — \[Feature\] 14차 보안 정책: 관리자 A급 차단·A·B급 원문 보기 감사·B급 개념 비노출](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/70)
