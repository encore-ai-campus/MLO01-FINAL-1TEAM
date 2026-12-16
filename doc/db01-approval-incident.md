# DB01 릴리스 4 승인 장애와 복구 판단

[배포 가이드의 DB 기록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/blob/7cebc3deaedb6ffe71f9299b0d937094832dd99f/doc/database.md)은 당시 관찰이다. 이 문서는 [#190 · 독립 변경과 시간 초과 보완](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/190) 이후의 판단을 덧붙인다. [전체 PR 분류](release-review-04.md) · [격리 검증과 STORE01 검토](verification-04.md)

## 시간순 증거

| 2026-12-15 KST | 확인한 사건 | 해석 |
| --- | --- | --- |
| 이전 기준 | [릴리스 3 등록 기록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139#issuecomment-7685925528)과 [서명 영수증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49198899434) | 기본 v2.4 `20261208_00~03` 적용 후 DB01 저널 `DEPLOYED` |
| 08:58:52 | [#176의 가드 보정](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/176) 한 건 `20261208_04`, [기존 매니페스트](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209778429)와 [승인 1차](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/attempts/1) 모두 `f3ab444`. Environment 승인 후 `db01-authorization` 업로드 완료. 아티팩트 ID `16824024523` | 승인 파일이 만들어졌다. ZIP 다이제스트와 승인 대상 커밋은 서로 다른 값이다. |
| 08:59:22 | [authorize 작업 로그](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/job/151387166452)에서 업로드 **후** 적격성 재확인 중 [Database CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209434157) 첫 시도의 작업 목록 조회가 30초 초과. 종료 코드 1 | 업로드 성공에도 승인 워크플로는 실패했다. 나중에 목록이 비어 있어도 최초 업로드 실패나 삭제 원인을 추정하지 않는다. |
| [동일 실행 2차](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/attempts/2) | [preflight](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/job/152137955481)와 [authorize](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692/job/152138041391)가 모두 생략됨 | [워크플로](../.github/workflows/release-approval.yml)는 보호된 `dev`의 `github.run_attempt == 1`을 요구한다. 선행 검사가 생략되면 승인 작업도 진행되지 않는다. |
| 10:45:02 | 운영 담당자의 병합 전 읽기 전용 대조 기록(MLO01FINAL-139). 최신 저널은 릴리스 3 `DEPLOYED`, 4의 매니페스트·승인서 및 `20261208_04` 이력 없음 | 이 시점에 릴리스 4 미적용. 진행 작업 0건, 복구·쓰기 제한 표식 없음. 04는 서버를 조작하지 않았다. |
| #190 병합 후 | [dev ad4c426](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/ad4c4264b7cbc98cd2fda00836a6a5c9470f6198)의 [DB CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49440952615)·[DB CD](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49440954850) 성공. [새 매니페스트](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49442136582)와 [새 독립 승인](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49442312839) 성공 | 정책 자체가 바뀌어 이전 서명 묶음을 교체했다. 승인 후의 실제 적용 여부는 아래 대조 결과를 따른다. |

**현장 대조 기준** · 11:02 KST 조회 시 새 승인까지 확인했다. 마지막 확인된 등록 영수증은 릴리스 3이다. 새 적용 이력·서명 결과·DB01 저널의 후속 기록을 확보하기 전까지 릴리스 4는 승인 이후 현장 상태 미확인이다.

## 세 커밋을 분리하는 방법

| 값 | 대조 대상 |
| --- | --- |
| 매니페스트 소스 M | 매니페스트를 발행한 커밋과 서명, SQL 순서·파일별 SHA-256·준비 SQL·적용 이력. 이전 매니페스트 해시와 직전 성공 영수증도 확인한다. |
| 승인 실행 A | 독립 승인 실행 요약의 40자리 커밋으로 승인서 서명을 확인한다. M과 다르면 [실행기](../infra/database/apply-db-release.py)에 `--authorization-sha`로 A를 명시한다. 승인 순번은 저널에서 읽는다. |
| 보호 dev 현재값 D | 검사하는 시점의 원격 SHA다. 첫 부모를 따라 M → A → D 순서여야 하며 같은 값도 가능하다. 백업·격리 복원 뒤 예약 직전에 재조회하고 검사 중 변경되면 보류한다. |

위 새 발행·승인의 M과 A는 모두 `ad4c4264b7cbc98cd2fda00836a6a5c9470f6198`이다. D는 매번 다시 읽는다. 실행 ID, 문서 바이트의 SHA-256, PR HEAD를 이 자리에 넣지 않는다.

## 어떤 변경이 DB 증빙을 유지하는가

- [판정 코드](../infra/release/db_revision.py)가 첫 부모의 각 단계에서 루트 `README.md`, 소문자 `doc/`·`docs/` 아래 `.md`, 명시한 Discord 경로 13개만 독립 변경으로 인정한다. 일반 파일(100644·100755)의 추가·수정·삭제와 이름 변경 양쪽을 확인한다. `infra/docs/`, 유사한 이름의 워크플로, 링크·서브모듈, 혼합 변경 및 되돌리기로 가린 범위 밖 변경은 제외한다. 첫 부모 이력이 불완전하거나 256단계 안에 기준을 확정할 수 없어도 보류한다.
- 마지막 실질 변경부터 M까지 시간순으로 검사한다. 여러 커밋의 단일 push라면 중간 SHA에 실행이 없을 수 있다. CI와 CD 실행 목록이 **둘 다 완전하고 비어 있는 경우만** 다음 후보로 이동한다. 최초 확인된 보호 push에서 필수 DB 검사와 실제 리허설 성공을 요구한다. 실패·진행 중·생략·한쪽 누락·불완전한 응답을 후속 성공으로 덮지 않는다.
- 이후 M·A·D의 DB CI 및 CD 변경 분류 성공을 확인한다. 독립 변경뿐인 별도 push에서 생략한 리허설은 이전의 유효한 리허설로 뒷받침해야 한다. [Database CD](../.github/workflows/database-cd.yml)는 한 push에 범위 밖 변경이 하나라도 있으면 새 리허설을 요구한다. #190 자체도 해당한다.
- [발행 검증](../infra/release/publish_teamdev_v22.py)은 GitHub 조회 시간 초과에 한해 남은 기한 안에서 한 번 재시도한다. 서명·승인·업로드·DB 적용의 자동 재시도는 없다.

## 실패 시 담당자가 선택할 절차

1. 재실행을 멈추고 실행 ID·시도·서명 주체·유효기간·릴리스와 승인 순번을 확보한다. 대상 DB 이력의 순서·체크섬·SHA, 마지막 저널과 보류·복구·쓰기 제한, 진행 작업, 설치본의 검토 버전을 읽기 전용으로 확인한다.
2. **미적용이 확실한 경우** M이 여전히 유효하고 승인 실행만 실패·만료했다면 유효한 매니페스트 실행 ID로 새 `workflow_dispatch`를 시작하고 새 독립 승인을 받는다. 기존 실행의 재시도는 사용하지 않는다. 검증 범위가 바뀌거나 M이 유효하지 않으면 먼저 새 보호 push의 검사·리허설을 확인하고 직전 등록 영수증을 연결해 매니페스트부터 다시 발행한다.
3. **불명·부분 적용 또는 DEPLOYING**이면 재적용과 일반 성공 서명을 중지한다. 표식을 유지하고 DB 관리자와 실제 커밋을 대조한다. [복구 규정](../infra/release/README.md)에 따라 `RECOVERY_REQUIRED`, 서명된 실제 이력 및 그 해시에 결합된 독립 복구 승인으로 저널을 조정한다. 앱 이미지를 되돌려도 SQL은 되돌아가지 않는다.
4. **적용 이력이 일치**하면 SQL을 반복하지 않는다. 실제 결과 관측 → 독립 검토·서명 → DB01 영수증 등록 → 해당 순번 `DEPLOYED` 확인 순으로 마친다. 결과 서명 실행 성공만으로 등록을 추정하지 않는다.
5. 새 적용은 별도 작업 창·관리자 허가와 새 백업·격리 복원·소유권·최종 검사를 거친다. 이미지 발행, 서비스 전환과 타이머 활성화는 별도 판단이다. 이전 이미지가 현재 DB 계약과 맞지 않으면 자동 롤백을 보류하고 호환 이미지와 복구 계획을 검토한다.
