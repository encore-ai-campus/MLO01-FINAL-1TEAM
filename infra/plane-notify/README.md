# Plane → Discord 알림 서비스 (검토 후보)

[공통 카드 표준 v1.0](../../docs/cicd/discord-card-v1.md) · [오프라인 미리보기](../../docs/cicd/plane-card-preview.html)

**운영 전환 주의** — 기존 개인 상세가 켜져 있다면 새 권한 확인 경로 없이 교체할 경우 개인 건이 HELD로 남는다. 배포 전 현재 모드, 실제 채널 열람자, 아래 권한 확인 경로와 이전 버전 복원 가능성을 확인한다. 배포와 시험 발송은 별도 승인 대상이다.

## 기존 AGENT01에서 개인 알림과 백그라운드 터널 적용

기존 서비스가 127.0.0.1:8766에서 정상이고 cloudflared가 설치된 경우에 사용한다. 설치 전 변경 내용을 검토하고 동일한 커밋의 파일을 사용한다. 서버의 기존 Plane·Discord 설정과 SQLite를 유지한다.

1. 각 담당자 전용 채널의 열람 권한과 Discord 개발자 모드의 사용자 ID, 채널 ID, 수신 웹후크 URL을 확인한다. 채널명으로 사용자를 추정하지 않는다. 담당자별로 서로 다른 사용자와 채널을 사용한다. Plane 프로젝트, 멤버, 티켓, 상태 및 댓글 조회가 가능한 최소 권한 API 키를 준비한다.
2. 이 디렉터리에서 `sudo bash agent01.sh routes`로 수신자 설정부터 완료한다. 이 단계는 터널을 변경하지 않는다. 인자 생략과 이전 `all` 명령은 사용법을 출력하고 종료한다.
3. 프로그램이 출력한 주소가 지금 로그인한 Plane과 같은지 확인한다. 특히 임시 도메인이 바뀌었다면 API 키 입력 전에 기존 relay.env의 PLANE_BASE_URL을 수정한다. 프로젝트 멤버 목록에서 수신자 번호를 공백으로 구분해 선택한다. 각 사용자의 Discord 사용자 ID와 채널 ID를 구분해서 입력한다. 개인 웹후크와 API 키는 터미널에서 숨겨진다. 웹후크가 가리키는 실제 채널과 입력한 채널이 다르면 설치하지 않는다. ID 소유자와 열람 권한은 관리자가 확인한다.
4. 신규 티켓과 배정 변경을 Hermes가 담당하면 Plane Notify는 `off`로 유지하고 **Work item comments**만 구독한다. 기존 명시값이 `archive` 또는 `full`이면 담당자와 중복 여부를 확인할 때까지 적용을 보류한다. 임시 터널은 별도 승인 후 필요한 경우에만 `sudo bash agent01.sh tunnel`로 시작한다.
5. 실제 발송이 승인된 경우에만 댓글 1건에 대해 공용 요약 1건, 작성자를 제외한 수신자별 개인 채널 각 1건과 해당 사용자만 멘션되는지 확인한다. 기존 터널은 유지한다.

### Plane Notify 전용 CI

[Plane Notify CI](../../.github/workflows/plane-notify-ci.yml)는 dev·main 대상 PR에서 이 디렉터리 또는 전용 워크플로 변경 시 실행한다. GitHub 이벤트 알림용 Discord Notification CI와 별개다. Bash 구문과 두 유닛을 정적으로 검사하며 systemd 서비스를 시작하지 않는다. Python unittest는 외부 네트워크가 없는 컨테이너에서 실행한다. 합성 수신자와 모의 API, 루프백 수신기와 임시 SQLite만 사용한다. 운영 환경 파일과 실제 인증정보를 제공하지 않는다.

### Discord 카드와 댓글 길이

