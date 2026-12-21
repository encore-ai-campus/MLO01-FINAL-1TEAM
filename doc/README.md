# 업무톡 팀 배포 가이드

**GitHub 조회 2026-12-15 00:19 UTC** · [개발 통합 브랜치 `dev` · f3ab444](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/f3ab444d8acce0549e8b96f6143ac9be2a21428e) · [기본 브랜치 `main` · c67ad03](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/c67ad03203b097f979e4f9a173d249abcec3faec)

코드를 병합하면 GitHub Actions가 변경 범위를 판정합니다. 서버에 반영됐는지 확인하려면 **해당 서버의 적용 기록과 사용자 기능 점검 결과**를 함께 확인하세요. 예를 들어 DB01의 배포 결과가 있어도 로그인 화면이나 문서 처리 워커까지 교체됐다는 뜻은 아닙니다.

| 지금 하려는 일 | 먼저 볼 문서 |
| --- | --- |
| 변경 파일에 맞는 검사를 확인하고 PR을 올리기 | [변경 범위와 필수 검사](ci.md) |
| APP·PIPE·WEB을 배포하거나 MON·DC·FW 설정을 바꾸기 | [서버별 적용과 복구](deployment.md) |
| DB 증분을 제출하거나 릴리스 승인·결과를 확인하기 | [DB01 마이그레이션과 승인](database.md) |
| 서버를 다시 켠 뒤 상태를 대조하고 배포 결과를 인계하기 | [점검 순서와 인계 양식](handoff.md) |
| 승인 환경의 사용자 흐름과 접근 제어를 시험하기 | [전체 서비스 통합 시험](integration-tests.md) |
| 직접 실행한 격리 시험과 대역·제약 확인 | [격리 실행 결과 및 재현 방법](isolated-checks.md) |
| 운영에 영향을 주지 않고 장애와 복구를 재현하기 | [장애 및 복구 시험](failure-recovery.md) |
| 지연·처리량·자원·복구 시간을 비교하기 | [성능 측정과 후속 계획](performance.md) |
| 열린 PR의 선행 조건과 검토 우선순위를 확인하기 | [열린 PR 분류](pr-triage.md) |

## 서비스별로 어디까지 자동화돼 있나요?

지속적 통합(Continuous Integration, CI)은 변경 사항을 검사합니다. 이 프로젝트의 지속적 전달(Continuous Delivery, CD)은 검사한 산출물과 승인 증빙을 준비합니다. 실제 적용은 아래의 서버별 절차를 따릅니다.

| 대상 | GitHub가 수행하는 일 | 실제 반영 방식과 완료 기준 |
| --- | --- | --- |
| APP01 · 검색·질의응답 API | RAG·APP 검사, 해당 변경의 `dev` 이미지 발행과 출처 증명 | 서버가 로컬 승인 이미지로 교체하고 검색·인증 응답 확인 |
| PIPE01 · 문서 접수·처리 | 접수·워커 시험과 이미지 빌드 | 승인 이미지로 접수 API와 워커를 따로 시작한 뒤 게시 결과 확인 |
| WEB01 · 화면·프록시 | 화면과 API 연동 검사, 빌드 | 수동 발행 경로는 기본 브랜치 등록 대기. 승인한 후보를 검증한 뒤 Nginx 경로 전환 |
| DB01 · PostgreSQL | 증분 이력, 격리 복원, 적용 리허설 및 릴리스 검증 | 대상과 버전에 맞는 승인 절차를 거쳐 적용 이력·결과·저널 대조 |
| MON01 · 모니터링 | 설정 검사, 수동 배포 요청 검증 | `main`의 자체 호스팅 러너는 최초 설치용. 기존 설치는 사이트 설정을 보존해 갱신 |
| DC01 · 디렉터리·DNS·인증서 | 전용 자동 배포 없음 | 승인된 관리 작업 후 실제 호출 지점에서 이름 해석·인증·인증서 검증 |
| FW01 · 방화벽·라우팅 | 전용 자동 배포 없음 | 승인된 관리 작업 후 허용·차단 경로와 관리 연결 확인 |

## 변경부터 완료까지

