# PR 변경 범위와 CI 실행 비용

2026-12-24 KST · MLO01FINAL-206 · 기준 `dev@6787c137` · 검토용 변경안

## #210에서 왜 여섯 서비스 검사가 돌았나

[Plane 알림 PR](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/210)의 HEAD는 `c74ba5a1`이었다. GitHub가 `6787c137`에 합친 결과는 `f2625563`이었다. 그런데 서비스와 DB 판정기는 이벤트의 이전 기준 `7203e37c`에서 병합 결과까지 비교했다. 그 사이 대상 브랜치에만 반영된 35개 경로가 PR의 15개에 더해졌다.

[1차 PR #216](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/216)은 비교 기준을 바꾼다. 이 문서가 속한 후속 PR은 검사 의존성과 실행 조건을 다룬다. 두 변경을 독립적으로 검토하고 #216을 먼저 통합한다. #217만 먼저 적용하면 과거 이벤트 기준이 얕은 이력 밖에 있을 때 비교가 실패할 수 있다. 아래 결과는 두 변경을 합친 후보 기준이다.

```mermaid
flowchart TD
  E["이벤트와 checkout 확인"] --> P{"PR인가?"}
  P -->|예| H{"병합 SHA와 부모 두 개 및 PR HEAD 일치?"}
  H -->|아니오| F["판정 실패 및 병합 중지"]
  H -->|예| D["첫 부모와 병합 결과 비교"]
  P -->|아니오| B["push 이전 SHA 또는 merge group 기준 사용"]
  B --> G["전체 Git diff와 이동 전후 경로"]
  D --> G
  G --> S["서비스별 검사 선택"]
  G --> M["같은 기준으로 DB 범위와 이력 확인"]
  M --> R["필수 DB 상태 보고"]
  S --> A["APP 판정 결과로 Monitoring·Release·알림 계약 병렬 호출"]
  A --> V
  S --> V["검사 결과 및 독립 승인 확인"]
  R --> V
```

- PR은 이벤트에 기록된 두 SHA를 확인하고 checkout과 실행 SHA가 일치해야 한다. 임시 병합의 두 번째 부모가 PR HEAD여야 한다. 시험 대상은 계속 병합 트리다. 리베이스·재푸시·대상 변경 때 새로 실행된 이벤트를 기준으로 다시 계산한다. 대상 변경을 놓치지 않도록 다섯 워크플로에 edited를 추가했다. 제목과 본문만 바뀌어도 재검사한다. 기존 실패를 건너뛴 필수 상태로 덮지 않기 위해서다.
- 기존 push는 강제 갱신을 포함해 before와 실행 SHA를 직접 비교한다. 새 infra 브랜치에서 기존 APP·DB 예외는 origin/dev와의 공통 조상을 쓴다. 예상하지 못한 0 SHA, 부모나 비교할 트리가 없는 이력과 조회 오류는 판정 실패로 남긴다. WEB 수동 실행은 보호 dev와 승인 SHA가 일치해야 한다.
- Git diff는 NUL 구분과 --no-renames로 두 경로를 모두 센다. 파일 API 페이지를 사용하지 않는다. APP의 scope 잡에서 [계약 검사 목록](../../.github/scripts/classify_changes.py)을 출력한다. Monitoring·Release Contract·Discord Notification·Deployment notification의 PR 경로 필터를 이 결과와 workflow_call로 대체했다. PR 화면에서는 APP CI 아래에 보인다. 각 검사의 본문과 기존 push·수동 실행은 유지한다. #210에서 관리하는 별도 Plane Notify CI의 paths 트리거는 이 변경 범위 밖이다.
- APP·WEB·RAG·PIPE·DB는 독립 실행과 기존 검사 이름을 보존한다. `ci_diff.py`는 #216에서 제공한다. 같은 구현을 각 실행에서 호출하므로 전체 판정은 최대 5회다. PR 판정용 checkout 5개는 깊이 2로 제한한다. #210 원본을 이 깊이로 받아 병합 결과와 두 부모만 있는 상태에서 범위와 DB 계획 검사를 확인했다. Composite Action과 재사용 워크플로를 각각 호출해도 실행 사이에 결과가 공유되지는 않는다. 단일 워크플로로 합치면 검사 출처와 발행 증명이 달라질 수 있어 전환하지 않았다.

## PR 영향도

| 입력 | 검사와 근거 |
| --- | --- |
| WEB static/css·static/images, embed-widget.js | WEB 이미지와 실제 WEB–APP HTTP 계약. APP Dockerfile이 복사하는 세 패키지에 UI가 없다. 로그인과 다른 변경의 합집합은 별도로 검사한다. |
| API·RAG | APP·RAG와 MCP 계약. WEB의 HTTP 계약 시험이 실제 API를 생성하므로 API 패키지 변경은 WEB도 검사한다. 알 수 없는 apps 하위 입력은 기존 APP·RAG 검사를 유지한다. |
| rag_shared·루트 requirements.txt | APP·WEB·PIPE·RAG·MCP. 루트 의존성은 DB 검사도 포함한다. WEB은 자체 requirements와 루트 테스트 의존성을 구분한다. |
| PIPE Intake·Worker | PIPE·APP·RAG·DB. APP 이미지도 rag_pipeline을 복사한다. Intake 진입점·ingestion·intake_store는 WEB도 검사한다. PIPE Dockerfile 수정은 APP 업그레이드 시험도 실행한다. tests/fakes.py와 tests/unit/asgi_client.py는 PIPE 시험 입력이다. |
| 로그인·세션 | API auth, 공유 auth_context, PIPE auth, API public·deps, WEB 로그인 자산·전체 템플릿과 ui.js·api_client·UI main는 APP·RAG·WEB·PIPE·DB로 확대한다. layout·_sidebar·groupware·문서와 검색 부분 템플릿도 역할, 로그인 또는 세션 쿠키를 참조하므로 HTML을 일괄 생략하지 않는다. |
| DB 증분·계약 | Database와 APP·RAG·PIPE 호환 검사. 증분은 Release Contract에도 연결한다. 공유 db_contract_v24와 image_db 변경은 DB 전체 검사로 보낸다. APP이 실행하는 업그레이드 스크립트와 검증 도구도 APP·RAG·PIPE에서 검사한다. 기존 versioned 허용 목록과 full 조건을 유지한다. |
| 릴리스 정책·정의 | Database와 Release Contract. 승인·발행·영수증은 별도 절차다. |
| Nginx·감시 | reverse-proxy는 WEB, app01 또는 로컬 인증 설정은 APP, pipe01·web01-pipe는 PIPE도 검사한다. DNS는 Monitoring CI를 추가로 실행한다. 실제 DNS 변경 검증은 별도다. |
| Plane·Discord | #210의 Plane Notify CI는 해당 브랜치가 제공한다. Discord 모듈(.github/scripts/discord_*.py)은 카드 하나만 바뀌어도 두 알림 계약 검사를 모두 실행한다. 카드 브랜치를 통합할 때 두 CI 파일의 workflow_call을 유지하고 PR paths를 중복 등록하지 않는다. 알림 자체는 변경하지 않는다. |
| 문서·인프라 코드 | RAG 판정 단계에서 문서 인코딩과 병합 표식을 검사한다. Terraform .tf·.tfvars는 fmt, ansible·ansible-vm 디렉터리 YAML은 Psych 파싱만 한다. 기준 dev에는 해당 IaC 입력이 없다. 별도 IaC 후보 d8a1bc24를 임시 폴더에 추출해 Terraform 1.14.3으로 12개, Ruby 3.3.8 Psych로 31개를 확인했다. 플레이북 3개는 로컬에서 별도로 syntax-check를 통과했다. GitHub 러너의 도구 가용성은 미검증이다. 도구가 없으면 실패한다. 초기화·plan·서버 접속은 하지 않는다. |
| 공통 판정기 | 서비스 검사와 DB 전체 검사. 별도 보조 입력 검사기는 RAG 단계에서 실행한다. |

파일 삭제와 이동은 기존 경로의 서비스도 선택한다. 문서와 IaC 정적 검사는 남아 있는 파일에 수행한다. [서비스 코드](../../.github/scripts/classify_changes.py)와 [DB 코드](../../infra/database/tests/classify_database_changes.py)를 함께 검토한다.

## 병합 전 최종 회귀 점검

**#216을 먼저 반영한다.** 실제 #210의 과거 이벤트를 재생하면 #217 단독은 깊이 2에 7203e37c가 없어 서비스·DB 비교가 모두 실패한다. #216을 합친 트리에서는 같은 깊이로 15개를 판정한다. 깊이 1은 부모를 확인할 수 없어 실패한다. 실패 시 두 판정기 모두 생략을 허용하는 출력을 남기지 않는다. 독립 승인 후 #216이 반영되면 #217에 최신 dev를 반영해 필수 검사를 다시 확인한다.

| 변경 또는 사건 | 실행할 검사 | 생략 가능한 작업 |
| --- | --- | --- |
| dev를 먼저 병합해 갱신한 PR, 일반 병합, rebase, squash | PR은 검증한 첫 부모와 통합 트리, push는 before와 결과의 전체 차이로 판정 | dev에만 있던 경로의 중복 검사 |
| WEB 정적 자산만 변경 | WEB·HTTP 계약 | APP·RAG 본시험과 PIPE·DB 리허설 |
| WEB 세션·템플릿 | WEB·APP·RAG·PIPE 및 DB full | APP·PIPE 이미지 발행 |
| APP API 일반 경로 | APP·RAG·MCP·WEB | PIPE·DB는 관련 입력이 없으면 생략 |
| 공통 requirements.txt | APP·WEB·PIPE·RAG·MCP·DB | WEB 이미지는 자체 의존성만 복사하므로 발행 생략 |
| PIPE worker | APP·RAG·PIPE·DB | WEB과 MCP는 추가 계약 변경이 없으면 생략 |
| DB 증분 SQL | Database·APP·PIPE·RAG·Release | 이미지 발행 |
| MON 또는 공통 릴리스 | Monitoring 또는 Release Contract. infra/release 코드는 DB full도 수행 | 무관한 서비스 빌드 |
| Plane Notify 또는 Discord 모듈 | #210의 Plane 전용 시험 또는 두 Discord 계약 검사 | PR 서비스 이미지와 DB 리허설 |
| 일반 문서, Terraform, Ansible | RAG 판정 단계의 문서 검사, fmt 또는 YAML 파싱 | 서비스 본시험·이미지·DB 리허설 |

모든 행에서 PR의 RAG 시험과 Verify versioned DB migrations 상태를 유지한다. 혼합 변경은 합집합을 쓴다. 이름 변경은 이동 전후 두 경로를 반영한다. WEB 수동 실행은 보호 dev와 일치하는 전체 승인 SHA를 요구한다. PR에서는 이미지를 발행하지 않는다.

### 보호된 dev의 이미지와 실행 비용

- UI만 바뀐 경우 WEB 이미지만 발행 대상으로 정한다. [APP Dockerfile](../../infra/app/Dockerfile)은 UI를 복사하지 않는다. 템플릿·세션 변경은 기존 호환성 시험을 계속 수행한다. #220의 6개 경로는 이 조건에 해당한다. API, PIPE 또는 루트 의존성이 함께 바뀌면 해당 이미지도 발행 후보가 된다. 서명·증명·보호 브랜치 조건은 유지한다.
- DB의 세 고정 backend 스냅샷은 같은 requirements.txt를 사용하지만 루트 파일과는 다르다. 각 잡에서 대상 SHA를 먼저 검증하고 해당 스냅샷의 파일을 pip 다운로드 캐시 키로 쓴다. 캐시 적중 여부와 관계없이 설치를 수행한다. 첫 시험에서 같은 의존성의 캐시가 PR과 작업 브랜치에 따로 저장됐고 네 잡이 같은 키의 저장을 재시도했다. 최종 구성은 OS·아키텍처·Python 버전·고정 스냅샷의 requirements.txt SHA-256으로 복원한다. 보호 dev의 정상 push에서 성공한 #68 잡만 캐시가 없을 때 저장한다. PR과 작업 브랜치에서는 저장하지 않는다. 캐시가 없는 첫 실행의 절감은 가정하지 않는다.
- 서비스별 설치 환경과 PostgreSQL은 공유하지 않는다. APP 업그레이드와 PIPE 검증은 서로 다른 러너에서 독립적으로 이미지를 만든다. 릴리스·DB의 공통 시험과 두 Discord 계약의 중복 부분도 독립적인 실패 검출을 위해 유지한다. 배포·마이그레이션·승인·영수증에는 새 취소 정책을 적용하지 않는다. 다섯 CI의 시험 아티팩트 업로드는 없고 별도 발행·승인·영수증 증빙의 보존 설정은 유지한다.
- 카드 후보 e89921f는 discord-notification-ci.yml 및 deployment-notification-ci.yml의 트리거가 충돌한다. #167의 app-ci.yml은 기존 dev와도 충돌한다. 두 경우 모두 통합 전에 담당자끼리 확인한다.

## 실측과 추정

12월 23일 실행된 PR #200 `8e298f51`, #201 `d3b79259`, #210 `c74ba5a1`의 최신 시도에서 서비스 CI만 표본으로 골랐다. 알림 발송 실행은 제외했다. 경과 시간은 첫 잡 로그부터 마지막 잡 로그까지, 잡 합계는 각 잡 로그의 시작과 끝 차이를 더한 값이다. 대기열·청구 단위·러너 초기화가 포함된 과금 시간과 차이가 있다. 본시험은 서비스 시험이나 리허설까지 수행한 워크플로 수다.

| 서비스 | 실행 | 본시험 | 평균 경과(초) | 최대 경과(초) | 잡 합계(초) | 원본 실행 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| APP CI | 3 | 2 | 444.4 | 684.0 | 1312.8 | [#201](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300159675) · [#200](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300151488) · [#210](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51291173014) |
| WEB CI | 3 | 2 | 28.3 | 41.7 | 84.8 | [#201](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300159696) · [#200](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300151662) · [#210](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51291173228) |
| Pipeline CI | 3 | 3 | 85.1 | 86.8 | 255.4 | [#201](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300159883) · [#200](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300151638) · [#210](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51291173269) |
| RAG CI | 3 | 2 | 209.0 | 371.2 | 603.8 | [#201](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300159702) · [#200](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300151517) · [#210](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51291173019) |
| Database CI | 3 | 2 | 139.0 | 207.9 | 602.3 | [#201](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300159823) · [#200](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300151521) · [#210](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51291173526) |
| Plane Notify CI | 1 | 1 | 8.9 | 8.9 | 8.9 | [#210](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51291173040) |

PR별로 5·5·6회, 총 16회 중 본시험 12회다. 실행된 잡 31개, 생략 17개, 로그 합계 2,868.0초다. 최신 결과 실패 0건, 동일 HEAD와 워크플로 ID 중복 0건이다. Actions API에서 16개 모두 run_attempt가 1이라 재실행은 0건이다. push와 PR은 검증 목적이 달라 중복으로 집계하지 않았다.

| #210 | 변경 전 실측 | 후보 재현 또는 추정 |
| --- | --- | --- |
| 경로 | 50 | GitHub의 f2625563 원본에서 15개 확인. 7203e37c에서 c74ba5a1까지의 변경 집합과 일치 |
| 서비스 본시험 | 6개 | Plane Notify 1개 예상. 기존 [격리 시험 127건](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51291173040/job/158442515574) 성공 |
| 직접 실행한 Docker build | APP 잡 4회, WEB 1회, PIPE 1회 | 해당 명령 6회 생략 예상. 두 잡에서 현재 PIPE 이미지를 각각 빌드했다. 스크립트 내부 빌드는 제외했다. |
| DB | versioned 리허설 | none과 필수 결과 보고. 리허설 생략과 시험 성공을 구분한다. |
| 잡 로그 합계 | 1,188.6초 | APP validate 631.0초, MCP 30.7초, DB 설정 3.4초와 리허설 172.1초 등 독립 잡 837.2초가 생략 대상이다. 나머지 잡의 설치·시험 단축과 판정 오버헤드는 미산정이다. |

837.2초는 기존 로그에 근거한 예상 생략량이다. 병렬 실행이 포함돼 PR 완료 시각이 그만큼 빨라진다는 뜻은 아니다. 같은 PR을 수정 후 Actions에서 다시 실행한 실측은 없다.

### 러너 점유 시간과 표본 범위

[Actions 실행 목록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions?query=event%3Apull_request)에서 2026-12-23 17:52:18부터 12-24 14:07:16 KST까지 생성된 PR 실행을 별도로 집계했다. 이 구간에는 개선 작업 자체의 실행도 있다. 개선 전후 비교에는 위 #210 단건만 쓴다.

- #200·#201·#210·#216·#217에서 각각 5·5·6·6·22회로 총 44회다. PR당 8.8회, 서로 다른 HEAD 7개당 평균 6.29회다. 워크플로 성공 38회, 취소 6회, 실패 0회다. 취소된 실행 중 DB 집계 잡 실패가 2건 있다. 동일 PR·HEAD·워크플로 중복과 재시도는 모두 0회다.
- GitHub REST의 실행별 jobs에서 생략을 제외하고 completed_at과 started_at의 차이가 양수인 91개를 합하면 8,048초다. 앞 표의 16개 실행은 같은 방식으로 2,961초, #210은 1,220초다. 로그 구간과 달리 준비·정리 시간이 포함될 수 있다. 과금액으로 환산하지 않는다.
- #210에서 독립 잡 네 개의 점유 시간 848초와 WEB·PIPE·RAG의 생략 가능한 단계 327초를 합하면 1,175초다. 다른 단계 시간이 같다고 가정하면 잔여 시간은 45초다. 새 판정의 오버헤드와 캐시 차이는 측정하지 않았다. 이 추정과 위 로그 기반 837.2초는 겹치므로 더하지 않는다.

## CI와 CD 경계 및 복구

1. 최신 PR에 한해 이전 실행을 취소한다. push·병합 큐·수동 실행에는 개별 실행 ID를 붙인다. DB의 기존 취소 조건은 유지한다. 격리 PostgreSQL은 기존 개별 러너와 임시 환경에 둔다.
2. PIPE·RAG의 pip 다운로드 캐시 키 입력을 루트 요구사항 파일로 고정한다. WEB·MCP는 각 추가 의존성도 사용한다. 토크나이저는 APP Dockerfile의 고정 체크섬으로 캐시 적중 시에도 검증한다. 불일치하면 실패시키고 원본과 고정 버전을 대조한 뒤 캐시 키를 새로 잡는다.
3. APP은 과거 두 소비자 소스를 git archive로 읽어 전체 이력이 필요하다. 기존 DB 병렬 리허설과 서비스별 독립 실행을 유지한다. 검증·발행 간 BuildKit 캐시와 이미지 전달을 공유하지 않는다. 별도 서명 절차를 보존하며 기존 증빙 아티팩트와 보존 기간은 변경하지 않는다. 동일 잡의 Docker 레이어는 재사용할 수 있다. 서로 다른 러너에서 같은 PIPE를 검증할 때는 계속 별도 빌드한다. 전송·검증 비용과 보호 브랜치의 캐시 격리를 실측하기 전까지 PR에서 발행용 Buildx 캐시나 이미지를 쓰지 않는다.
4. dev 규칙의 [필수 검사](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/rules/28641817?ref=refs%2Fheads%2Fdev)는 Verify versioned DB migrations다. 별도 dev 브랜치 보호에서 RAG 시험도 필수다. 두 검사 모두 최신 기준이 필요하다. 독립 승인 1명, 새 push 시 이전 승인 무효화 및 리뷰 대화 해결 조건을 유지한다. PR에서는 배포하지 않는다. 보호 dev의 적격 push 또는 기존 WEB 수동 승인 경로에서 이미지 검증·발행·Digest 증명을 거친다. [배포 순서](deployment.md)와 [승인 및 추적](security-observability.md)에 따라 릴리스·Environment 승인과 이전 DEPLOYED 영수증을 확인하고 서버가 Pull한다.
5. 판정 오류가 나면 병합을 멈추고 이벤트와 checkout의 부모, Git 이력, DB base 출력을 대조한다. 불일치한 과거 실행 결과를 재사용하지 않는다. 필요하면 후속 최적화를 먼저 원복하는 PR을 제출하고 #216의 비교 수정은 별도로 판단한다. 실제 서비스 장애는 [기존 복구 절차](recovery.md)를 따른다.
