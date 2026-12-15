# Discord 담당자 채널 운영

[Issue #184 — feat: GitHub Discord 알림을 담당자별 채널로 분리](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/issues/184) · MLO01FINAL-151

## 기본 상태

설정이 없으면 기존 공용 채널 한 곳에서만 알림과 멘션을 처리한다. 담당자 Secret 등록이나 PR 병합만으로 분배를 시작하지 않는다. 활성화는 관리자 승인 후 별도 작업이다.

| GitHub 사용자 | 팀 공개 채널 | 저장소 Secret |
|---|---|---|
| 공용 기록 | #github | DISCORD_WEBHOOK_URL |
| gururr-lab | #github-seongmin | DISCORD_WEBHOOK_SEONGMIN |
| rlaskaehd | #github-namdong | DISCORD_WEBHOOK_NAMDONG |
| hansolsmart | #github-hansol | DISCORD_WEBHOOK_HANSOL |
| natural0448 | #github-geonwoo | DISCORD_WEBHOOK_GEONWOO |

기존 DISCORD_USER_MAP에서 Discord 사용자 ID를 읽고 PR_MANAGER에서 관리자를 확인한다. 담당자 채널도 팀원 모두가 열람할 수 있다. 승인 코멘트와 PR 본문에 인증정보를 쓰지 않는다.

## 전환 후 수신 대상

| 기존 이벤트 | 담당자 채널에서 멘션할 사용자 |
|---|---|
| 신규 PR, 검토 준비 | 관리자 |
| 리뷰 요청, 담당자 배정 | 해당 GitHub 이벤트에서 지정한 리뷰어 또는 담당자 |
| 리뷰 승인·변경 요청·리뷰 코멘트, 병합 | PR 작성자 |
| PR 일반 댓글 | 기존 명시적 멘션 우선, 작성자·관리자·리뷰어 규칙 및 자기 멘션 제외 유지 |

기존 브랜치와 이벤트 필터를 유지한다. dev 대상 PR 이벤트, main 대상 리뷰 승인, 기본 브랜치의 일반 댓글 워크플로가 기존 임베드를 만든다. 원문과 카드의 KST 시각·색상·링크는 그대로 두고 메시지 앞 멘션과 허용 목록만 목적지별로 지정한다. 같은 사람과 같은 채널은 각각 한 번만 처리한다.

## 전송 결과와 대체 경로

1. Discord [웹훅 메타데이터](https://docs.discord.com/developers/resources/webhook#get-webhook-with-token)로 채널 ID를 확인한다. 서로 다른 웹훅도 같은 채널이면 한 건으로 묶는다. 공용과 같은 채널, 미설정 또는 조회 실패는 별도 POST 없이 공용 기록에서 멘션한다. 사용자 매핑이 없으면 잘못된 멘션을 만들지 않는다.
2. 담당자 채널에 먼저 전송한다. 명시적 거절이나 연결 전 실패가 확인된 사람만 공용 기록에 합쳐 멘션한다. 공용 기록은 이벤트당 한 번만 시도한다.
3. 응답 유실, 5xx, 메시지 ID나 멘션 확인 실패는 UNKNOWN으로 남기고 그 수신자를 다시 호출하지 않는다. 공용 전송 실패와 부분 성공이 겹쳐도 전체를 재발송하지 않는다. 업무 담당자는 Actions 로그와 채널 수신을 대조한다. 분배 모드의 PR 알림 수동 재실행은 중복 방지를 위해 전송하지 않는다.
4. 담당자 채널의 실패와 공용 전송 결과는 CHANNEL과 archive 로그에서 구분한다. 공용 로그의 메시지 ID는 공용 게시물 ID다. URL, 인증정보, 응답 본문은 출력하지 않는다.

## 적용과 복귀

- PR 알림 분배는 [PR #182 — feat: GitHub Environment 배포 승인 및 실행 결과 Discord 알림 추가](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/182)에 의존하지 않는다. 배포 승인·거부와 실행 결과의 채널 분배는 해당 PR이 반영된 뒤 별도 검토한다.
- 오프라인 시험은 `python -B -m unittest discover -s .github/tests -p 'test_discord_*.py'`로 실행한다. 신뢰한 대상 브랜치의 코드에서만 분배 모듈을 불러온다. 체크아웃에 실패하거나 모듈이 없으면 기존 공용 경로를 사용한다.
- DB01 릴리스 4의 서명된 DEPLOYED 영수증 등록 전까지 dev를 변경하지 않는다. 최신 dev 기준 필수 CI와 독립 리뷰를 확인하고 관리자 병합 승인을 받는다. main에는 승인된 Discord 변경만 별도 PR로 반영한다.
- dev와 main에 승인된 버전이 반영되고 네 목적지·권한·사용자 매핑 검증과 관리자의 운영 전환 승인이 완료된 후에만 저장소 변수 `DISCORD_CHANNEL_ROUTING`을 `enabled`로 지정한다.
- 자연 발생 이벤트로 공용 기록 1건, 담당 채널별 1건, KST 위치, 멘션, 링크와 본문을 확인한다. 문제가 있으면 관리자 승인 절차에 따라 변수를 비활성화해 새 실행부터 공용 경로로 복귀한다. 진행 중인 실행은 재시작하지 않고 기존 웹훅과 메시지를 보존한다.
