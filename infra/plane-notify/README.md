# Plane → Discord 알림 서비스 (검토 후보)

## 목적과 범위

AGENT01에 기존 Plane·GitHub 동기화, Hermes 및 GitHub Actions와 독립된 프로세스로 구성한다.
Plane 또는 GitHub의 업무 상태, 배포 승인, PR, DB, 기존 웹훅·디스코드 비밀값을 변경하지 않는다.
실행 주체는 전용 systemd DynamicUser이고 수신기는 127.0.0.1:8766에만 바인딩한다.
외부 HTTPS 연결 경로는 별도 승인 및 기존 인프라와 충돌 여부 확인 후 구성한다.

| 알림 | 최초 지원 | 비고 |
|---|---|---|
| 새 티켓 | 레거시 issue/create 또는 v2 workitem.created | 기본 차단, 기존 Hermes 담당 |
| 새 티켓 댓글 | issue_comment/create 또는 workitem.comment.created | 본문 미전송, 업무 링크 |
| 새 페이지 | v2 page.created 또는 선택적 v2 API 120초 조회 | 실제 에디션에서 페이지 이벤트/API 확인 전 비활성화 |
| 상태 변경·수정·삭제 | 미적용 | 생성 이벤트만 집중 |

현재 사용 중인 Community UI에서 확인된 그룹은 Projects, Cycles, Work items, Modules, Work item comments이며 Pages 그룹은 없음.
기존 활성 웹훅의 소유·역할·정상 동작은 서비스 호스트에서 별도로 확인한다. 기존 웹훅을 재사용, 해제 또는 교체하지 않는다.
레거시 payload와 최신 v2 생성 이벤트를 모두 검사한다. 프로젝트·워크스페이스 UUID가 맞지 않으면 무시하고 HMAC-SHA256 검증 전에는 큐에 저장하지 않는다.

### Hermes와 알림 분담

기본 구독은 **Work item comments** 하나다. 신규 티켓과 담당자 변경 알림은 기존 Hermes에서 유지한다. 기존 웹훅이 댓글까지 발송하는지 확인한 후 구독을 시작한다.

| PLANE_TICKET_MODE | 신규 티켓 동작 | 적용 조건 |
|---|---|---|
| off (기본) | 수신 후 무시, 대기 중인 티켓 발송 차단 | 기존 발송 경로 유지 |
| archive | 공용 채널에만 1건 | 기존 공용 발송이 없을 때만 Work items 추가 구독 |
| full | 공용 및 검증된 개인 채널 | 기존 티켓 발송을 중단하고 이 서비스로 이관할 때만 사용 |

모드 변경 시 이미 처리된 건은 소급하지 않는다. 두 서비스 간에 중복을 대조할 공유 큐는 없으므로 동일한 알림을 양쪽에서 활성화하지 않는다.

공용 채널 후보는 기존 또는 새 Plane 전용 채널, 개인 채널은 실제 활성 담당자 채널을 확인 후 연결한다.
공용 채널에는 멘션 없이 1건, 확인된 담당자에게만 개인 채널 1건 및 멘션을 보낸다. 자기 댓글은 자기 멘션에서 제외한다.
개인 알림에는 읽기 전용 Plane API 키가 필요하다. 개인 전송 직전과 429 재시도마다 현재 담당자, Discord 웹훅의 실제 채널, 적용 중인 Plane 사용자와 Discord 사용자 매핑을 대기열에 저장한 값과 대조한다.
설정은 시작할 때 읽는다. 매핑 변경 전에 서비스를 정지하고 검증된 설정으로 다시 시작한다. 매핑이 다르거나 확인할 수 없으면 해당 개인 건만 HELD로 남긴다. 새 담당자에게 자동으로 돌려 보내지 않는다.
페이지에는 담당자 개념이 없어 공용에만 보낸다. 이벤트와 발생 일시(KST)를 같은 행에 표시한다.

### 정보보호 원칙

- 운영 전 Discord 각 채널의 열람자가 Plane 해당 프로젝트의 열람자 범위 내인지 관리자가 확인한다.
- 일반 알림은 이벤트 종류·시간·Plane 링크·확인된 티켓 번호만 포함한다.
  제목·댓글 본문·페이지 내용·작성자 개인정보는 보내거나 큐에 저장하지 않는다. 원문은 Plane 권한으로 확인한다.
