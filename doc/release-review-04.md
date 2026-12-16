# 열린 PR 39건의 병합·전환 조건

2026-12-15 11:11:48 KST · 보호 `dev` [8d8b60c](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/8d8b60cf2eb34b91f81a1f4fb0aeeb8a1f647eff) · 이 후속 문서 제출 전의 GitHub 조회다. [DB 승인 장애](db01-approval-incident.md) · [추가 통합 시험](verification-04.md)

**독립 변경** · [#182](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/182)가 병합된 뒤의 조회다. #164·#173은 승인 2건과 직전 검사 성공을 유지하지만 보호 dev 최신화가 필요하다. #185는 동기화 후 검사가 진행 중이다. 세 건 모두 [#190](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/190)의 독립 경로에 해당해 릴리스 4 일괄 대기를 적용하지 않는다. 병합 직전마다 실제 파일·최신화·승인·미해결 대화·필수 검사를 다시 확인한다. 최신 판단은 이 문서의 PR 본문에서 갱신한다.

**별도 순서 유지** · #134는 최신화 외에 담당자의 릴리스 4 서명 영수증 등록 조건이 있다. #134 → #177 → #127 순서와 [DBA의 실제 증분·청크 전환 순서](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139#issuecomment-7672704353)를 분리한다. #191은 #182·#185 후속이다. GitHub 병합으로 서버 전환, 이미지 적용, 타이머·알림 활성화가 승인되지는 않는다.

## 표 읽는 법

- BEHIND는 기준 브랜치 갱신 필요, DIRTY는 실제 코드 충돌이다. BLOCKED는 승인·초안 등 조건이 남은 상태다. CLEAN도 초안 또는 다른 브랜치 대상이면 보호 dev 병합 후보에서 제외한다.
- 승인은 현재 HEAD에서 유효한 수다. 대기는 독립 승인 필요, 별도는 보호 dev 이외의 대상이다. 조회한 미해결 리뷰 스레드는 모두 0개였다. 검사 열은 전체 상태 / 필수 `Verify versioned DB migrations` 순이다. 검사 실패를 실제 DB 미적용과 혼동하지 않는다.
- `20261209_01` 검수, `20261209_02` 복원 결과, `20261209_03` 설정, `20261210_01` 지정 검수자 등은 **해당 기능 전환**에 필요한 이력과 권한이다. 이름이 있는 PR을 모두 한꺼번에 막지 않는다. 중복·종료 후보는 고유 기능과 증빙을 인계하고 담당자 동의 전까지 보존한다.

| PR · 실제 제목 | HEAD | GitHub | 승인 | 검사 전체 / DB | 의존 관계와 다음 판단 |
| --- | --- | --- | --- | --- | --- |
| [#78 \[Docs\] 업무톡 중간발표 기술 및 검증 자료](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/78) | `2d33b7e` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | 발표 기준일의 증빙 보관 위치와 인수 여부 확인 |
| [#82 \[Infra\] 팀 개발 DB 최소 권한·TLS·회수 격리 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/82) | `455908f` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | 독립 격리 SQL의 미반영 항목과 보존 경로 확인 |
| [#108 docs: 서버·네트워크·시스템 보안 인수인계 (MLO01FINAL-99~101)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/108) | `9596edc` | BEHIND | 1 | SUCCESS / SUCCESS | 승인 유효. `infra/docs/` 포함으로 독립 경로 밖이다. 최신화 후 DB 증빙 영향 재판정 |
| [#119 \[Feature\] 가입·로그인 및 적재 상태 UI 안정화](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/119) | `8fd856a` | DIRTY · 타 브랜치 | 별도 | — / - | 별도 배포 브랜치와 충돌. #152·#172 중복과 고유 SSE·모바일 동작 대조 후 종료 검토 |
| [#123 \[Feature\] 그룹웨어 데모](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/123) | `63146ef` | CLEAN · 초안 · 타 브랜치 | 별도 | — / - | #119 기반 데모. 자격증명 복사·숨김과 SSE 고유 동작 보존 뒤 종료 검토 |
| [#127 \[Feature\] 감사 보강, 이전 자료 검색, 신고, 문서 복구·보관 워커, 인증 접점, 외부 LLM, 팩 설치, MCP 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127) | `03f64f6` | BEHIND | 1 | SUCCESS / SUCCESS | [#134 → #177 다음](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127#issuecomment-7690310595). PIPE 기동은 가드·복원·청크 이관과 #141 별도 |
| [#129 \[Feature\] 일회용 비밀번호 설정 링크 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129) | `2757c38` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | 일회용 링크 원안. #193과 중복 범위 및 전달·재발급 계약 확인, 고유 기능 보존 |
| [#134 ci: 보호된 dev의 WEB·PIPE 이미지 자동 발행과 증명](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/134) | `b647a9e` | BEHIND | 1 | SUCCESS / SUCCESS | [릴리스 4 영수증 등록 후 우선 병합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/134#issuecomment-7687367629). 발행과 서버 전환은 별도 |
| [#137 \[Feature\] 사내지식그룹웨어 화면·API 연동 및 HR 가입 처리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137) | `9e2088d` | CLEAN · 초안 · 타 브랜치 | 별도 | — / - | #129 기반 HR 승인. #193이 선별한 범위와 나머지 화면·제안 SQL 인계 확인 |
| [#141 \[Feature\] 지난 판 청크를 chunk_history 로 — v2.4 청크 두 표 맞춤](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/141) | `acf7dbb` | BEHIND | 대기 | SUCCESS / SUCCESS | 먼저 #127 반영. 청크 이관 검증 후 동시 전환 |
| [#143 \[Feature\] 검색 포트 · PG 어댑터 — 검색 엔진을 바꿔 끼울 수 있는 경계](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/143) | `a2532f8` | BEHIND | 대기 | SUCCESS / SUCCESS | 먼저 #141 반영. PG 어댑터 회귀 확인 |
| [#145 \[Feature\] 문서 관리 API — 조회 · 바로 바꾸는 변경 12개](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/145) | `5d6b143` | BEHIND | 대기 | SUCCESS / SUCCESS | 먼저 #143 반영. `20261209_01` 검수 권한과 APP 상세 API 확인 |
| [#147 \[Feature\] 문서 관리 API 2부 — 승인 · 되돌리기 · 되살리기 · 복원 결과](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/147) | `33fc97a` | BEHIND | 대기 | SUCCESS / SUCCESS | 먼저 #145 반영. `20261209_02` 결과 기록과 Worker 확인 |
| [#149 feat(settings): 설정 API 1·2부 구현 (OJT 추천 질문 · 업무 팩 전환 · APP→PIPE 내부 동기화)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/149) | `e1799e2` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #147 반영. `20261209_03`과 부서 소유권, #177의 리허설 확인 |
| [#152 feat(web): 그룹웨어 화면 dev 통합 및 WEB01 전환 준비](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/152) | `ec2e498` | BEHIND | 대기 | SUCCESS / SUCCESS | 기존 승인 해제. #172 종단과 #119·#123 고유 기능 보존, 담당자 동의 전 유지 |
| [#156 refactor(rag): 모듈 책임 분리 5건 (documents/admin · adapters/rest · graph_sync/worker_restore · knowledge_engine/graph · qa/prompt)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/156) | `ce2bed7` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #149 반영 후 검사 실패 해소 |
| [#157 feat(config): 설정 기반 LLM_THINKING · 4096 기본 출력 토큰 및 운영 상수·환경변수 승격](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/157) | `14c5dee` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #156 반영 후 설정 회귀 확인 |
| [#158 feat(qa): QA 프롬프트 V2.2 최적화 (Context-First · 간결 계약 · E1..En 인용 핸들)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/158) | `d9dbb96` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #157 반영 후 인용 계약 검증 |
| [#159 feat(rag): 3,971문서 v2 평가·RAGAS v0.2.15 하네스 및 P1-A(계층 확장·evidence_set R3·vector_rank)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/159) | `343157a` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #158 반영 후 평가 입력과 CI 대조 |
| [#160 feat(qa): Stateless 멀티턴 history\[\]·경량 Query Rewrite·외부 A급 역주입/R3 2단 차단·MCP 동치](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/160) | `6ba979d` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #159 반영. 별도 분기의 권한·품질 확인 |
| [#161 feat(workflow): 설정 기반 문서 작성·검수·지정 검수자 정책화 및 DB 증분 20261210_01](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/161) | `025f556` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #158 반영. `20261210_01`·설정과 PIPE 열별 권한 필요 |
| [#162 feat(ui): 메인 UI v10.0 교체 및 구버전·데모 UI(/ui/demo) 전면 제거](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/162) | `a08da72` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | Draft. #172로 선별 반영한 화면·제거된 데모와 원본 차이 검토 |
| [#163 feat(eval): 1단계 6개 평가 지표(결정론 4종·FactualCorrectness·AnswerPointCoverage) 및 증분 캐시 확장](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/163) | `4b5dd15` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | 먼저 #159의 평가 도구와 캐시 계약 확인 |
| [#164 docs: 업무톡 서비스별 CI와 7대 서버 배포·승인·복구 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/164) | `7cebc3d` | BEHIND | 2 | SUCCESS / SUCCESS | 독립 문서 12개. 최신화 후 유효 승인·필수 검사 재확인 |
| [#166 test(db): v2.4 기본 증분과 APP·PIPE 배포 계약 격리 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/166) | `4298da0` | DIRTY · 초안 | 대기 | SUCCESS / SUCCESS | Draft·충돌. 릴리스 3과 차이를 확인한 뒤 격리 결과 보존 |
| [#167 test(db): v2.4 후속 설정과 문서 검수 계약 격리 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/167) | `9278296` | DIRTY · 초안 | 대기 | SUCCESS / SUCCESS | Draft·충돌. #177에 옮긴 범위와 남은 검수·설정 시험을 분리 보존 |
| [#169 \[Docs\] Linux 서버 관리 계정의 sudo 적용·복구 절차](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/169) | `c6d550b` | BEHIND | 대기 | SUCCESS / SUCCESS | 경로는 독립. 최신화와 승인 후 관리자 판단. sudo 실제 작업은 별도 |
| [#172 feat(web): v10 그룹웨어 UI와 기존 인증·적재 계약 통합](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172) | `ef4e97c` | BEHIND | 1 | SUCCESS / SUCCESS | 현 승인 유효. #145 없을 때 개정 비활성 유지. 전환은 #134·E04·E09 및 LOCAL 확인 |
| [#173 docs: 업무톡 사용자 관리 및 AD 프로비저닝 통합 설계](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/173) | `ba3917a` | BEHIND | 2 | SUCCESS / SUCCESS | 독립 문서 9개. 최신화 후 관리자 판단. 실제 디렉터리 변경은 별도 |
| [#174 feat(infra): 업무톡 AD 전용 OU 및 부서 보안 그룹 구축](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/174) | `76383ba` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | 시험 대상과 최종 그룹 매핑 대조 |
| [#175 feat(infra): add WinRM HTTPS bootstrap and verification](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/175) | `62ddb49` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | 복구 경로와 독립 리뷰 확인 |
| [#177 infra(ci): v2.4 후속 증분 권한과 APP 설정 리허설](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/177) | `17c6984` | BEHIND | 1 | SUCCESS / SUCCESS | [재리뷰 요청](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/177#issuecomment-7720563607) 후 승인 유효. #134 병합 후 재확인. 사이에 PIPE 런타임 변경 보류 |
| [#183 docs(infra): DC01 중심 DNS 표준화 및 모니터링 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/183) | `029343f` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | 설정 후보와 현장 관측 분리, 복구 확인 |
| [#185 feat: GitHub Discord 공용 기록과 담당자별 멘션 분리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/185) | `c836877` | BLOCKED | 1 | PENDING / SUCCESS | 허용 경로 9개. 최신 CI 대기 후 관리자 판단. 채널 전환은 별도 |
| [#187 \[Feature\] Apache AGE 도입부 — 검색 계약 보강 · 그래프 저장소 교체 경계(기본 PG)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/187) | `8e57011` | BEHIND · 초안 | 대기 | FAILURE / FAILURE | Draft, 검사 실패. #159 위에 쌓인 검색 계약·그래프 저장소 경계. 기본값 PG. AGE 확장 설치·설정·전환은 별도 검증 |
| [#188 feat(ad): 격리 Worker 처리 로직 및 컨테이너 인증서 검증 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/188) | `0f70b49` | BEHIND · 초안 | 대기 | SUCCESS / SUCCESS | 격리 정책·인증서 검증 후보. #173 설계와 실제 LDAP·위임·비밀 저장소 계약 구분 |
| [#191 feat: Discord 배포 승인·실행 결과를 담당자별 채널에 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/191) | `85ebe69` | BLOCKED · 초안 | 대기 | SUCCESS / SUCCESS | #182 병합됨. #185 병합 후 최신화. 후속 8개 파일만 남는지 확인하고 독립 리뷰 요청 |
| [#192 feat(db): LOCAL 인증 후보와 임시 CREATE 회수 및 최초 설정 계약 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/192) | `c6f7ac8` | BEHIND | 대기 | SUCCESS / SUCCESS | 미번호 LOCAL 인증 DB 제안과 실행기 변경. 릴리스 4에 포함하지 않는다. 별도 DBA 순번·계약·운영 승인 필요 |
| [#193 feat(auth): LOCAL 계정 승인 후 일회용 링크로 최초 비밀번호 설정](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/193) | `08efa8c` | CLEAN · 초안 · 타 브랜치 | 별도 | — / - | #172 기반 검토 전용. #129·#137을 선별 반영했다. dev 전환 후 필수 검사와 독립 리뷰. #192·링크 함수·권한·기존 계정 전환 별도 검증 |
