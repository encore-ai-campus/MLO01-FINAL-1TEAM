# Environment 승인과 배포 결과 알림

[Issue #181 — feat: GitHub Environment 배포 승인·실행 상태 Discord 알림](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/181) · Plane MLO01FINAL-148

[알림 워크플로](../../.github/workflows/discord-deployment.yml)는 기본 브랜치 `main`에 반영된 이후부터 동작한다. `dev` 병합만으로는 활성화되지 않는다. 기존의 독립 리뷰, 관리자 승인 및 `dev` → `main` 반영 절차를 따른다. 배포 워크플로에서 이 알림을 호출하지 않는다. 알림 오류는 별도 Actions 실행에 남는다.

## 감시 범위

2026-12-14 기준으로 `release-approval.yml`, `release-receipts.yml`, `release.yml`, `monitoring-cd.yml`의 내용은 두 브랜치에서 같다. `database-cd.yml`은 `dev`에만 있다. Environment `teamdev-db-v22-execution`은 `dev` 브랜치에만 배포를 허용하며 검토자는 `rlaskaehd`이고 자체 승인을 차단한다. 다음 표의 실행 이름 또는 작업 이름이 바뀌면 알림 워크플로와 [실행 범위 설정](../../.github/scripts/discord_deployment.py)을 함께 점검한다.

| 워크플로 | 브랜치 및 작업 | 알림 대상 |
|---|---|---|
| Approve DB01 migration execution | dev · authorize | Environment 승인과 실행 승인서 발행 결과 |
| Sign reviewed DB01 result receipt | dev · issue | Environment 승인과 결과 영수증 서명 결과 |
| Publish DB01 migration manifest | dev · publish | 매니페스트 발행 결과 |
| Database CD | dev · verify 또는 revalidate | 변경 또는 재검증이 있는 경우의 검증 결과 |
| MON01 모니터링 배포 | main · deploy | 실제 배포 결과 |

DB01 작업 성공은 표에 명시한 문서 발행·서명·검증 단계까지를 의미한다. 실제 DB 적용 여부는 기존 서명된 결과와 실행 감사 기록으로 확인한다. 사전 검사 실패는 구분해서 알린다. 단순 취소, 건너뛴 작업, 변경 없는 Database CD 성공은 배포 결과에서 제외한다.

## 이벤트 판정

GitHub의 [deployment_review 웹훅](https://docs.github.com/en/webhooks/webhook-events-and-payloads#deployment_review)은 GitHub App 구독이 필요하다. [deployment_status](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#deployment_status)만으로는 승인자나 거부 사유를 판단하기 어렵다. 새 앱이나 외부 수신 서버 없이 [workflow_run](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)과 읽기 전용 REST API를 사용한다.

1. `requested`에서 보호된 두 실행의 [승인 대기 목록](https://docs.github.com/en/rest/actions/workflow-runs#get-pending-deployments-for-a-workflow-run)을 확인한다. 대기가 나타나면 검토자에게 한 번 알린다. 요청 발송 직전에 이미 대기가 해소됐으면 요청 카드는 건너뛴다.
2. [Environment 검토 이력](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run)을 15초 간격으로 조회한다. 승인·거부가 관찰되면 전송 키를 저장하고 바로 발송한다. 실행자와 승인자는 다를 수 있다. 김남동(`rlaskaehd`)이 승인한 경우에만 승인 카드에서 관리자 신성민(`gururr-lab`)을 멘션한다.
3. `completed`에서 누락된 결정을 다시 조회한다. 늦게 기록되는 이력을 위해 즉시, 3초, 9초, 18초 경과 시점에 확인한다. 취소된 실행도 이력을 확인하되 명시적인 거부 기록이 없으면 거부로 간주하지 않는다.
4. 독립된 `result` 작업에서 [해당 시도의 작업 목록](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt)으로 배포 결과를 판정한다. 거부를 실패로 중복 발송하지 않는다. 승인 후 작업이 실패하면 승인과 실패를 각각 알린다. 성공·실패 카드는 채널로만 보낸다. 두 경로는 병렬이므로 짧은 작업은 수신 순서가 바뀔 수 있다.
5. 시간은 [배포 상태](https://docs.github.com/en/rest/deployments/statuses#list-deployment-statuses)에서 같은 실행의 첫 `waiting.created_at`, 검토 이력의 `submitted_at`이 있는 경우 그 값, 작업의 `completed_at` 순으로 각 이벤트에 맞게 선택한다. 시각이 없거나 시간대가 모호하면 감지 시각으로 명시한다. 카드의 이벤트 오른쪽에 `YYYY-MM-DD HH:mm:ss KST`로 표시한다. 승인 코멘트가 팀 채널에 표시되므로 민감한 정보를 쓰지 않는다.

## 지연 목표와 감시 복구

- 승인 또는 거부부터 Discord 전송까지 30초 이내가 목표다. 정상 감시 중 조회 간격은 15초다. 검토 이력 반영, 러너 시작, API 제한, 발송 키 저장, Discord 응답에는 추가 시간이 든다. `SENT`의 `detection_to_ack_ms`는 감지 후 응답까지의 시간이다. 승인 원본 시각이 없는 경우 총지연은 별도의 승인 증빙과 대조한다.
- [GitHub 제한](https://docs.github.com/en/actions/reference/limits)에 따라 한 감시 작업은 5시간을 사용한다. 매시 7·22·37·52분에 대기·실행 중인 보호 작업을 확인한다. 감시자가 없거나 감시 시작 후 4시간 30분이 지난 경우 같은 동시성 그룹에 후속 감시를 넣는다. 알림 작업 중단, 취소, 시간 초과 후에도 새 감시자가 현재 상태를 다시 읽는다. 최근 1시간 안에 갱신된 보호 워크플로별 종료 실행 최대 100건에서 미발송 결정도 확인한다. 알림 워크플로 설치 전 종료 기록은 제외한다.
- 감시에는 GitHub 호스팅 러너 시간이 들며 정기 검색은 하루 96회다. [조건부 요청](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests)으로 조회를 줄인다. 응답상 남은 요청량이 150건 미만이면 알림 작업을 중단하여 저장소의 다른 작업에 여유를 남긴다. 반복 장애 시 감시 잠금을 해제하고 다음 검색 또는 종료 이벤트로 복구한다.
- [예약 실행](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) 지연·누락, 러너 교체, API 장애 시 30초를 초과할 수 있다. 지속적인 저지연이 필요하면 별도 승인 후 GitHub App의 `deployment_review`와 상시 실행 수신 서버, 내구성 있는 처리 기록을 사용한다. 현재 구성에는 새 앱이나 서버가 없다.

## 격리와 중복 방지

- 기본 브랜치의 알림 코드만 실행한다. 원본 실행의 코드·캐시·산출물을 내려받지 않는다. GitHub 토큰은 `contents`, `actions`, `deployments` 읽기 권한만 사용한다. 기존 `DISCORD_USER_MAP`과 `DISCORD_WEBHOOK_URL`은 발송 단계에서만 참조한다.
- 원본 실행 ID와 시도 번호별로 알림을 [직렬화](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#concurrency)한다. 발송 직전에 요청·결정·결과별 키를 Actions 아티팩트로 보관한다. 키에는 코멘트·자격 증명이 들어가지 않는다. [동일 이름의 기존 기록](https://docs.github.com/en/rest/actions/artifacts#list-artifacts-for-a-repository)을 확인해 같은 단계의 재처리를 차단한다. 보존 요청 기간은 30일이며 저장소 정책 또는 삭제에 따라 짧아질 수 있다. 실시간·예약·종료 경로에서 결정 키를 공유한다. 알림 재실행에서도 이미 예약한 키는 건너뛴다. 보호된 실행은 기존 정책대로 첫 시도만 승인 가능하다. 원본 재실행에서는 첫 시도의 미발송 결정만 복구하고 과거 승인을 새로운 시도에 귀속하지 않는다.
- Discord `wait=true` 응답의 메시지 ID와 허용한 멘션을 검증한다. 응답 유실이나 키 저장 이후 장애에는 누락 가능성이 있다. 같은 POST를 자동 재시도하지 않는다. 알림 실행의 `SENT`, `FAILED`, `SKIPPED` 및 Discord 수신 내역과 원본 run ID를 대조한다. 알림을 복구하려고 배포 재실행이나 재승인을 하지 않는다.
- 운영 반영 후 자연 발생한 실행에서 원본 시각·멘션·코멘트·링크·수신 건수를 확인한다. 운영 채널에 테스트 메시지를 보내지 않는다. 문제가 생기면 관리자 승인으로 알림 변경만 되돌리는 PR을 사용한다. 배포 보호 규칙과 DB 롤백 절차는 그대로 유지한다.

## 로컬 회귀 검사

```sh
python3 -m unittest discover -s .github/tests -p 'test_discord_*.py' -v
```