- 비공개 또는 접근 상태를 알 수 없는 페이지는 발송하지 않는다.
- 실제 URL, webhook/API 비밀값, UUID와 사용자 매핑은 공개 저장소/PR/CI에 등록하지 않는다.
- 외부 HTTPS POST 수신 경로는 해당 경로만 전달하며, 요청 최대 크기 1MiB, 연결 제한, timeout 및 rate limit을 구성한다.
- 수신·발송 오류 로그에는 원문, 인증정보, Webhook URL을 기록하지 않는다.
- Discord Incoming Webhook인지 GET 메타데이터로 검증하고 채널 중복을 차단한다.
- API 및 Discord HTTP 리다이렉트는 금지한다.

## 사전 확인 및 설치 (운영 미실행)

1. AGENT01에 기존 서비스·포트·디스크·TLS·DNS·외부 송수신 현황을 읽기 전용 확인한다.
2. 기존 Plane webhook의 수신 서비스와 로그를 조사한다. 기존 설정에 변경 없음을 기록한다.
3. Plane workspace ID, project ID, slug, API base, 사용자 UUID와 Discord 채널 권한을 비공개 경로로 확인한다.
4. 실제 설치 버전과 레거시 생성 payload의 서명, 필드, API read-only key 권한을 확인한다.
5. 독립 검토 및 테스트 후 승인된 SHA에서 다음을 실행한다. 실제 env 파일 및 비밀값은 호스트 관리자만 작성한다.

```sh
python3 -B -m unittest discover -s infra/plane-notify -p 'test_*.py' -v
sudo install -d -m 0755 /opt/plane-notify
sudo install -m 0644 infra/plane-notify/relay.py /opt/plane-notify/relay.py
sudo install -d -m 0700 /etc/plane-notify
# Playbook: 기존 파일이 있으면 덮어쓰지 말고 먼저 백업 및 검토.
sudo test ! -e /etc/plane-notify/relay.env && \
  sudo install -m 0600 infra/plane-notify/relay.env.example /etc/plane-notify/relay.env
sudo install -m 0644 infra/plane-notify/plane-notify.service /etc/systemd/system/plane-notify.service
sudo systemctl daemon-reload
```

초기에는 환경 파일의 PLANE_AUDIENCE_VERIFIED=no, PLANE_TICKET_MODE=off, PLANE_PAGE_POLL=0, PLANE_PAGE_WEBHOOK=0을 유지하고 서비스 시작하지 않는다.
Discord incoming webhook을 준비하고 물리 채널 및 읽기 권한을 검증한다. 개인 라우트는 선택 사항이며 아래와 같은 형식으로 **로컬 파일에만** 작성한다.

```text
PLANE_MEMBER_ROUTES='{"00000000-0000-4000-8000-000000000001":{"webhook_env":"PLANE_DISCORD_PERSON_A","discord_id":"123456789012345678"}}'
```

6. 승인된 HTTPS 수신 URL 경로 /webhooks/plane 를 AGENT01 루프백으로 연결한다. 기존 tunnel·proxy 설정은 보존한다.
7. Plane Workspace Settings → Webhooks에서 새 이름/URL을 등록하고 **Work item comments만** 선택한다. 새 secret을 복사하여 로컬 env에 넣고 실제 audience 검증 후 활성화한다. 생성 즉시 활성화되는 버전은 통제된 시험 시간에 등록하고 첫 수신 전까지의 공백을 기록한다.
8. 운영 승인 후 `sudo systemctl enable --now plane-notify`. `curl --fail --silent http://127.0.0.1:8766/healthz`와 `systemctl is-active plane-notify` 확인. 새 webhook만 시험한다.
9. 승인된 테스트 프로젝트/티켓으로 기본 모드에서 이 서비스의 신규 티켓 발송 0건, 댓글당 공용 1건과 검증된 담당자별 멘션, KST 및 Plane 링크, 미등록 사용자, 중복 이벤트, 수정/삭제 무시, 서비스 재시작 후 큐 보존을 확인한다. 실제 운영 전송 시험은 별도 승인 및 기록 대상으로 한다.

## 페이지 동작 확인 게이트

공식 최신 v2는 page.created 및 페이지 목록 API를 명시한다.
현장 조사한 Community 1.4.3에서는 페이지 이벤트가 보이지 않았고 v1·v2 페이지 목록 요청에 모두 404가 반환됐다. 두 경로 모두 비활성으로 유지한다.
페이지 조회와 웹훅 수신은 각각 기본값이 0이다. 환경 파일을 변경한 후 서비스를 재시작한다.