신규 생성은 초록색, 댓글은 파란색이다. 상태·우선순위와 담당자 정보는 확인된 상세에만 포함한다. 제목과 링크 사이에 이벤트명과 KST를 넣고 하단에는 서비스명을 넣는다. 댓글은 [Plane 댓글 고유 주소](https://github.com/makeplane/plane/blob/v1.4.3/apps/web/core/components/issues/issue-detail/issue-activity/helper.tsx)를 사용한다. 페이지는 기본 비활성이며 상세를 보내지 않는다.

- 공용은 기본 최소 요약이다. `PLANE_ARCHIVE_DETAILS=1`은 별도 승인 후 명시한다. 채널 전체의 열람 권한과 현재 업무를 확인한 경우에만 최대 200자까지 노출한다. 마법사는 공용 상세 설정을 켜지 않는다. `PLANE_PROJECT_NAME`은 승인된 프로젝트 표시명이다. `PLANE_ICON_URL`은 관리자가 승인한 Discord CDN의 icons 또는 avatars 경로에 있는 PNG만 허용한다. 비워 두면 기존 웹후크 아이콘을 유지한다.
- 기존 개인 미리보기는 최대 400자를 유지한다. 개인 상세 알림을 켠 설치에서 `sudo bash agent01.sh upgrade --long-comments`를 선택하면 **전체 개인 상세 채널**에 최대 3,200자까지 표시한다. `sudo bash agent01.sh upgrade --short-comments`로 400자로 돌아간다. 일반 upgrade는 기존 길이를 유지한다.
- UTF-16 단위로 계산한다. 미리보기는 필드당 1,024단위로 나누며 한 Embed에 담는다. 본문 멘션과 Markdown은 비활성화하고 외부 링크와 자격 증명 패턴을 가린다. 자동 탐지가 모든 형태의 민감정보를 판별할 수는 없다. 민감 업무의 상세를 허용하지 않는다.

승인된 아이콘을 선택하면 발신자와 Embed 상단의 Plane 표시에 같은 이미지를 사용한다. 미지정 시 기존 웹후크 설정을 유지한다. 긴 댓글은 ‘댓글’, ‘댓글 · 2’ 순으로 한 카드 안에서 나눈다. 한글 인증정보의 띄어쓰기·구분자 검사는 출력문과 분리해 수행하며 일치하면 자르기 전에 필드 전체를 숨긴다. 이 보수적인 필터는 인증정보 관련 일반 문장도 숨길 수 있다.

### 상세 정보 발송 직전의 권한 판정

설치된 서비스가 접근할 수 있는 Plane API와 Discord 웹후크의 채널 ID만으로 실제 열람 권한은 증명되지 않는다. 이 PR은 로컬 판정 클라이언트와 판정 계약 및 단건 처리 함수(`access_authority.py`)를 제공한다. 실제 데이터 공급자, 실행 워커와 systemd 소켓·서비스는 별도 검토 대상이다. 상수 허용 응답, 이름 추정, 과거 권한 캐시와 `PLANE_AUDIENCE_VERIFIED=yes`로 대체하지 않는다.

1. 최초 발송과 429 재시도 때마다 공용 요약·페이지도 실제 채널을 대조한다. 채널이 바뀌었거나 조회하지 못하면 HELD로 남긴다. 모든 개인 건은 현재 업무와 프로젝트의 활성 멤버를 조회한다. 명단이 불완전하거나 멤버가 비활성이면 요약도 보류한다. 신규 티켓 본인 제외 모드에서는 원본 작성자를 다시 대조하고 미확인 시 개인 건을 보류한다. 개인 상세는 단일 수신자 바인딩도 확인한다. 비공개 표시, 업무 범위 누락, 삭제, 댓글 작성자 불일치에서는 상세를 차단한다.
2. 권한 판정자는 `/run/plane-notify-access/check.sock`에서 한 연결당 UTF-8 JSON 한 줄을 받는다. Linux SO_PEERCRED의 UID 0인 로컬 상대만 신뢰한다. 요청 키는 `v=1`, `workspace`, `project`, `item`, `kind`, `event`, `channel`, `audience`(archive 또는 personal), `recipients`(공용은 빈 객체, 개인은 Plane ID → Discord ID)다. 원문과 인증정보는 보내지 않는다.
3. 판정자는 실제 역할·채널 덮어쓰기·관리자 열람 권한까지 계산하고 현재 멤버와 사용자 매핑, 해당 업무와 댓글의 공개 여부 및 **전체 열람자 각각**의 접근 권한을 확인해야 한다. 응답은 8 KiB 이내 JSON 한 줄이다. 요청 전체가 `scope`와 일치하고 `all_viewers_can_read`, `not_private`, `mapping_verified`가 모두 true일 때만 허용한다. 오류·시간 초과·판정자 부재 시 공용은 최소 요약, 개인 상세는 HELD다. 물리 채널 불일치 시 요약도 보류한다. 상세를 선택하지 않은 개인의 기존 요약 경로는 유지한다.

### 댓글 알림 업데이트

기존 개인 알림 설치본에는 같은 커밋의 relay.py, configure.py, agent01.sh를 내려받고 이 디렉터리에서 `sudo bash agent01.sh upgrade`를 실행한다. 설정 파일을 읽어 등록 인원을 표시하고 이전 버전을 백업한다. 알림 서비스만 재시작하며 기존 명단, API 키, 데이터베이스와 터널은 유지한다. 이미 처리한 댓글은 재발송하지 않는다.

`upgrade`와 개인 수신자 설정·복구는 준비 시작 시점과 백업 직전에 서비스 실행 상태를 확인한다. 중지 상태이거나 상태 확인에 실패하면 파일 교체와 재기동 없이 종료한다. 실행 중이던 서비스의 새 버전 기동이나 상태 점검이 실패하면 이전 파일을 복원하고 다시 기동한다.

- 공용 채널에는 새 댓글마다 요약 한 건을 남긴다. 개인 수신자는 현재 담당자와 댓글에서 직접 멘션한 사용자 중 등록된 사람이다. 작성자는 제외하며 담당자와 멘션 대상이 같아도 한 번만 보낸다.
- [Plane 1.4.3 댓글 처리](https://github.com/makeplane/plane/blob/v1.4.3/apps/api/plane/bgtasks/notification_task.py)와 같이 HTML의 `mention-component`에서 `entity_name="user_mention"`과 `entity_identifier` UUID를 읽는다. 목록에서 선택한 멘션은 이 ID를 사용한다.
- 직접 입력하거나 붙여넣은 `@이름`도 지원한다. 프로젝트의 성+이름, 표시 이름, 지정 별칭과 정확히 일치하는 경우에만 사용한다. 대소문자를 구분하며 한글은 NFC로 정규화한다. 띄어쓰기 없는 이름을 쓰고 호칭을 띄운다. 예를 들어 `@홍길동 님`은 홍길동과 일치하고 `@홍길동님`은 일치하지 않는다. 동명이인이나 다른 계정과 겹치는 별칭은 사용자 목록에서 선택한다. 이메일 주소, HTML 링크·코드·인용 블록, @everyone과 @here는 텍스트 알림 대상에서 제외한다. 이 기능은 Discord 수신자만 결정하며 Plane의 댓글을 수정하지 않는다.
- 추가 별칭은 `sudo bash agent01.sh upgrade 'tester42=홍길동'`처럼 @ 없이 지정한다. 등호 오른쪽은 기존 등록 명단의 고유한 이름이다. 별칭은 수신자 설정 파일의 PLANE_TEXT_ALIASES에 사용자 UUID로 저장한다. 같은 이름이 다른 사용자와 겹치면 적용하지 않는다.
- `sudo bash agent01.sh preview 42 '2026-01-02 01:00:00'`은 티켓 번호와 공용 카드의 발생 시각(KST)으로 저장된 이벤트 하나를 찾는다. 현재 Plane 원본과 설정으로 개인 수신자를 계산한다. 과거 발송 결과가 아니며 Discord 호출이나 대기열 변경은 없다.
- 개인 알림 경로가 설정돼 있으면 웹훅에 공식 멘션이 있어도 최초 수신자 결정 시 Plane API에서 같은 댓글을 조회한다. 수정 이력이 없고 작성자와 티켓·프로젝트·워크스페이스가 일치할 때만 누락된 공식 멘션과 확인된 일반 텍스트 멘션을 추가한다. 본문은 저장하지 않으며 이미 처리한 댓글을 다시 보내지 않는다.
- 발송 직전과 429 재시도 시 댓글 멘션과 현재 담당자를 다시 확인한다. 개인 수신자 모두를 프로젝트 멤버 조회로 확인한다. 유효성을 확인할 수 없으면 해당 전송을 HELD로 남긴다. 작성자 정보가 없으면 공용 기록만 남긴다. 수정으로 추가된 멘션은 새 이벤트를 만들지 않는다.

| 담당자 | 댓글 작성자 | 직접 멘션 | 개인 수신자 |
|---|---|---|---|
| A | A | B | B |
| A | C | B | A, B |
| A | C | A | A |
| A | A | 없음 | 없음 |
| 없음 | C | A, B | A, B |

### 이전 버전에서 한 명씩 등록한 경우

최신 configure.py를 받아 `sudo bash agent01.sh routes`를 실행한다. 현재 로그인한 Plane 주소가 맞는지 확인한 뒤 API 키 입력에서 Enter로 현재 키를 유지한다. 현재 멤버 번호를 확인해 `restore 1 2 3`처럼 필요한 번호를 지정한다. 서버의 기존 수신자를 유지하면서 지정한 미등록 사용자만 previous.*/recipients.env에서 복구한다.

백업은 실행하지 않고 도우미가 생성한 단일 인용부호 형식만 읽는다. 백업의 API 키는 사용하지 않는다. 기존 파일은 프로젝트 식별자와 사용자 UUID를 대조하고 새 파일은 프로젝트와 워크스페이스 UUID도 검사한다. 백업 사이에 계정, 채널 또는 웹후크가 다르거나 자료가 없으면 해당 사용자 정보를 다시 입력한다. 멤버 순서가 달라질 수 있으므로 최종 인원, 사용자 ID, 채널 ID와 열람 권한을 확인한 뒤 저장한다. 이전 댓글을 재발송하지 않으므로 새 댓글로 검증한다.

### 운영 특성

- relay.env는 유지한다. 60-recipients.conf에서 나중에 읽는 /etc/plane-notify/recipients.env가 멤버 설정과 모드를 덮어쓴다. 파일은 root 전용이다. 명단, 상태명, 사용자 ID, 채널 권한이 바뀌면 routes를 다시 실행한다. 번호만 입력하면 해당 수신자를 추가하거나 갱신하며 나머지는 유지한다. 전체 명단 교체는 `replace 1 2`처럼 지정한다. 번호는 현재 목록의 표시 순서를 따른다. 대기열에 있는 기존 개인 건도 발송 전에 재검사한다.
- 설정 도우미는 수신자 추가·교체·복구 시 현재 PLANE_PERSONAL_DETAILS 값을 유지한다. recipients.env에 값이 없으면 relay.env를 따르고 둘 다 없으면 0이다. 백업의 상세 설정은 가져오지 않는다. 최종 확인에서 `yes`는 현재 선택을 유지한다. 꺼져 있을 때는 전송 내용과 **기존 수신자를 포함한 전체 명단**을 확인하고 `details`를 입력해야 켜진다. 그 외 입력은 취소한다. 0이면 개인 채널에서도 제목과 댓글을 제외한다.
- 등록·추가·교체·복구 시 `PLANE_TICKET_MODE`와 `PLANE_INCLUDE_SELF`를 각각 확인한다. recipients.env의 명시값을 먼저 유지하고, 누락된 항목만 systemd가 relay.env에서 읽은 값으로 채운다. 양쪽 모두 없을 때는 각각 `off`, `0`을 사용한다. 기존 `full`도 유지한다. 빈 문자열이나 허용되지 않은 값은 적용을 중단한다. 복구 대상 백업에서 발송 정책을 가져오지 않는다.
- 최종 화면에서 티켓 범위, 등록자 본인 포함 여부, 상세 알림, 댓글 길이와 전체 명단을 확인한다. 본인 포함은 `full`의 티켓 등록자에게만 적용하며 댓글 작성자는 항상 제외한다. 개인 수신자 추가 또는 계정·채널 변경이 있으면 `expand`로 해당 대상에 대한 발송을 별도 확인한다. 취소하면 기존 수신자 파일을 교체하지 않는다. 개인 상세 알림은 열람 권한 및 운영 승인 확인 후에만 선택한다.
- 개인 전송 전에 현재 티켓을 다시 조회한다. 티켓 알림에는 번호, 제목, 등록자, 담당자, 상태, 우선순위, 댓글 알림에는 번호, 제목, 작성자, 문단·번호 목록을 살린 미리 보기와 해당 댓글 링크를 표시한다. 발생 시각 필드에 한국 시각을 적는다. 조회할 수 없는 필드는 생략한다. 멤버 이름과 상태명은 설치 시점 기준이다. 본문과 제목은 SQLite에 저장하지 않는다. 개인 채널에 전송한 내용은 Discord에 남는다.
- 설치 전 버전은 /etc/plane-notify/previous.*에 백업하고 기동 실패 시 이전 버전으로 복구한다. 수동 복구 시 기존 실행·부팅 상태를 기록하고 쓰기를 중지한다. 백업의 relay.py와 discord_cards.py를 한 버전으로 복원하고 recipients.env, 60-recipients.conf도 원위치로 복사한다. 단일 파일 버전으로 복귀할 때는 이번에 추가한 공통 모듈을 제거한다. 이전에 개인 설정이 없었다면 추가된 드롭인만 제거한다. daemon-reload 후 원래 실행 중이던 서비스만 다시 기동한다. 수신자 설정에는 비밀값이 있으므로 백업을 외부로 전송하지 않는다.
- 새 터널은 주소 확인이 성공한 뒤에만 부팅 시 시작하도록 등록한다. 기존 터널의 부팅 설정은 유지한다. 주소 확인 실패 시 이번 실행에서 시작한 터널만 중지하고 새로 설치한 유닛만 제거한다. **Quick Tunnel 주소는 고정되지 않는다.** 재기동 시 `sudo bash agent01.sh url`로 현재 주소를 확인하고 변경되면 Plane에서 갱신한다. 갱신 전 이벤트가 누락될 수 있다. 장기 사용 시 [고정 호스트명 Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)을 구성한다. 기존 주소 대신 고정 주소를 연결하고 확인한 뒤 임시 서비스만 `sudo systemctl disable --now plane-notify-tunnel`로 중지한다.

## 목적과 범위

AGENT01에 기존 Plane·GitHub 동기화, Hermes 및 GitHub Actions와 독립된 프로세스로 구성한다.
Plane 또는 GitHub의 업무 상태, 배포 승인, PR, DB, 기존 웹훅·디스코드 비밀값을 변경하지 않는다.
실행 주체는 전용 systemd DynamicUser이고 수신기는 127.0.0.1:8766에만 바인딩한다.
외부 HTTPS 연결 경로는 별도 승인 및 기존 인프라와 충돌 여부 확인 후 구성한다.

| 알림 | 최초 지원 | 비고 |
|---|---|---|
| 새 티켓 | 레거시 issue/create 또는 v2 workitem.created | 기본 차단, 기존 Hermes 담당 |
| 새 티켓 댓글 | issue_comment/create 또는 workitem.comment.created | 공용 요약, 검증된 개인 채널은 미리 보기 선택 가능 |
| 새 페이지 | v2 page.created 또는 선택적 v2 API 120초 조회 | 실제 에디션에서 페이지 이벤트/API 확인 전 비활성화 |
| 상태 변경·수정·삭제 | 미적용 | 생성 이벤트만 집중 |

현재 사용 중인 Community UI에서 확인된 그룹은 Projects, Cycles, Work items, Modules, Work item comments이며 Pages 그룹은 없음.
기존 활성 웹훅의 소유·역할·정상 동작은 서비스 호스트에서 별도로 확인한다. 기존 웹훅을 재사용, 해제 또는 교체하지 않는다.
레거시 payload와 최신 v2 생성 이벤트를 모두 검사한다. 프로젝트·워크스페이스 UUID가 맞지 않으면 무시하고 HMAC-SHA256 검증 전에는 큐에 저장하지 않는다.

### Hermes와 알림 분담

수동 설치 시 기본 구독은 **Work item comments** 하나다. 신규 티켓과 담당자 변경 알림은 기존 Hermes에서 유지한다. 기존 웹훅이 댓글까지 발송하는지 확인한 후 구독을 시작한다.

| PLANE_TICKET_MODE | 신규 티켓 동작 | 적용 조건 |
|---|---|---|
| off (기본) | 수신 후 무시, 대기 중인 티켓 발송 차단 | 기존 발송 경로 유지 |
| archive | 공용 채널에만 1건 | 기존 공용 발송이 없을 때만 Work items 추가 구독 |
| full | 공용 및 검증된 개인 채널 | 기존 티켓 발송을 중단하고 이 서비스로 이관할 때만 사용 |

모드 변경 시 이미 처리된 건은 소급하지 않는다. 두 서비스 간에 중복을 대조할 공유 큐는 없으므로 동일한 알림을 양쪽에서 활성화하지 않는다.

공용 채널 후보는 기존 또는 새 Plane 전용 채널, 개인 채널은 실제 활성 담당자 채널을 확인 후 연결한다.
공용 채널에는 멘션 없이 1건, 검증된 담당자와 직접 멘션된 사용자에게 각 개인 채널 1건 및 멘션을 보낸다. 댓글 작성자는 제외한다.
개인 알림에는 읽기 전용 Plane API 키가 필요하다. 개인 전송 직전과 429 재시도마다 현재 담당자, Discord 웹훅의 실제 채널, 적용 중인 Plane 사용자와 Discord 사용자 매핑을 대기열에 저장한 값과 대조한다.
설정은 시작할 때 읽는다. 매핑 변경 전에 서비스를 정지하고 검증된 설정으로 다시 시작한다. 매핑이 다르거나 확인할 수 없으면 해당 개인 건만 HELD로 남긴다. 새 담당자에게 자동으로 돌려 보내지 않는다.
페이지에는 담당자 개념이 없어 공용에만 보낸다. 이벤트와 발생 일시(KST)를 같은 행에 표시한다.

### 정보보호 원칙

- 운영 전 Discord 각 채널의 열람자가 Plane 해당 프로젝트의 열람자 범위 내인지 관리자가 확인한다.
- 일반 알림은 이벤트 종류·시간·Plane 링크·확인된 티켓 번호만 포함한다.
  공용 최소 요약에서는 제목·댓글 본문·페이지 내용·작성자 개인정보를 제외한다. 원문은 Plane 권한으로 확인한다.
- 비공개 또는 접근 상태를 알 수 없는 페이지는 발송하지 않는다.
- 실제 URL, webhook/API 비밀값, UUID와 사용자 매핑은 공개 저장소/PR/CI에 등록하지 않는다.
- 외부 HTTPS POST 수신 경로는 해당 경로만 전달하며, 요청 최대 크기 1MiB, 연결 제한, timeout 및 rate limit을 구성한다.
- 수신·발송 오류 로그에는 원문, 인증정보, Webhook URL을 기록하지 않는다.
- Discord Incoming Webhook인지 GET 메타데이터로 검증하고 채널 중복을 차단한다.
- API 및 Discord HTTP 리다이렉트는 금지한다.

## 중앙 Notice와 공통 카드 연동 경계

댓글 릴레이와 중앙 Notice가 같은 `discord_cards.py`를 사용할 수 있다. 중앙 원본의 감시·분류·발송·장부는 이 저장소에서 설치하거나 교체하지 않는다. 아래 어댑터는 별도 발송기나 신규 구독을 만들지 않는다.

1. 기존 발송자가 선택한 한 사건과 목적지마다 `notice_adapter.prepare_notice`에 기존 payload, 최신 목적지 확인 함수와 원자적 예약 함수를 넘긴다. 전환 후 생성된 사건만 명시적으로 허용한다. 기존 사건 키와 물리 채널로 모든 이전 이력과 경합을 확인해 영속 예약이 성공한 경우만 발송할 수 있다. 반환값이 None이면 보내거나 완료 처리하지 않는다.
2. 최소 카드는 기존 업무 링크, 번호, 분류, 발생 또는 감지 시각(KST), Plane Notification 이름과 공통 푸터로 구성한다. 기존 아이콘을 유지한다. 공용은 멘션이 없고 개인은 기존 원문과 허용 목록이 모두 허용한 단일 멘션만 유지한다. 중앙 경로에서 공용 상세는 열지 않는다.
3. 개인 상세를 명시적으로 선택한 경우에만 사건, 업무, 현재 담당자, 등록, 채널 전체 열람권을 대조한다. 증명 실패 시 HELD로 남기고 같은 사건의 요약을 추가로 만들지 않는다. 관련·선행 업무 번호는 개별 확인한 건만 표시한다. 재시도 때도 원래 예약을 유지하면서 모든 권한과 목적지를 다시 검사할 수 있어야 한다.
4. `notice_cutover.reconcile`은 구형 미결을 기존 큐에 남긴다. 구형 응답 대조는 기존 지문과 원래 비교 함수에 맡긴다. 신형은 기존 사건 키에 형식과 지문을 연결하고 채널·웹후크·메시지 ID 및 카드 필드를 대조한다. 전송 후 결과 불명은 재전송 없이 대조 대상으로 남긴다. 형식 구분이나 예약의 원자성이 입증되지 않으면 전환하지 않는다.
5. 적용 전 쓰기를 멈춘 시점의 state와 outbox 전체, SQLite 일관 백업, 설정·코드를 보호된 위치에 보존한다. 격리 복원 후 체크포인트·키·영수증을 비교한다. 복귀할 때에는 백업 이후의 성공 기록도 유지한다. 구형 코드가 신형 미결을 해석할 수 없으면 자동 재개하지 않는다.

실제 중앙 함수 계약과 장부 구조에 맞춘 연결 검증, 별도 운영 승인과 시험 발송 승인이 남아 있다. 단위 시험은 합성 데이터와 임시 SQLite로 수행한다. 독립 회귀 조합은 별도로 `python3 -IB regression14.py`를 실행한다.

## 신규 수동 설치 절차

1. AGENT01에 기존 서비스·포트·디스크·TLS·DNS·외부 송수신 현황을 읽기 전용 확인한다.
2. 기존 Plane webhook의 수신 서비스와 로그를 조사한다. 기존 설정에 변경 없음을 기록한다.
3. Plane workspace ID, project ID, slug, API base, 사용자 UUID와 Discord 채널 권한을 비공개 경로로 확인한다.
4. 실제 설치 버전과 레거시 생성 payload의 서명, 필드, API read-only key 권한을 확인한다.
5. 독립 검토 및 테스트 후 승인된 SHA에서 다음을 실행한다. 실제 env 파일 및 비밀값은 호스트 관리자만 작성한다.

```sh
python3 -B -m unittest discover -s infra/plane-notify -p 'test_*.py' -v
sudo install -d -m 0755 /opt/plane-notify
sudo install -m 0644 infra/plane-notify/discord_cards.py infra/plane-notify/relay.py /opt/plane-notify/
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
9. 승인된 테스트 프로젝트/티켓으로 기본 모드에서 이 서비스의 신규 티켓 발송 0건, 댓글당 공용 1건과 작성자를 제외한 담당자·직접 멘션 대상별 알림, KST 및 Plane 링크, 미등록 사용자, 중복 이벤트, 수정/삭제 무시, 서비스 재시작 후 큐 보존을 확인한다. 실제 운영 전송 시험은 별도 승인 및 기록 대상으로 한다.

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
개인 경로가 있고 댓글에 담당자 정보가 없을 때 최초 업무 조회 실패나 불완전한 응답은 공용 대기 건과 함께 `deliveries`에 `channel='assignee-lookup', state='HELD'`로 기록한다. 이 값은 개인 경로 확인 보류를 뜻하는 감사용 식별자다. 실제 채널이나 사용자에게 전송하지 않으며 재시작·중복 수신으로 자동 해제되지 않는다. 조회가 성공하고 담당자 목록이 비어 있으면 이 보류 기록이 생기지 않는다.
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

격리 시험과 실제 서버 적용 여부를 구분해 기록한다.
