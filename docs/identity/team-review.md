# 팀 검토 요청

## 승인 질문

| 검토자 | 확인할 사항 | 확인 결과를 남길 곳 |
| --- | --- | --- |
| 강한솔 (`hansolsmart`) | v10 화면의 부서 묶음과 실제 조직 계층을 어떻게 표시할지, HR 상신·보완·재상신, 관리자 탭, 생성 실패·재처리, 첫 변경 및 계정 상태를 어떻게 표현할지 확인한다. PR #129·#137의 미병합 계약과 현행 화면 의존성을 확인한다. | GitHub 문서 PR 리뷰. [Plane 업무 MLO01FINAL-138 — Phase 1 — 인사정보 상신·인사팀 승인 및 계정 상태 WEB 화면 연동](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-138/) |
| 김남동 (`rlaskaehd`) | 구 03C의 배열과 최신 단일 부서 API, 독립 신청 식별자, 승인자·관리자의 예외, 재처리·멱등성·상태 전이·APP/PIPE AuthContext·감사를 대조한다. | GitHub 문서 PR 리뷰. [Plane 업무 MLO01FINAL-137 — Phase 1 — 인사 상신·인사팀 승인 및 LOCAL 사용자 프로비저닝 구현](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-137/) · [GitHub PR #127 — \[Feature\] 감사 보강, 이전 자료 검색, 신고, 문서 복구·보관 워커, 인증 접점, 외부 LLM, 팩 설치, MCP 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127) |
| 김건우 (`natural0448`) | 회사·상위 부서·하위 팀의 원본, 직급·직책·상급자 코드, 회사 내 사번 유일 제약의 저장 위치와 기존 사번 변경·재사용 이관, COMMON·TF·기간 한정 열람의 의미, DBA 공유팩과 확정 정책의 차이, 기준 DDL 출처를 확인한다. | GitHub 문서 PR 리뷰. [Plane 업무 MLO01FINAL-95 — \[DOC\] DB 스키마 설계·ERD·버전 계약](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-95/) · [Plane 업무 MLO01FINAL-114 — Phase 1 — 인사관리 및 LOCAL·AD 프로비저닝 DB 상세 설계 검토 및 보완](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-114/) |
| DC01 운영 담당과 공동 검토 | 9개 부서의 기존 OU·그룹 재사용과 회사 경계, 전용 서비스 계정 제공 방식, 승인할 실효 위임을 검토한다. LDAPS 정상화 후 앱 경로에서 인증된 조회를 검증한다. | [DC01 조사 및 OU 설계](security-group-mapping.md) · [Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/) · [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/) |

## 검토 완료 조건

- 공식 조직 마스터의 코드와 보고 관계, 직급·직책의 원본 및 최상위 조직 책임자 식별 방식을 확인한다. 설치 시 회사 자동 할당, 영문 성·이름 필수, 회사 내 사번 유일, 직급·앱 역할 분리의 확정 계약을 검증한다.
- 여섯 정책 충돌의 결정권자, 결과, 근거, 변경 대상 UI·APP·DB 및 발효 조건을 기록한다. 운영 구현과 전환은 해당 승인 이후 기존 업무에서 검토한다.
- DC01 내부 ADWS 조회, 객체 집계, LDAPS 연결·인증서 상태와 회사 관리 OU 전환 전후 실측 결과는 [OU·그룹 매핑](security-group-mapping.md)에 기록했다. 전체 그룹 ACL 및 신규 Worker의 실효 위임은 운영 검토 항목이다. APP 호스트 및 컨테이너의 TLS 검증 결과에 이어 영구 신뢰와 승인된 인증 조회를 검증한다.
- 이후 합성 데이터로 미승인 접근, HR 겸직자 승인 시도, 승인 후 최초 변경·세션, 재상신, AD 부분 실패·재처리, 부서 이동, 퇴직 및 동일인 재입사를 검증한다. UI·APP·DB의 문서만으로 검증을 완료 처리하지 않는다.

관련 화면·API 이슈는 [GitHub Issue #136 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리 적용](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/136)과 [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137)에서 참조한다. 검토, 병합 승인, 실제 운영 반영은 각각 구분한다.
