# 업무톡 CI/CD 통합 검증과 실행 비용

2026-12-28 KST · MLO01FINAL-206 · `dev@6787c137` · [#216](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/216) → [#217](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/217)

## 발표용 흐름도

```mermaid
flowchart LR
  PR["PR 생성 · 갱신 · 대상 변경"] --> C{"병합 결과와 두 부모 검증"}
  C -->|실패| F["실패 보고 · 통합 보류"]
  C -->|일치| D["첫 부모와 병합 결과 비교<br/>이동 전후 경로 포함"]
  D --> S["서비스 시험과 계약 검사"]
  D --> G["RAG 시험<br/>Verify versioned DB migrations"]
  PR --> N["Plane Notify 전용 CI<br/>해당 경로 변경 시"]
  S --> R{"필수 상태 · 독립 리뷰<br/>최신 dev 확인"}
  G --> R
  N --> R
  R -->|승인 후 담당자 통합| B["보호 dev push 재검증"]
  B --> I["입력이 바뀐 이미지 발행<br/>다이제스트 서명과 검증"]
  B --> M["DB 이력과 릴리스 검증"]
  I --> A{"별도 배포 승인"}
  M --> A
  A -->|승인| E["대상별 실행 · 영수증 · 알림"]
```

두 PR의 통합 예상도다. Plane Notify는 #210에 있으며 전용 경로 필터를 사용한다. 배포 단계는 기존 별도 절차를 요약했다. 이번 검증에서는 실행하지 않았다.

## 변경 범위 회귀

[서비스 로그](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51530159245/job/159254333546)와 [DB 로그](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51530159260/job/159254334985) 모두 최신 #210을 50개로 판정했다. 이벤트 기준 `7203e37c`에서 실제 첫 부모 `6787c137`까지 35개가 섞였다. 이전 `f2625563`의 둘째 부모는 `c74ba5a1`, 재생성된 `f9adbe9f`의 둘째 부모는 `f8f62dd8`이다. 양쪽 모두 깊이 2로 checkout한 뒤 첫 부모와 비교하면 15개다. DB는 none이며 서비스 이미지 입력도 없다.

| 상황 | 확인 결과 |
|---|---|
| 최초 등록, 추가 push, dev 선행·최신화, 대상 변경 | 실행 SHA와 checkout, 둘째 부모와 이벤트 HEAD를 대조한다. 첫 부모가 실제 통합 대상이다. edited는 제목 변경도 재검사한다. |
| 일반 병합, rebase, squash, 이동·삭제 | PR은 병합 트리, 기존 push는 before와 실행 SHA를 쓴다. NUL 구분 전체 diff에 이동 전후 경로를 남긴다. |
| 충돌, 깊이 1, 다른 checkout·부모, 불완전한 diff | 정상 병합 트리가 없으면 통합을 보류한다. 실행된 판정기는 오류를 반환한다. 충돌로 이벤트가 없으면 상태 생성도 보장할 수 없다. |
| #217만 적용 | 과거 이벤트 기준이 얕은 이력에 없으면 비교 실패, 전체 이력에 있으면 혼입 가능. #216 선행 후 #217을 최신 dev와 다시 검증한다. |
| 수동 WEB, 새 infra 브랜치 | 보호 dev와 지정 SHA를 확인한다. 새 APP·DB infra push는 기존 예외에서만 origin/dev 공통 조상을 사용한다. |

## 소유 경로와 연관 검사

PR 기준으로 혼합 변경은 선택한 검사의 합집합이다. 표에서 제외한 고비용 단계는 생략 가능하다. 경로 분류와 필수 상태는 계속 실행한다. [서비스 분류기](../../.github/scripts/classify_changes.py)와 [DB 분류기](../../infra/database/tests/classify_database_changes.py)가 상세 기준이다.

| 변경 입력 | 실행할 검사 | 발행 후보 또는 생략 범위 |
|---|---|---|
| APP `infra/app/`, `apps/rag_api/` | 배포 실행기와 Compose는 APP, API는 APP·WEB·RAG·MCP. 인증은 PIPE·DB 추가 | APP Dockerfile·전용 ignore·API 소스는 APP 후보. 실행기 단독은 없음 |
| WEB `apps/ui/`, `infra/web/` | 정적 CSS·이미지·embed-widget은 WEB. 템플릿·로그인·세션은 APP·WEB·RAG·PIPE·DB | UI 소스·WEB Dockerfile·전용 ignore·의존성은 WEB만 후보 |
| PIPE `apps/rag_pipeline/`, `infra/pipeline/` | 소스는 APP·PIPE·RAG·DB, HTTP 접점과 인증은 WEB 추가. Dockerfile은 APP 업그레이드도 검사 | 소스는 APP·PIPE, PIPE 빌드 파일은 PIPE만 후보 |
| RAG·공통 `apps/rag_shared/`, `requirements.txt` | APP·WEB·RAG·MCP·PIPE. 이미지 DB 기능·DB 계약·인증은 DB도 실행. 루트 의존성은 DB·Release 추가 | APP·PIPE 후보. MCP 전용 의존성은 MCP만 |
| 환경·인증 프록시 | 루트·APP·DB의 .env.example, web01/web02 LOCAL 및 app01-web02 인증 경로는 APP·WEB·RAG·PIPE·DB | 환경 예시만으로 발행하지 않음 |
| Database `db/`, `infra/database/` | DB·PIPE. 버전 SQL·계약·공유 리허설은 APP·RAG도 실행. 마이그레이션·릴리스 명세는 Release 추가 | 한정된 버전 입력만 versioned, 그 밖의 DB 입력은 full |
| Monitoring `infra/monitoring/`, `infra/dns/` | Monitoring 검증 | 서비스 빌드 생략 |
| Release Contract `infra/release/`, DB 릴리스 정책·명세 | Release와 DB. release·approval·receipts 워크플로는 배포 알림 계약도 실행 | 승인·영수증 실행은 별도 |
| GitHub Discord, 배포 알림 | discord_* 모듈·discord-deployment 정의·해당 시험은 두 알림 계약. 일반 Discord 정의는 Discord, DB·MON CD 정의는 배포 알림 계약 | PR에서 실제 전송이나 이미지 발행 없음 |
| Plane Notify `infra/plane-notify/` 또는 전용 워크플로 | #210 격리 검사 | 타 서비스 빌드 생략 |
| 최초 관리자 `infra/rehearsal/first_admin/*.py` | RAG 판정 단계에서 Python 컴파일만 수행 | 별도 격리 DB의 실제 6개 시나리오는 미포함 |
| 문서·Terraform·Ansible | 문서 UTF-8과 충돌 표시, tf/tfvars fmt, Ansible YAML 구문. 실행 계획 내 파일과 MON·릴리스 소유 경로는 별도 판정 | 인프라 적용 및 서비스 발행 없음 |

## 8개 PR의 실측과 통합 예상

최신 표본 HEAD의 pull_request CI 41회가 모두 첫 시도에 성공했다. 알림 전송과 push 실행은 제외했다. PR별 최장 시간은 가장 긴 워크플로의 생성부터 최종 갱신까지, 러너 시간은 생략하지 않은 모든 잡의 시작부터 종료까지 합계다. 단위는 초다. 병렬 잡이 있으므로 두 열의 의미가 다르다.

A는 APP 전체, A′는 현재 APP 빌드·Compose·배포 안전성 단위 시험·APP/PIPE 업그레이드, W는 WEB, P는 PIPE, R은 RAG 본시험, M은 MCP, D는 DB full, V는 DB versioned, L은 Release Contract다. 모든 행에 RAG 판정과 DB 필수 보고가 있다. 각 행의 링크는 대표 실행이다.

| PR · HEAD · 경로 수 | 기존에 실행한 주요 검사 | 통합 후 예상 | 최장 실측→예상 | 러너 실측→예상 | 직접 빌드 실측→예상 |
|---|---|---|---:|---:|---:|
| [#200 LOCAL DB](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300151521) 8e298f51 · 8 | P D | A′ P R D L | 217→313 | 557→1,105 | 1→3 |
| [#201 WEB 로그인](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51300159675) d3b79259 · 35 | A W P R M | A W P R M D | 694→694 | 1,184→1,584 | 6→6 |
| [#210 Plane Notify](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51530159261) f8f62dd8 · 15 | A W P R M V 및 Plane | Plane | 724→32 | 1,368→37 | 6→0 |
| [#215 용어 사전](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51290185112) cb3d1896 · 34 | A W P R M D | A′ W P R M D L | 621→335 | 1,409→1,023 | 6→4 |
| [#218 DB A·B](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51529940292) 07c1506f · 7 | P D | A′ P R D L | 192→313 | 501→1,046 | 1→3 |
| [#219 APP 배포 실행기](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51522700583) 0c7545a2 · 7 | A | A | 725→725 | 736→736 | 4→4 |
| [#220 UI/UX](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51530667682) bd9003cc · 7 | A W R | A′ W P R D | 658→313 | 935→1,030 | 5→4 |
| [#221 최초 관리자](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51529673032) 4a57f40a · 3 | 판정 | Python 두 파일 구문 검사 | 25→25 | 28→28 | 0→0 |
| 합계 | | | 3,856→2,750 | 6,718→6,589 | 29→24 |

### 추정 방법과 한계

- 같은 SHA에서 통합 후 원격 재실행은 없었다. 실측 절감량은 미확정이다. 순감소 예상은 최장 시간 합계 1,106초, 러너 129초(1.9%), 직접 빌드 5회다. 러너 편차에 따라 순증도 가능하다. 병렬 PR 전체 경과 시간이나 청구 금액으로 해석하지 않는다.
- #210은 APP validate 702초, MCP 29초, DB 172+6초와 WEB 36초·PIPE 75초·RAG 311초의 단계를 덜어 37초를 남겼다. [이전 표본](ci-scope.md)의 1,220초와 다른 커밋이다. #215와 #220에서 빠지는 과거 소비자 세 단계의 합은 각각 391초와 379초다.
- 새 검사에는 표본 중앙값을 적용했다. APP validate 5건에서 과거 세 단계를 뺀 값은 243초, RAG 본시험 4건은 305초, PIPE 5건은 79초다. 기존 가벼운 잡 시간을 차감했다. DB full 3건의 판정·보고 외 잡은 중앙값 400초다. Release는 [#217 기존 실행](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/51530612929)의 5초를 적용했다. 새 구문 검사와 캐시 차이는 별도 가산하지 않았다.
- 최장 예상은 기존 병렬 실행 시간에서 생략 단계를 빼고 추가 워크플로와 비교했다. RAG 단독 313초, 가벼운 DB 32초, DB full 192초, A′ 276초를 대표값으로 사용했다. 큐 지연은 별도로 예측하지 않았다.
- 앞 표는 YAML에서 직접 호출하는 docker build만 센다. APP 전체 4회, A′ 2회, WEB·PIPE 각 1회다. 기존 10회가 빠지고 연관 검사에 5회가 추가된다. APP 로그의 v1.12 이미지 1개와 정상·실패 모의 이미지 3쌍까지 세면 64→38회다. PR의 레지스트리 발행은 0회다.
- [APP CI](../../.github/workflows/app-ci.yml)의 v1.12·v2.2·v2.1은 각각 과거 소스를 사용한다. 현재 앱·시험·WEB·허용한 버전 SQL 및 검증 파일만 바뀐 PR에서만 세 단계를 생략한다. 실행기·기본 SQL·레거시 fixture·빌드 정의·미분류 경로가 섞이거나 push 또는 merge group이면 기존 단계를 유지한다. DB 리허설 및 현재 이미지 검증은 별도로 유지한다.

## 보호 정책과 인계

- dev Ruleset의 `Verify versioned DB migrations`와 브랜치 보호의 `RAG 시험`은 모두 GitHub Actions 앱 15368의 strict 검사다. [DB 집계](../../.github/workflows/database-ci.yml)는 always()로 각 결과 조합을 검증하고 [RAG](../../.github/workflows/rag-ci.yml)는 본시험 생략 시에도 판정 잡을 유지한다. 독립 승인 1건, 새 커밋 시 기존 승인 무효화, 대화 해결 조건을 유지한다. main 규칙 조회는 빈 배열, 보호 조회는 404여서 보호 설정을 단정하지 않는다.
- 최신 PR 검증만 취소 대상으로 삼는다. 보호 dev 발행·다이제스트 증명·검증, CD·마이그레이션 실행·승인·영수증 정책을 건드리지 않는다. 기존 pip 캐시와 dev 전용 DB 저장, 아티팩트 보존 설정을 유지한다.
- #210의 test_card_policy.py는 이미 자동 수집한다. ci-card-proposal.patch는 공통 카드 코드와 test_shared.py·regression14.py가 들어올 때 적용한다. 독립 14조합은 별도 명령이 필요하다. ci-authority-proposal.patch는 그 다음 권한 코드와 test_access_provider.py 및 access.socket·access@.service가 함께 들어올 때 적용한다. 임시본에 코드와 CI를 이 순서로 적용해 파일 참조와 셸 문법을 확인했다. 현재 필수 등록은 없다. 대규모 혼합 PR은 전용 paths 필터와 실제 실행 여부를 별도로 확인한다.
- #221의 실제 시험은 #218 A·B와 #200 LOCAL이 적용된 전용 일회성 PostgreSQL 환경이 필요하다. 구문 검사 성공으로 기능 검증을 대체할 수 없다.
- 충돌 조율 범위는 .github/scripts의 ci_diff·classify_changes·verify_inputs와 시험, infra/database/tests의 DB 분류기와 시험, APP·WEB·PIPE·RAG·DB 및 네 계약 CI 워크플로다. #210의 plane-notify-ci.yml과 알림 카드 구현은 변경하지 않았다. 정리방은 #216 통합 후 #217 최신화, 두 필수 상태와 계약 검사, 독립 승인 및 미해결 대화를 다시 확인한다.

## 5차 실사례 · dev 선행 병합과 얕은 체크아웃

[#217 RAG 판정 실패](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52220046171/job/161483592575)와
[DB 필수 상태](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52220046260/job/161483816755)를 보존한다.
PR의 이벤트 기준은 `6787c137`이었고, #218이 선행 병합돼 실제 checkout `b0c3ac9a`의 부모는
`e75588b8`과 `b180c8a5`였다. #217 단독 실행은 깊이 2에 이벤트 기준 커밋이 없어 명시적으로 실패했다.
이벤트 기준을 무조건 더 가져오면 37개에 다른 변경이 섞인다. 실제 첫 부모와 비교하면 31개다.
두 목록에는 같은 경로의 편집도 있어 #218의 7개를 단순히 빼면 안 된다.

재현 시 원래 병합 객체를 보유한 로컬 저장소에서 빈 임시 저장소로 그 객체만 depth 2로 가져온다.
두 번째 부모가 이벤트의 PR HEAD인지 확인한다. #216의 ci_diff.comparison_base에 기존 이벤트와
실제 checkout SHA를 넣고 반환한 기준이 첫 부모인지 확인한다. 서비스와 DB 양쪽에서
git diff --name-only --no-renames -z 결과를 사용한다. 이벤트의 기존 기준을 찾을 수 없어도
검증된 부모를 사용할 수 있어야 한다. checkout과 이벤트 불일치, 부모 누락은 실패해야 한다.

#216 `784b0031`은 새 dev를 포함하고 변경 파일은 11개다. 별도 사본에서 판정 시험 24건,
#217과의 결합본에서 서비스 38건과 DB 15건이 통과했다. 최종 dev 최신화와 독립 승인은
#216이 정식 병합된 뒤 새 SHA 기준으로 다시 확인한다. 두 병합 사이 다른 PR은 병합하지 않는다.