| PLANE_PAGE_POLL | PLANE_PAGE_WEBHOOK | 새 공개 페이지 처리 |
|---|---|---|
| 0 | 0 | 조회 중단, 서명이 유효한 페이지 웹훅은 202 응답 후 저장하지 않음 |
| 1 | 0 | API로만 조회 |
| 0 | 1 | 설치판에서 지원을 확인한 page.created 웹훅만 수신 |
| 1 | 1 | 두 경로가 같은 페이지 UUID를 감지해도 공용 채널 1건, 멘션 0개 |

페이지의 assignee_ids와 assignees는 무시한다. 이전 버전에서 예약한 페이지 개인 전송과 두 경로를 모두 끈 상태에서 처리한 미발송 페이지 건은 SKIPPED로 남기고 재생하지 않는다. 한 경로라도 켜져 있으면 이전 공용 대기 건은 발송할 수 있다.

- 관리자 승인 하에 서버에서 **최소권한** read-only key로 v2 project pages 목록 GET, pagination 및 public/private access 구분을 검증한다.
- 문서상 API가 실제로 정상 동작하는 경우에만 PLANE_PAGE_POLL=1을 설정한다.
- 조회 기능을 켜면 첫 조회와 웹훅 접수 전에 기준 시각을 저장한다. 재시작해도 기준은 유지된다. 기준 시각 이전 및 같은 시각의 페이지는 제외한다. 첫 조회 도중 생성된 공개 페이지도 대상이며 생성 시각과 시간대가 확인되지 않으면 제외한다. 호스트와 Plane 시계 동기화를 점검한다.
- 401/403/404, 불완전 페이지네이션, JSON 오류가 발생하면 체크포인트 유지, 알림하지 않는다. 운영에서는 오류 경보 및 정상 스캔을 함께 확인한다.
- 미지원이면 API 토큰 권한 확대, 브라우저 세션 토큰 재사용 또는 Plane DB 직접 접근을 하지 않는다. 별도의 승인된 읽기 전용 이벤트 소스 또는 버전 지원을 협의한다.
- 새 페이지 링크의 실제 UI 경로도 현장에서 검증한다.

## 발송 상태 및 복구

SQLite는 이벤트 종류+UUID, 물리 채널 ID로 중복을 억제한다.
신규 큐는 트랜잭션으로 저장 후 수신 202를 응답한다. 발송 상태는 PENDING, SENDING, SENT, FAILED, RETRY, UNKNOWN, SKIPPED, HELD.
이전 버전에서 저장해 담당자 매핑을 확인할 수 없는 개인 건도 HELD로 보류한다. HELD는 자동 재발송하지 않으며 공용 발송 완료 상태는 유지한다.
429만 최대 5회 제한으로 Retry-After 이후 자동 재시도한다.
전송 성공이나 실패가 불명확한 5xx/timeout/응답 유실/프로세스 중단은 UNKNOWN이며 재전송하지 않는다.
공용/개인 각 상태를 독립적으로 유지한다. 4xx 확정 거절은 FAILED로 기록하고 자동 우회 멘션하지 않는다.
감사 DB 및 상태 경로는 private 유지한다. 정기 백업, 디스크 사용량, 장애·누적 FAILED/UNKNOWN/HELD을 운영 확인 항목으로 지정한다.
중단 시 새로 등록한 Plane webhook만 disable하고 `sudo systemctl disable --now plane-notify`로 중지한다.
공용 및 개인 기존 Discord 채널·기존 Plane webhook·SQLite 상태는 보존한다.
복구 시 기존 state와 승인 SHA에서 재기동하며 UNKNOWN은 채널 메시지 ID와 운영 기록을 대조 후 별도 수동 판단한다.

## 공식 자료

- [Plane webhooks](https://developers.plane.so/dev-tools/intro-webhooks)
- [Plane v1 work item detail](https://developers.plane.so/api-reference/issue/get-issue-detail)
- [Plane v2 project pages](https://developers.plane.so/api-reference/v2/project-pages/list-project-pages)
- [Self-hosted pages API 공개 이슈](https://github.com/makeplane/plane/issues/8986)

이 변경은 격리 로컬 검증 후보이며, AGENT01 설치·웹훅 등록·운영 Discord 발송·실제 API 호환성 검증을 의미하지 않는다.
