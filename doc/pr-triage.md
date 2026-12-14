# 열린 PR 분류

2026-12-14 KST 기준 GitHub에서 확인한 열린 PR 34건이다. 분류는 작성자가 기록한 선행 조건, 초안 여부와 격리·현장 증빙을 기준으로 한다. 병합 대상의 표시에는 검토·승인과 최신 HEAD 검사 등 각 PR의 조건이 적용된다. 후보 간 기능 중복은 작성자 확인과 고유 변경 대조를 거쳐 판단한다.

GitHub의 Mergeable 표시는 충돌 여부에 대한 단서다. 운영 배포 순서, 필수 검사 성공, 리뷰 및 현장 승인과 함께 보세요. 열린 목록과 증빙은 상태가 바뀔 때 다시 대조합니다. [저장소의 열린 PR 목록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pulls).

## 실제 병합 대상 · 5

- 통합 시험·운영 인수인계 가이드. 새 HEAD로 독립 검토. [GitHub PR #164 — docs: 업무톡 서비스별 CI와 7대 서버 배포·승인·복구 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/164)
- 서버·네트워크·접근 제어 자료. 승인된 HEAD와 작성 당시 증빙을 보존. [GitHub PR #108 — docs: 서버·네트워크·시스템 보안 인수인계 (MLO01FINAL-99~101)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/108)
- Linux 관리 계정·sudo 운영 절차. 현장 기록과 최신 검토 확인. [GitHub PR #169 — \[Docs\] Linux 서버 관리 계정의 sudo 적용·복구 절차](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/169)
- v10 WEB 통합 후보. #119·#123·#152·#162의 중요 동작 대조, 최신 dev CI 및 담당자 선택 확인. [GitHub PR #172 — feat(web): v10 그룹웨어 UI와 기존 인증·적재 계약 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172)
- #125 병합 확인. 최신 HEAD 회귀와 DB 선행 조건을 다시 대조한 뒤 병합 검토. [GitHub PR #127 — \[Feature\] 감사 보강, 이전 자료 검색, 신고, 문서 복구·보관 워커, 인증 접점, 외부 LLM, 팩 설치, MCP 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127)

## 선행 PR 의존성 대기 · 15

- #176 후속 가드 서명 영수증 확인 후 #177보다 먼저 검토. 두 PR이 준비될 때까지 PIPE 런타임 변경 보류. [GitHub PR #134 — ci: 보호된 dev의 WEB·PIPE 이미지 자동 발행과 증명](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/134)
- #134 다음. v2.4 후속 증분별 객체·이미지 계약과 승인 확인. [GitHub PR #177 — infra(ci): v2.4 후속 증분 권한과 APP 설정 리허설](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/177)
- #127 및 DB/청크 이관 전환 조건 대기. [GitHub PR #141 — \[Feature\] 지난 판 청크를 chunk_history 로 — v2.4 청크 두 표 맞춤](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/141)
- #141 다음. [GitHub PR #143 — \[Feature\] 검색 포트 · PG 어댑터 — 검색 엔진을 바꿔 끼울 수 있는 경계](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/143)
- #143 다음, 검수 관련 DB 후속 필요. [GitHub PR #145 — \[Feature\] 문서 관리 API — 조회 · 바로 바꾸는 변경 12개](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/145)
- #145 다음, 복원 처리 DB와 Worker 계약 필요. [GitHub PR #147 — \[Feature\] 문서 관리 API 2부 — 승인 · 되돌리기 · 되살리기 · 복원 결과](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/147)
- #147 다음, 설정 DB 증분 필요. [GitHub PR #149 — feat(settings): 설정 API 1·2부 구현 (OJT 추천 질문 · 업무 팩 전환 · APP→PIPE 내부 동기화)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/149)
- #149 위에 쌓인 변경. [GitHub PR #156 — refactor(rag): 모듈 책임 분리 5건 (documents/admin · adapters/rest · graph_sync/worker_restore · knowledge_engine/graph · qa/prompt)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/156)
- #156 위에 쌓인 변경. [GitHub PR #157 — feat(config): 설정 기반 LLM_THINKING · 4096 기본 출력 토큰 및 운영 상수·환경변수 승격](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/157)
- #157 위에 쌓인 변경. [GitHub PR #158 — feat(qa): QA 프롬프트 V2.2 최적화 (Context-First · 간결 계약 · E1..En 인용 핸들)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/158)
- #158 이후 검색 평가 지표 기준. [GitHub PR #159 — feat(rag): 3,971문서 v2 평가·RAGAS v0.2.15 하네스 및 P1-A(계층 확장·evidence_set R3·vector_rank)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/159)
- #159 이후 독립 분기 확인. [GitHub PR #160 — feat(qa): Stateless 멀티턴 history\[\]·경량 Query Rewrite·외부 A급 역주입/R3 2단 차단·MCP 동치](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/160)
- #158 이후 별도 분기, 지정 검수자 SQL과 이미지 계약 확인. [GitHub PR #161 — feat(workflow): 설정 기반 문서 작성·검수·지정 검수자 정책화 및 DB 증분 20261210_01](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/161)
- #159 평가 스크립트·하네스 기준 대기. [GitHub PR #163 — feat(eval): 1단계 6개 평가 지표(결정론 4종·FactualCorrectness·AnswerPointCoverage) 및 증분 캐시 확장](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/163)
- #129 후 HR 가입 쓰기 계약과 재검증. [GitHub PR #137 — \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137)

## 검증 증빙용 · 4

- 기본 v2.4와 APP·PIPE 격리 결과. [GitHub PR #166 — test(db): v2.4 기본 증분과 APP·PIPE 배포 계약 격리 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/166)
- 기본 v2.4 및 후속 증분의 격리 결과. 병합용 인프라는 #177. [GitHub PR #167 — test(db): v2.4 후속 설정과 문서 검수 계약 격리 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/167)
- DB 최소 권한·TLS 및 회수 격리 SQL과 시험 근거. [GitHub PR #82 — \[Infra\] 팀 개발 DB 최소 권한·TLS·회수 격리 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/82)
- 중간발표 작성일 기준 기술 자료와 검증 증빙. [GitHub PR #78 — \[Docs\] 업무톡 중간발표 기술 및 검증 자료](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/78)

## 중복 구현 · 3

- #152에 통합됐고 #172가 주요 동작을 v10에서 보존한다고 기록. 고유 동작 대조. [GitHub PR #119 — \[Feature\] 가입·로그인 및 적재 상태 UI 안정화](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/119)
- #152가 화면을 통합했고 #172가 관련 역할·상태 기능을 보존한다고 기록. 데모 고유 항목 대조. [GitHub PR #123 — \[Feature\] 그룹웨어 데모](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/123)
- #172가 v10 WEB 변경을 선별해 가져왔다고 기록. 차이와 제거된 데모 경로의 의도를 담당자와 확인. [GitHub PR #162 — feat(ui): 메인 UI v10.0 교체 및 구버전·데모 UI(/ui/demo) 전면 제거](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/162)

## 후속 개발 예정 · 6

- 일회용 비밀번호 링크·HR 승인 설계와 APP/DB 쓰기 승인의 후속 범위. [GitHub PR #129 — \[Feature\] 일회용 비밀번호 설정 링크 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129)
- AD 사용자 관리·프로비저닝 통합 설계. 운영 적용과 앱 종단 별도. [GitHub PR #173 — docs: 업무톡 사용자 관리 및 AD 프로비저닝 통합 설계](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/173)
- AD OU·부서 그룹 구성 후보. DC와 앱 권한 계약 별도 확인. [GitHub PR #174 — feat(infra): 업무톡 AD 전용 OU 및 부서 보안 그룹 구축](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/174)
- WinRM HTTPS 운영 표준 후보. 독립 리뷰 이후 인계. [GitHub PR #175 — feat(infra): add WinRM HTTPS bootstrap and verification](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/175)
- Discord 작업방의 Environment 알림 초안. 현행 댓글 SENT와 별도. [GitHub PR #182 — feat: GitHub Environment 배포 승인 및 실행 결과 Discord 알림 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/182)
- DC01 DNS·MON 운영 표준 후보. 현장 DNS 성과와 코드 병합 검토 분리. [GitHub PR #183 — docs(infra): DC01 중심 DNS 표준화 및 모니터링 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/183)

## 종료 검토 대상 · 1

- #172와의 WEB 전환 경로를 팀이 확정하고 원본 동작·커밋·증빙 보존을 확인한 뒤 중복 종료 검토. [GitHub PR #152 — feat(web): 그룹웨어 화면 dev 통합 및 WEB01 전환 준비](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/152)
