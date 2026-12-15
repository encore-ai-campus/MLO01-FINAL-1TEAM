# 변경 범위와 필수 검사

[팀 배포 가이드](README.md) · [서버별 적용](deployment.md) · [DB01 승인](database.md)

## PR을 올리기 전

1. `dev`에서 작업 브랜치를 만들고 변경한 파일과 영향을 받는 서비스를 확인합니다. Pull Request(PR)에는 변경 목적, 시험 결과, 배포 대상과 이전 버전 복귀 조건을 적습니다.
2. PR의 **Checks**에서 활성 보호 규칙이 요구하는 `Verify versioned DB migrations`와 변경 범위의 `RAG 시험` 및 서비스별 결과를 확인합니다. 팀원 한 명 이상의 승인을 받고 검토 대화를 해결합니다. 추가 커밋으로 기존 승인이 무효화되면 재승인을 받습니다. 최신 기준 브랜치와의 검사도 확인합니다.
3. 병합 후에는 [Actions](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions)에서 브랜치가 `dev`이고 커밋이 실제 병합 결과와 일치하는 실행을 엽니다. 커밋 식별자(SHA)는 소스를, 이미지 다이제스트(Digest)는 배포할 이미지 내용을 식별합니다. PR에서 확인한 SHA와 병합 결과 SHA를 구분합니다.
4. 발행 작업의 결과와 서버별 적용 증빙을 따로 기록합니다. 안정화 브랜치 `main`으로 반영할 때는 [팀 운영 정책](../CONTRIBUTING.md)에 따라 별도의 PR로 검토합니다.

검사명은 PR의 Checks에서 확인할 수 있습니다. 관련 설정은 [dev 브랜치](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/branches)와 [활성 DB 보호 규칙](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/rules/28641817)에서 확인합니다. 보호 규칙에는 DB 필수 검사, 승인 후 변경 시 기존 승인 해제, 검토 대화 해결, 강제 갱신·삭제 제한이 포함됩니다.

## 어떤 검사가 실행되나요?

아래 표는 `dev`의 구현입니다. 변경 파일에 따라 여러 행이 동시에 적용됩니다. 경로 예시는 대표 입력이며 정확한 조건은 연결한 워크플로와 분류기를 따릅니다.

| 검사 | 대표 입력과 실행 조건 | 검사 내용과 산출물 |
| --- | --- | --- |
| [RAG CI](../.github/workflows/rag-ci.yml) | API, 공유 코드, 테스트, 의존성 등. `dev`·`main` 대상 PR, `dev` push, 병합 대기열 | `RAG 시험`에서 범위를 판정하고 필요한 경우 단위·보안 시험. `dev` push에서 `app_image=true`이면 API 이미지 빌드·검증·발행·증명 |
| [APP CI](../.github/workflows/app-ci.yml) | API, APP 배포 코드, DB 초기화 파일 등. PR, `dev` 및 `infra/app-*` push, 병합 대기열 | 이미지·Compose, Pull 배포 안전성, v1.12·v2.2·이전 v2.1 소비자 리허설 |
| [Pipeline CI](../.github/workflows/pipeline-ci.yml) | `apps/rag_pipeline/`, 공유 코드, DB·PIPE 인프라, 관련 테스트 등. PR, `dev`·`main` push, 병합 대기열 | 접수·재처리·인증·패키지 경계 시험, 이미지 빌드, 접수 API·워커 구성 확인. 레지스트리 발행 단계 없음 |
| [WEB CI](../.github/workflows/web-ci.yml) | UI, 프록시, 공유 코드, HTTP·인증 계약 등. PR, `dev`·`main` push, 병합 대기열 | 독립 실행 및 API 연동 시험, 이미지·Compose 검증. 발행은 수동 실행 조건이 있어 일반 push에서는 생략 |
| [Database CI](../.github/workflows/database-ci.yml) | 버전 SQL, DB 인프라, 일부 파이프라인·통합 시험 등. PR, `dev` 및 `infra/**` push, 병합 대기열 | 변경 판정, 이력·설정 검사, 임시 PostgreSQL에서 백업·복원과 증분 시험, 고정된 백엔드 3개 검증. 최종 필수 작업이 결과를 종합 |
| [Release Contract CI](../.github/workflows/release-contract-ci.yml) | `infra/release/` 또는 해당 워크플로 변경. PR·`dev` push에 경로 필터 적용 | 합성 데이터로 릴리스·독립 승인·영수증 계약과 저널, v2.2/v2.3 및 DB01의 버전별 릴리스 검증 |
| [Monitoring CI](../.github/workflows/monitoring-ci.yml) | 모니터링 경로의 PR, `infra/mon01-*` push, 수동 실행 | 구성 파일·셸 문법·Compose·선택적 SNMP 프로필과 인증서 수집기 시험. 선택한 브랜치의 정의 확인 |

