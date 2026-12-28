# DB01 마이그레이션과 승인

[팀 배포 가이드](README.md) · [서버별 적용](deployment.md) · [상태 확인과 인계](handoff.md)

**팀 개발 DB는 `rag_v21_teamdev`입니다.** 이름에 v21이 남아 있어도 버전은 이력과 실제 스키마로 판정합니다. 2026년 12월 10일 17시 30분 9초에 관측한 v2.3 결과는 [서명 기록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48505274820/job/149009600389)에 `DEPLOYED`로 남아 있습니다. 이 기록만으로 현재 접속 상태, 저널 종결, APP·PIPE 전환을 판단할 수 없습니다.

## 기본 v2.4 적용과 후속 증분

| 배치 | 검증·실행 증빙 | 확인 상태 |
| --- | --- | --- |
| 기본 v2.4 · 릴리스 3 · `20261208_00~03` | [DB CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49117712343) · [DB CD](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49117712409) · [서명 매니페스트](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49118091656) · [독립 실행 승인](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49118231947) · [독립 검토 및 결과 서명](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49198899434) | `d75732b`의 SQL 네 건이 DB01 팀 개발 DB에 각 1회 적용됐습니다. 기존 데이터·권한·체크섬 검증 후 DB01에 서명 영수증을 등록해 저널 `DEPLOYED`를 확인했습니다. 영수증 워크플로의 보호 ref SHA는 `994adda3`입니다. [최종 적용 기록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139#issuecomment-7685925528) |
| 가드 보정 v2.4.1 · 릴리스 4 · `20261208_04` | [GitHub PR #176 — fix(db): v2.4 PIPE 가드 보정 증분 20261208_04](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/176) · [서명 매니페스트](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209778429) · [독립 실행 승인](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692) | `f3ab444` 병합 완료. 이 배치는 `20261208_04` 한 건만 선택합니다. Environment 승인 이력이 있지만 승인 문서 발행 성공·현장 적용·등록 영수증은 확인되지 않았습니다. |
| 후속 검수·복원·설정 증분과 이관 | [DBA 확정 순서](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139#issuecomment-7672704353) · [APP·PIPE 계약 리허설 GitHub PR #177 — infra(ci): v2.4 후속 증분 권한과 APP 설정 리허설](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/177) | 후보별 격리 증빙과 현장 실행을 구분합니다. 별도 승인·증분 적용 이력·서명 영수증이 필요합니다. |

### 릴리스 4를 다시 확인할 때

- [독립 검토 기록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/176#issuecomment-7691156762)에서 대상은 `20261208_04` 1건입니다. 선행 릴리스 3과 매니페스트를 연결했습니다. 기본 4건은 다시 실행하지 않습니다.
- 2026-12-15 00:19 UTC 조회에서 [시도 1](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/attempts/1)의 사전 검사와 Environment 승인을 확인했습니다. [authorize](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/job/151387166452)는 Database CI `49209434157`의 작업 목록을 조회하다 30초 시간 초과로 실패했습니다. [시도 2](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/attempts/2)는 preflight·authorize 모두 `skipped`입니다. 실행의 아티팩트 목록은 0건이었습니다. 이 결과만으로 SQL의 실행 여부를 판단할 수 없습니다.
- 다음 변경 창에서 담당자는 실행 번호·시도별 결과, 발행한 승인 문서의 서명과 2시간 유효기간, 대상 DB 이력과 미완료 저널부터 대조합니다. 확인 전 전환을 보류합니다. 적용 전 새 백업·격리 복원과 소유권 점검, 적용 후 실제 결과의 독립 검토·서명, DB01 등록과 `DEPLOYED` 확인이 필요합니다.
- [04 격리 시험](isolated-checks.md)은 합성 DB에 가드까지 로드했습니다. 목표 환경의 `20261209_01` 검수, `20261209_02` 복원 결과, `20261209_03` 설정 및 `20261210_01` 지정 검수자 이력·영수증은 각각 별도 확인 대상입니다.

기본 v2.4 적용과 영수증 등록의 완료 범위는 DB01입니다. APP·PIPE의 배포 가능 여부는 이미지가 실제로 선언한 DB 버전·기능, DB의 성공 이력·역할, 승인 Digest와 준비 상태로 판정합니다. [서버 전환 절차](deployment.md).

## 개발자가 변경을 제출할 때

1. [버전 디렉터리](../infra/database/migrations/v2.1/)에 마지막 버전보다 큰 `YYYYMMDD_NN_설명.sql`을 추가합니다. 설명에는 영문 소문자·숫자·밑줄을 사용하고 UTF-8과 LF 줄바꿈을 지킵니다. 이미 병합한 SQL을 수정·삭제·이름 변경하면 이력 검증이 실패합니다.
2. [계약 시험](../infra/database/tests/contracts/)에 같은 버전의 `YYYYMMDD_NN.sh`를 추가합니다. 서비스 역할별 접수·게시 성공과 승인되지 않은 동작의 거부를 확인합니다. 기존 행과 데이터가 보존돼야 합니다.
3. PR에 대상, 선행 버전, APP·PIPE 호환 여부, 서비스 영향, 복구 계획을 적습니다. Plane 업무 키와 연동 표식은 [기존 DB 작성 규칙](../infra/database/db-cicd.md)을 따릅니다. 열 삭제·이름 변경, 대량 데이터 보정, 역할 변경은 별도 검토 절차로 분리합니다.
4. [Database CI](../.github/workflows/database-ci.yml)의 계획 검사와 폐기 가능한 PostgreSQL 리허설을 확인합니다. 실제 팀 DB나 운영 DB에서 리허설 스크립트를 실행하지 않습니다.

## 일반 증분과 v2.3 전용 절차

v2.3 전용 절차는 아래 역사적 실행의 근거입니다. v2.4 계열의 현재 경로는 [DB01 증분 릴리스 계약](../infra/release/README.md#db01-증분-릴리스)을 사용합니다. 실행 승인과 결과 서명은 각각 GitHub Environment의 독립 검토 단계입니다. 서명은 지정 워크플로·저장소·ref·source SHA에 묶이고, DB01 등록은 실제 마이그레이션 순서·체크섬·대상·이력과 서명 영수증이 일치할 때만 저널을 종결합니다.

| 단계 | 일반 증분 | 검토된 v2.3 단독 적용 |
| --- | --- | --- |
| 병합 후 | [Database CD](../.github/workflows/database-cd.yml)에서 신규 SQL 순서와 정책을 확인하고 적격 후보를 격리 검증 | 검토한 v2.2·v2.3 두 파일과 체크섬을 다시 검사하고 같은 커밋에 대한 증빙 발행 |
| 대상 선정 | [로컬 Pull 서비스](../infra/database/pull-migrations.py)가 활성화되어 있고 등록 대상, 승인, CI·CD, 복구 상태 및 훅이 유효해야 미적용분 선택 | v2.2 선행 이력과 서명 영수증을 확인하고 `20261203_01` 한 건만 선택. 전용 실행기는 타이머가 중지·비활성 상태인지 확인 |
| 적용 | 백업·격리 복원·기존 행 대조 후 트랜잭션으로 적용하고 사후 검사 | 독립 승인과 저널을 추가로 검증하고 전용 유지보수 검사 후 적용 |
| 완료 확인 | 서비스 로그, 마이그레이션 이력, 실제 서비스 점검 | 현장 결과 대조 후 독립적으로 영수증 서명, DB01에서 검증·등록하고 저널 확인 |

[릴리스 정책](../infra/database/release_policy.py)은 일반 경로에서 v2.2와 v2.3을 보류합니다. 위 전용 경로는 검토한 문서·순서·체크섬에만 유효합니다. 후속 버전에 이 절차나 승인 기록을 그대로 재사용할 수 없습니다.

## 누가 승인하고 누가 실행하나요?

| 역할 | 확인할 내용 |
| --- | --- |
| 변경 작성자와 PR 리뷰어 | SQL과 검증 방법, 최신 커밋, 기존 서비스 호환성, 복구 계획 검토 |
| 릴리스 요청자 | 보호된 `dev`의 커밋, 선행 결과, 매니페스트와 대상 확인 후 승인 요청 |
| GitHub Environment 승인자 | 해당 실행의 요청자·재실행자와 다른 등록 검토자가 대상과 근거를 확인. 실행과 결과 서명을 각각 검토 |
| DB01 운영 담당자 | 현장 권한으로 등록 대상과 선행 저널, 백업·복원, DB 적용 및 실제 결과 확인 |

GitHub 저장소 관리자 권한, 배포 환경의 검토자 지정, DB01 운영 권한은 별도로 관리됩니다. v2.3에도 `teamdev-db-v22-execution` 환경을 사용합니다. [검증 코드](../infra/release/publish_teamdev_v22.py)는 자기 승인과 관리자 우회를 허용하지 않으며, 실행 승인 문서의 유효기간은 발행 후 2시간입니다.

## 12월 10일 v2.3 실행 기록을 읽는 법

아래 번호는 완료된 실행을 추적하기 위한 사례입니다. 새 배포에 복사하거나 성공한 SQL을 다시 실행하지 않습니다.

| 순서 | 기록 | 확인할 연결 관계 |
| --- | --- | --- |
| 1 | [v2.2 결과 서명 · 48495695591](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695591) | 선행 버전이 성공했고 대상·체크섬·저널이 일치하는지 확인 |
| 2 | [DB CI · 48495695497](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695497) 및 [DB CD · 48495695495](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695495) | 같은 `dev` SHA의 필수 검사와 기존 묶음의 재검증 성공 |
| 3 | [매니페스트 발행 · 48501144275](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48501144275) | [발행 워크플로](../.github/workflows/release.yml)의 `receipt_run`에는 선행 v2.2 영수증 실행 ID 사용 |
| 4 | [실행 승인 · 48501317122](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48501317122) | [승인 워크플로](../.github/workflows/release-approval.yml)에도 같은 선행 영수증 ID 사용. 독립 승인과 매니페스트 해시 확인 |
| 5 | [DB01 적용 절차](../infra/release/teamdev-db-v23.md) | 운영 담당자가 서명 문서와 선행 저널, 대상 식별, 백업·복원, 적용 결과 확인 |
| 6 | [v2.3 결과 서명 · 48505274820](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48505274820) | [결과 서명 워크플로](../.github/workflows/release-receipts.yml)의 `manifest_run`은 3단계 발행 ID. 현장 결과와 매니페스트를 대조해 별도 승인 |
| 7 | [DB01 영수증 등록](../infra/database/register-db-receipt.py) | 서명·이력의 버전, 파일명, 체크섬, 커밋, 결과와 복구 표식을 대조한 후 로컬 저널 종결 확인 |

2단계 검증은 선행 영수증 발행과 병행할 수 있습니다. 3단계부터 선행 증빙이 필요합니다. [PR #155 · 기본 브랜치에 DB 릴리스 워크플로 등록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/155)으로 수동 실행 정의가 `main`에 등록됐습니다. DB 발행·승인·결과 서명의 실행 대상은 보호된 `dev`입니다.

[v2.3 유지보수 검사](../infra/database/service-checks-v23.py)는 사용 중인 다른 연결이 없는 팀 개발 DB에서 접속 제한, 큐, 스키마와 역할 권한을 확인합니다. 실제 APP 로그인과 PIPE 게시 시험은 [별도 점검](deployment.md)으로 남깁니다.

## 실패하면 어디서 멈추나요?

- **적용 전**에 승인, SHA, 체크섬, 복원 또는 선행 계약이 맞지 않으면 해당 배포를 보류합니다. 원인을 확인한 뒤 유효한 증빙을 준비합니다.
- **커밋 결과가 불명확하거나 사후 검사에 실패**하면 `recovery-required`와 저널을 보존합니다. 추가 적용과 의존 서비스 전환을 보류하고 실제 이력·스키마·권한을 대조합니다.
- **이미 커밋된 변경**은 Git 되돌리기만으로 복원되지 않습니다. DBA가 백업 이후 데이터의 보존 방법을 검토하고 격리 복원본 검증 후 전진 수정 또는 복구를 선택합니다. [백업 및 복구 상세](../infra/database/db-cicd.md)