```mermaid
flowchart TD
    A["작업 브랜치에서 PR 제출"] --> B{"필수 검사와 리뷰 통과?"}
    B -->|수정 필요| A
    B -->|통과| C["dev 병합 후 변경 범위 확인"]
    C --> D{"서버 변경이 필요한가?"}
    D -->|문서만 변경| E["검사 결과와 문서 링크 공유"]
    D -->|서비스 변경| F["대상·버전·승인·복구점 확인"]
    F --> G{"서버와 선행 서비스가 준비됐나?"}
    G -->|미확인| H["영향받는 배포 보류"]
    G -->|준비 완료| I["대상 서버에 적용 후 기능 점검"]
    I --> J{"실제 적용과 기능 확인?"}
    J -->|실패 또는 불명확| K["후속 전환 중지 및 복구 판단"]
    J -->|확인| L["결과와 근거 인계"]
```

서버 PC가 꺼져 있어도 GitHub 호스팅 러너의 검사와 격리 DB 리허설은 진행할 수 있습니다. 서버에 연결되지 않으면 배포 상태는 **현장 확인 대기**로 기록합니다. 실제 시스템의 전원, 타이머, 실행 버전은 이 문서 작성 시점에 원격으로 점검하지 않았습니다.

## 이번 검증에서 확인한 범위

기준 소스에서 기존 시험 2,339건이 통과했고 말뭉치가 필요한 2건은 건너뛰었습니다. PostgreSQL 통합 203건을 포함합니다. [격리 실행 기록](isolated-checks.md)에서 실제 연결한 구성과 대체한 서비스를 확인하세요. 실제 7대 서버 환경의 통합·장애 시험은 미검증입니다.

## 확인된 기록과 미반영 변경

| 시점 | 확인한 내용 | 확인 범위 |
| --- | --- | --- |
| 11월 23일 | [MON01 배포 작업 성공](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/45115120371) | 당시 중앙 모니터링 배포와 헬스 체크 |
| 12월 8일 | [RAG API 이미지 발행 성공](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/47972599383) | 레지스트리 발행과 출처 증명 |
| 12월 10일 | [DB01 v2.3 서명 결과](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48505274820) | 팀 개발 DB의 `DEPLOYED` 관측. 호스트 저널 종결은 현장 확인 필요 |
| 12월 12일부터 | [DB CI 개선 브랜치 격리 검증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48943533525) | 당시 브랜치 간 시험 비교. 관련 변경은 [병합 커밋 `9185fb9`](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/commit/9185fb9)로 `dev`에 들어갔습니다. |
| 12월 14일 | [DB01 기본 v2.4 적용·서명 등록 확인](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/139#issuecomment-7685925528) | `20261208_00~03` 각 1회 성공, 릴리스 3 `DEPLOYED`. APP·PIPE·WEB 전환 증빙은 별도 |
| 12월 14일 | [APP 이미지 발행·출처 증명](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49208131822/job/151382260282) | `dc5673b` 이미지의 레지스트리 발행 확인. 서버 적용과 사용자 검증 별도 |
| 릴리스 4 | [후속 가드 독립 실행 승인 작업](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49209944692) | `20261208_04`의 보호 브랜치 병합과 서명 매니페스트 확인. Environment 승인 후 1차 승인 문서 발행 실패, 2차 생략. [DB01 현장 적용·영수증 미확인](database.md) |

12월 12일 개선 브랜치는 검증 방식을 변경한 별도 작업입니다. [12월 10일 전체 DB CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/48495695497)와 위 개선안의 전체 검증 실행을 비교하면 111초에서 85초로 줄었습니다. 서로 다른 러너에서 실행한 두 사례이며 현장 배포 시간과는 별개입니다.

기존 [7대 서버 아키텍처 기록](../docs/cicd/README.md)은 12월 8일 기준입니다. 이후의 DB 배포 이력은 위 서명 기록과 [DB01 승인 절차](database.md)를 함께 살펴보세요. 가상화·네트워크·접근의 기준은 [GitHub PR #108 — docs: 서버·네트워크·시스템 보안 인수인계 (MLO01FINAL-99~101)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/108), Linux 관리자 권한·sudo 복구의 기준은 [GitHub PR #169 — [Docs] Linux 서버 관리 계정의 sudo 적용·복구 절차](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/169)에 있습니다. 변경을 병합할 때 이 문서의 기준 커밋, 실행 링크와 적용 상태를 같이 갱신합니다.
