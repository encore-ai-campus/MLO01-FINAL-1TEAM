# Environment 승인과 배포 결과 알림

[Issue #181 — feat: GitHub Environment 배포 승인·실행 상태 Discord 알림](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/181) · Plane MLO01FINAL-148

[알림 워크플로](../../.github/workflows/discord-deployment.yml)는 기본 브랜치 `main`에 반영된 이후부터 동작한다. `dev` 병합만으로는 활성화되지 않는다. 기존의 독립 리뷰, 관리자 승인 및 `dev` → `main` 반영 절차를 따른다. 배포 워크플로에서 이 알림을 호출하지 않는다. 알림 오류는 별도 Actions 실행에 남는다.

[담당자 분배](discord-channels.md)를 승인 후 활성화하면 승인 요청은 지정 검토자에게, 승인·거부와 실행 결과는 해당 시도의 요청자(`triggering_actor`, 없으면 `actor`)와 관리자에게 전달한다. 공용 기록은 한 건으로 유지한다. 비활성화하면 새 실행부터 공용 알림 정책으로 복귀하며 기존 발송 키와 영수증을 보존한다.

main 대상 PR의 알림 CI는 보호 dev의 워크플로 정의를 `dev-contract/.github/workflows`에서 텍스트로만 읽는다. 로컬에서 main 시험을 재현할 때도 이 위치에 dev 정의를 준비하고 `GITHUB_BASE_REF=main`으로 실행한다. 정의가 없거나 작업 이름이나 승인 환경이 달라지면 검사가 실패한다.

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
2. [Environment 검토 이력](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run)을 15초 간격으로 조회한다. 승인·거부가 관찰되면 전송 키를 저장하고 바로 발송한다. 실행자와 승인자는 다를 수 있다. 기본 공용 모드에서는 김남동(`rlaskaehd`)이 승인한 경우에만 승인 카드에서 관리자 신성민(`gururr-lab`)을 멘션한다.
3. `completed`에서 누락된 결정을 다시 조회한다. 늦게 기록되는 이력을 위해 즉시, 3초, 9초, 18초 경과 시점에 확인한다. 취소된 실행도 이력을 확인하되 명시적인 거부 기록이 없으면 거부로 간주하지 않는다.
4. 독립된 `result` 작업에서 [해당 시도의 작업 목록](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt)으로 배포 결과를 판정한다. 거부를 실패로 중복 발송하지 않는다. 승인 후 작업이 실패하면 승인과 실패를 각각 알린다. 성공·실패 카드는 채널로만 보낸다. 두 경로는 병렬이므로 짧은 작업은 수신 순서가 바뀔 수 있다.
5. 시간은 [배포 상태](https://docs.github.com/en/rest/deployments/statuses#list-deployment-statuses)에서 같은 실행의 첫 `waiting.created_at`, 검토 이력의 `submitted_at`이 있는 경우 그 값, 작업의 `completed_at` 순으로 각 이벤트에 맞게 선택한다. 시각이 없거나 시간대가 모호하면 감지 시각으로 명시한다. 카드의 이벤트 오른쪽에 `YYYY-MM-DD HH:mm:ss KST`로 표시한다. 승인 코멘트가 팀 채널에 표시되므로 민감한 정보를 쓰지 않는다.

## 지연 목표와 감시 복구

- 승인 또는 거부부터 Discord 전송까지 30초 이내가 목표다. 정상 감시 중 조회 간격은 15초다. 검토 이력 반영, 러너 시작, API 제한, 발송 키 저장, Discord 응답에는 추가 시간이 든다. `SENT`의 `detection_to_ack_ms`는 감지 후 응답까지의 시간이다. 승인 원본 시각이 없는 경우 총지연은 별도의 승인 증빙과 대조한다.
- [GitHub 제한](https://docs.github.com/en/actions/reference/limits)에 따라 한 감시 작업은 5시간을 사용한다. 매시 7·22·37·52분에 대기·실행 중인 보호 작업을 확인한다. 감시자가 없거나 감시 시작 후 4시간 30분이 지난 경우 같은 동시성 그룹에 후속 감시를 넣는다. 알림 작업 중단, 취소, 시간 초과 후에도 새 감시자가 현재 상태를 다시 읽는다. 최근 1시간 안에 갱신된 완료 시도에서 보호된 2종의 결정과 전체 5종의 성공·실패를 각각 확인한다. 장시간 장애나 조회 범위를 벗어난 실행은 수동 대조가 필요하다. 알림 워크플로 설치 전 종료 기록은 제외한다.
- [워크플로 실행 목록](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-workflow)은 최신 시도만 반환한다. 완료 상태나 생성일로 검색을 좁히면 실행 중인 재시도나 늦게 재실행된 건이 빠질 수 있다. 브랜치별 100건씩 최대 10페이지를 확인하고 같은 실행 ID를 한 번만 처리한다. GitHub의 필터 검색 한도 1,000건 밖은 수동 대조 대상이다.
- [이전 실행 시도](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run-attempt)는 최신 번호에서 거꾸로 조회한다. 각 시도의 updated_at으로 복구 기간을 판단하며 만료된 시도에서 멈춘다. 확인된 완료 시도만 실행 ID·시도 번호·단계 키로 대조한다. 예를 들어 MON01의 1차 실패와 2차 성공은 별개다. 2차가 실행 중이어도 1차를 복구한다. 이전 시도 또는 작업 목록 조회가 일시적으로 실패하면 해당 시도는 다음 검색으로 보류한다. 보호된 DB 워크플로는 첫 시도만 복구하며 실행 단위의 승인·거부를 후속 시도에 연결하지 않는다.
- 감시에는 GitHub 호스팅 러너 시간이 들며 정기 검색은 하루 96회다. [조건부 요청](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests)으로 조회를 줄인다. 응답상 남은 요청량이 150건 미만이면 알림 작업을 중단하여 저장소의 다른 작업에 여유를 남긴다. 반복 장애 시 감시 잠금을 해제하고 다음 검색 또는 종료 이벤트로 복구한다.
- [예약 실행](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) 지연·누락, 러너 교체, API 장애 시 30초를 초과할 수 있다. 지속적인 저지연이 필요하면 별도 승인 후 GitHub App의 `deployment_review`와 상시 실행 수신 서버, 내구성 있는 처리 기록을 사용한다. 현재 구성에는 새 앱이나 서버가 없다.

## 격리와 중복 방지

- 기본 브랜치의 알림 코드만 실행한다. 원본 실행의 코드·캐시·산출물을 내려받지 않는다. GitHub 토큰은 `contents`, `actions`, `deployments` 읽기 권한만 사용한다. 기존 `DISCORD_USER_MAP`과 `DISCORD_WEBHOOK_URL`은 발송 단계에서만 참조한다.
- 원본 실행 ID·시도·단계별로 [직렬화](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#concurrency)한다. 실시간·종료·예약 경로가 같은 키를 사용한다. 보호된 실행은 첫 시도만 승인 가능하며 재실행에 과거 승인을 귀속하지 않는다. [예약 아티팩트](https://docs.github.com/en/rest/actions/artifacts#list-artifacts-for-a-repository)와 같은 알림 실행의 예약 ID에 연결된 결과 기록만 신뢰한다. 키·상태·재시도 가능 시각만 저장한다. 보존 요청은 30일이다. 만료·삭제 후 중복 방지를 보장할 수 없으므로 기록 삭제나 오래된 실행의 임의 재실행을 피한다.

| 상태 | 판단과 처리 |
|---|---|
| PENDING | 최초 예약 전에는 발송 가능하다. 예약 후 처리 중인 건은 다른 경로에서 발송하지 않는다. |
| SENT | Discord wait=true 응답의 메시지 ID를 확인했다. 멘션 불일치는 작업 오류를 남기되 이미 생성된 메시지는 재전송하지 않는다. |
| FAILED | POST 전 준비 오류, DNS 조회 실패·연결 거절 또는 명시적 HTTP 거절만 해당한다. [429의 Retry-After](https://docs.discord.com/developers/topics/rate-limits)를 지키며 값이 유효하지 않으면 15분 이상 기다린다. 이후 동일 키를 검사할 때만 새 예약으로 최대 2회 더 시도한다. |
| UNKNOWN | POST 타임아웃, 응답 유실, 5xx, 모순된 기록, 종료 후 결과 기록 유실 등은 자동 재전송하지 않는다. |
| RESOLVED | 발송 직전 해소된 승인 요청은 생략한다. |

- 거부 이력 반영 전에는 보호된 단계의 실패 판정을 보류한다. 보호 단계에 도달하지 못한 사전 검사 실패만 별도로 알린다. 이후 이력이 거부로 확인되면 결정 카드만 발송한다.
- 장애 시 알림 실행 로그, 키와 결과, 원본 run ID, Discord 수신 기록을 대조한다. 미발송이 확정되고 원인이 해소된 건은 다음 검색 또는 해당 **알림** 실행 재처리에서 복구한다. 승인 요청은 여전히 대기 중이어야 하며 기존 감시가 종료될 때까지 재처리가 지연될 수 있다. 결과 불명과 시도 소진은 운영자 확인이 필요하다. 배포 재실행·재승인으로 복구하지 않는다.

## 알림 전용 러너와 REST 요청량 추정

2026-11-14~12-13 KST 30일간 생성된 원본 실행을 현재 파일 기준으로 집계했다. 승인서 4건, 영수증 2건, 매니페스트 3건, Database CD 29건, MON01 1건으로 총 39건이다. 보호된 6건의 첫 waiting부터 다음 큐 진입 또는 종료까지 중복 상태를 제거한 대기 시간은 각각 [41,439](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49118231947), [144](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48505274820), [615](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48501317122), [129](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695591), [396](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48484276475), [1,823](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48478006796)초다. 취소까지 포함해 44,546초다. 아래는 같은 분포를 가정한 예상치로, 알림 운영 실측과 구분한다.

| 구간 | 30일 가정 | 점유 시간 | 작업별 분 올림 |
|---|---|---:|---:|
| 예약 검색 | 96회/일 × 30일 × 10초 | 480분 | 2,880분 |
| 결과 검사와 종료 시 결정 확인 | (39 + 6)건 × 20초 | 15분 | 45분 |
| 실시간 감시 | 5시간씩 분할한 8건, 대기 44,546초 + 각 60초 준비 | 750.43분 | 754분 |
| 합계 | 2,933개 작업 | 1,245.43분(20.76시간) | 3,679분 |

현재 [공개 저장소 표준 호스팅 러너](https://docs.github.com/en/billing/concepts/product-billing/github-actions)는 월 $0이다. 비교용으로 비공개 Linux x64 2코어에 [작업별 분 올림과 단가](https://docs.github.com/en/billing/reference/actions-runner-pricing)를 적용하면 무료 제공량 차감 전 3,679 × $0.006 ≈ $22.07이다. 원본 배포, PR CI, 저장 공간, 추가 복구·재시도 비용은 제외했다. 대기가 하루 늘면 약 1,440분과 교대 비용이 추가된다.

- 기본 검색은 대기·실행 목록 2회, 설치 시각 1회, 상태 필터 없는 목록 5회로 8 × 2,880 = 23,040 GET이다. 2026-12-14 조회한 대상 목록은 각각 5·4·4·33·1건이고 모두 첫 시도여서 이번 보완으로 늘어난 기본 요청은 0건이다.
- 추가 페이지당 GET 1회, 조회한 이전 시도당 1회가 든다. 만료 경계 확인도 포함한다. 예를 들어 미발송 MON01 1차 실패와 최신 2차 성공이 모두 기간 안에 있으면 기존 대비 검색당 3회(이전 시도·발송 키·작업 목록) 추가된다. 1차 발송 기록이 있으면 4회(이전 시도·키·소유 실행·결과 기록) 추가된다. 검색 4회 중 첫 회 복구 후 3회 발송 완료라면 3 + 4 × 3 = 15회다. 별도 복구 작업에서 다시 읽는 시도·키·작업 목록 3회, 실패 재시도와 API 오류는 별도다.
- 승인 대기 1건당 시간당 이력 240회와 실행 상태 60회를 조회한다. 각 대기의 15초 단위 올림 합 2,972회, 60초 단위 올림 합 746회, 마지막 이력 조회 6회를 합하면 약 3,724회다. 사전 검사 중에는 대기·이력·상태를 합해 시간당 최대 약 540회다.
- 기본 검색과 승인 대기 합계는 월 약 26,764회다. 예를 들어 완료 후 4번씩 결과 기록 확인 39 × 4 × 3회, 보호된 결정 확인 6 × 4 × 4회, 활성 감시 확인 50 × 2회를 더하면 약 27,428회다. 미발송 건의 작업 목록 조회, 사전 검사, 교대, 페이지 수, 재시도로 변동한다. Discord POST와 Actions 내부 통신은 제외했다.
- [기본 GITHUB_TOKEN 한도](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)는 저장소당 시간당 1,000회다. 동시 대기 3건이면 기본 감시만 약 900회에 이르므로 잔여량 보호에 따라 감시 공백이 생길 수 있다. 인증된 조건부 304 응답도 물리 요청량에 포함했으며 기본 한도에서는 제외된다.

| 구조 | 비용과 지연 | 운영 조건 |
|---|---|---|
| 현재 Actions + REST | 위 산정치, 정상 시 15초 조회 | 러너 교대, 예약 지연, 공유 API 한도, 아티팩트 보존에 의존 |
| MON01 상시 감시 | 전용 Actions 시간 0분, 15초마다 전체 탐색 1회만 해도 월 172,800 GET + 활성 감시 | 서버 여유 용량과 상시 인증, 감시 장애 탐지·재시작, 영속 기록 필요 |
| GitHub App 웹훅 | 전용 Actions 시간 0분, 기본 주기 조회 0회, 이벤트별 보강·복구 조회 및 수신 서버 비용 | deployment_review와 workflow_run 구독, 서명 검증, 전달 ID·업무 키 중복 처리, 누락 대사 필요 |

두 대안의 서버 비용은 배치 위치와 가용 용량에 따라 달라진다. 이번 변경은 Actions 방식을 유지한다. 관리자 승인 없이 MON01 서비스나 GitHub App을 설치하지 않는다.

## 운영 검증과 롤백

- main 반영 뒤 자연 발생한 승인·거부의 원본 시각과 Discord 메시지 생성 시각을 같은 시간대로 맞춰 차이를 기록한다. 원본 시각이 없으면 승인자 측 증빙을 사용하고, 증빙도 없으면 측정 불가로 기록한다. 감지부터 응답까지의 시간은 별도 지표다. 건별 30초 초과 여부, 표본 수, 누락·중복, 충분한 표본의 p95를 Plane에 기록한다.
- 운영 반영 후 자연 발생한 실행에서 원본 시각·멘션·코멘트·링크·수신 건수를 확인한다. 운영 채널에 테스트 메시지를 보내지 않는다. 문제가 생기면 관리자 승인으로 알림 변경만 되돌리는 PR을 사용한다. 배포 보호 규칙과 DB 롤백 절차는 그대로 유지한다.

## 로컬 회귀 검사

```sh
python3 -m unittest discover -s .github/tests -p 'test_discord_*.py' -v
```