[APP·RAG·WEB 분류기](../.github/scripts/classify_changes.py) · [DB 분류기](../infra/database/tests/classify_database_changes.py) · [`main`의 워크플로 목록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/tree/c67ad03203b097f979e4f9a173d249abcec3faec/.github/workflows)

## GitHub 실행 이력 대조

- 보호 `dev`에는 워크플로 14개가 있습니다. `main`에는 DB01 매니페스트·실행 승인·결과 서명과 MON 수동 배포 정의가 있습니다. WEB 수동 발행 정의는 `dev`에 있으며 기본 브랜치에는 아직 없습니다.
- [DB01 가드 보정 병합 SHA의 Database CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209434157)와 [Database CD](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209434192)가 성공했습니다. 동일 SHA의 성공 작업과 매니페스트를 확인한 뒤에도 별도 실행 승인, 실제 적용과 서명 영수증이 필요합니다. [DB 적용 이력](database.md).
- `dc5673b`에서 [APP 발행·증명](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49208131822/job/151382260282)이 성공했습니다. `f3ab444`의 [RAG 이미지 발행](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209434248/job/151385445038)과 [WEB 발행](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209434156/job/151385435545)은 `skipped`였습니다. [Pipeline CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209434183)는 검증 작업만 실행했습니다. WEB 수동 실행 이력은 조회 시점 0건입니다.
- WEB·PIPE 자동 발행과 이미지 기능 계약은 열린 PR의 후보 경로입니다. 가드 증분의 적용·서명 영수증을 먼저 확보하고 팀이 정한 순서를 따릅니다. [GitHub PR #134 — ci: 보호된 dev의 WEB·PIPE 이미지 자동 발행과 증명](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/134) · [GitHub PR #177 — infra(ci): v2.4 후속 증분 권한과 APP 설정 리허설](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/177).

## 성공 표시를 읽는 예시

12월 10일 [PR #154 · DB01 서명 영수증과 v2.3 단독 실행 연결](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/154)의 병합 커밋 `c0652c1`을 예로 들면 다음과 같습니다.

| 실행 기록 | 실제로 수행한 일 |
| --- | --- |
| [RAG](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695405) · [APP](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695482) · [WEB](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695408) | 변경 범위 판정 성공. RAG 본시험·이미지 발행, APP 본검사, WEB 계약 시험·빌드·발행은 생략 |
| [Pipeline](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695461) | DB 인프라 경로도 검사 대상이므로 테스트와 이미지·Compose 검증 수행 |
| [Database CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695497) · [릴리스 계약](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695430) | 격리 DB 검증과 릴리스 정책 시험 성공 |
| [Database CD](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695495) | 기존 v2.2·v2.3 묶음의 재검증과 증빙 발행 성공. 신규 증분 적격 판정 작업은 생략 |

실행을 열어 **작업과 개별 단계**가 각각 `success`인지 `skipped`인지 확인하세요. 예상과 달리 검사를 건너뛰었다면 변경 경로와 분류 결과부터 검토합니다. `doc/` 아래 Markdown만 변경한 경우 공통 검사 결과가 남을 수 있지만 서버에 교체할 산출물은 없습니다.

## 알림과 전달

[PR 알림](../.github/workflows/discord-notify.yml)은 동일 저장소에서 `dev`를 대상으로 연 PR과 리뷰의 지정 이벤트를 처리합니다. 기본 브랜치에는 [PR 일반 댓글 알림](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/c67ad03203b097f979e4f9a173d249abcec3faec/.github/workflows/discord-comment-notify.yml)도 있습니다. 협업 요청은 PR Conversation 일반 댓글과 필요한 GitHub 멘션을 사용합니다. 기본 브랜치 Actions의 해당 댓글 ID에 대응하는 로그에서 `SENT`와 가능한 사용자 매핑 건수를 확인합니다. 알림의 전송 결과와 실제 검사·배포 증빙은 각각의 실행과 대상 서버 기록으로 확인합니다.
