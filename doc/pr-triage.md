# 열린 PR 분류

[GitHub 열린 목록](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pulls) · 2026-12-15 00:19 UTC 조회 · `dev` `f3ab444` 기준 **37건**. 이 PR도 수정본을 올리기 직전의 HEAD로 기록했다. 표의 숫자는 같은 PR을 한 번만 센 값이다.

즉시 병합은 Draft 해제, 최신 기준 브랜치, 충돌 없음, 최신 독립 승인·필수 검사·대화 해결, 팀의 명시적 보류 해제를 모두 충족할 때만 분류한다. [보호 규칙](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/rules/28641817)과 [팀 승인 정책](../CONTRIBUTING.md)에 따라 실제 병합은 관리자가 결정한다.

- [DB01 릴리스 4](database.md)의 등록된 `DEPLOYED` 영수증 확인 후 #134 → #177 → #127 순으로 최신 HEAD와 검사를 다시 확인한다. #182도 별도 보류가 있다. 네 PR은 이번 조회에서 `CLEAN`·승인·CI 성공이었으나 팀 순서를 적용했다.
- #149·#156–#161·#163·#187은 Draft이며 합산 검사 실패다. #141·#143·#145·#147의 과거 승인은 해제됐다. #119·#123·#137은 dev 이외 브랜치 대상으로 동일한 필수 검사 결과를 가정하지 않는다.
- 중복은 기능 대조 대상이고 종료 검토는 증빙 보존과 작성자 확인이 필요한 목록이다. [E03·E04·E09](integration-tests.md)에서 고유 기능과 #172 실제 종단을 대조할 때까지 #119·#123 종료를 보류한다.

## 즉시 병합 가능 · 0건

현재 팀 보류와 선행 조건까지 해소한 대상은 없다.

## 독립 승인 대기 · 4건

| PR | HEAD | 범위 | 우선 확인할 조건 |
| --- | --- | --- | --- |
| [#108](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/108) | `9596edc` | 운영 인수인계 | 기존 승인 있음. dev보다 뒤처져 갱신 후 CI와 승인 유효성을 재확인 |
| [#164](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/164) | `4967762` | 팀 배포 가이드 | 변경 요청. E03·E04·E06·E09 보완 후 새 HEAD에서 재리뷰 |
| [#169](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/169) | `c6d550b` | sudo 적용·복구 | dev 반영과 독립 리뷰 필요 |
| [#172](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/172) | `ef4e97c` | v10 WEB | 변경 요청 상태. #145 상세 API 의존과 비활성 처리 보완본 재검토. 전환은 #134와 E04·E09 확인 후 |

## 선행 PR 의존 · 12건

| PR | HEAD | 범위 | 우선 확인할 조건 |
| --- | --- | --- | --- |
| [#127](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127) | `03f64f6` | 백엔드·감사·Worker | 승인됨. [#134 → #177 이후 분류기 병합과 재검사](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/127#issuecomment-7690310595). PIPE 전환은 가드·청크 이관과 #141 필요 |
| [#137](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/137) | `9e2088d` | HR 가입·화면 | Draft. #129 브랜치가 대상. 병합 후 dev로 전환해 신규 쓰기·접근 검증 |
| [#141](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/141) | `acf7dbb` | 청크 이력 | 먼저 #127 반영. 청크 이관 검증 후 동시 전환 |
| [#143](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/143) | `a2532f8` | 검색 어댑터 | 먼저 #141 반영. PG 어댑터 회귀 확인 |
| [#156](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/156) | `ce2bed7` | 모듈 분리 | 먼저 #149 반영 후 검사 실패 해소 |
| [#157](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/157) | `14c5dee` | LLM 설정 | 먼저 #156 반영 후 설정 회귀 확인 |
| [#158](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/158) | `d9dbb96` | QA 프롬프트 | 먼저 #157 반영 후 인용 계약 검증 |
| [#159](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/159) | `343157a` | 검색 평가 | 먼저 #158 반영 후 평가 입력과 CI 대조 |
| [#160](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/160) | `6ba979d` | 멀티턴 QA | 먼저 #159 반영. 별도 분기의 권한·품질 확인 |
| [#163](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/163) | `4b5dd15` | 평가 지표 | 먼저 #159의 평가 도구와 캐시 계약 확인 |
| [#177](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/177) | `9affc22` | 권한·설정 리허설 | 승인됨. [릴리스 4와 #134 병합 직후 dev 갱신](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/177#pullrequestreview-6324938652). 사이에 PIPE 런타임 변경 보류 |
| [#187](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/187) | `8e57011` | Apache AGE 도입부 | Draft, 검사 실패. #159 위에 쌓인 검색 계약·그래프 저장소 경계. 기본값 PG. AGE 확장 설치·설정·전환은 별도 검증 |

## DB 증분 의존 · 6건

| PR | HEAD | 범위 | 우선 확인할 조건 |
| --- | --- | --- | --- |
| [#134](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/134) | `c987e67` | WEB·PIPE 이미지 발행 | 승인됨. [`20261208_04` 적용과 서명 영수증 등록 후](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/134#pullrequestreview-6324938222) #177보다 먼저 |
| [#145](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/145) | `5d6b143` | 문서 관리 1부 | 먼저 #143 반영. `20261209_01` 검수 권한과 APP 상세 API 확인 |
| [#147](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/147) | `33fc97a` | 승인·복원 API | 먼저 #145 반영. `20261209_02` 결과 기록과 Worker 확인 |
| [#149](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/149) | `e1799e2` | 설정 API | 먼저 #147 반영. `20261209_03`과 부서 소유권, #177의 리허설 확인 |
| [#161](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/161) | `025f556` | 지정 검수자 | 먼저 #158 반영. `20261210_01`·설정과 PIPE 열별 권한 필요 |
| [#182](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/182) | `493f7e3` | 배포 승인 알림 | 승인됨. [릴리스 4 영수증과 관리자 승인까지 보류](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/182#pullrequestreview-6326113748). 알림 코드 자체의 SQL 의존성은 없음 |

## 중복 구현 · 3건

| PR | HEAD | 범위 | 우선 확인할 조건 |
| --- | --- | --- | --- |
| [#119](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/119) | `8fd856a` | 로그인·적재 상태 | 기능 브랜치 대상·충돌. #152·#172와 겹침. 고유 SSE·모바일 동작 대조 전 보존 |
| [#123](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/123) | `63146ef` | 그룹웨어 데모 | Draft, #119 브랜치 대상. 초기 자격증명 복사·숨김과 SSE, 데모 동작 검증 전 보존 |
| [#162](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/162) | `a08da72` | v10 UI 원안 | Draft. #172로 선별 반영한 화면·제거된 데모와 원본 차이 검토 |

## 후속 개발 · 7건

| PR | HEAD | 범위 | 우선 확인할 조건 |
| --- | --- | --- | --- |
| [#129](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/129) | `2757c38` | 일회용 비밀번호 | HR 승인과 링크 재발급·전달, DB 쓰기 정책 확정 후 E03 |
| [#173](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/173) | `0314c86` | AD 설계 | 승인 2건. Draft 유지 중. 구현·디렉터리 실제 적용 별도 |
| [#174](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/174) | `f2634ba` | OU·부서 그룹 | 시험 대상과 최종 그룹 매핑 대조 |
| [#175](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/175) | `766e95c` | WinRM HTTPS | 복구 경로와 독립 리뷰 확인 |
| [#183](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/183) | `9263818` | DNS·MON 표준화 | 설정 후보와 현장 관측 분리, 복구 확인 |
| [#185](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/185) | `8fda447` | Discord 채널 분리 | 기본 비활성 후보. 독립 승인·전송 검증 후 담당 작업방에서 전환 |
| [#188](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/188) | `0f70b49` | AD Worker | 격리 정책·인증서 검증 후보. #173 설계와 실제 LDAP·위임·비밀 저장소 계약 구분 |

## 종료 검토 · 5건

| PR | HEAD | 범위 | 우선 확인할 조건 |
| --- | --- | --- | --- |
| [#78](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/78) | `2d33b7e` | 중간발표 자료 | 발표 기준일의 증빙 보관 위치와 인수 여부 확인 |
| [#82](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/82) | `455908f` | DB 권한·TLS 증빙 | 독립 격리 SQL의 미반영 항목과 보존 경로 확인 |
| [#152](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/152) | `ec2e498` | WEB 통합 후보 | 기존 승인 해제. #172 종단과 #119·#123 고유 기능 보존, 담당자 동의 전 유지 |
| [#166](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/166) | `4298da0` | 기본 v2.4 증빙 | Draft·충돌. 릴리스 3과 차이를 확인한 뒤 격리 결과 보존 |
| [#167](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/167) | `9278296` | 후속 증분 증빙 | Draft·충돌. #177에 옮긴 범위와 남은 검수·설정 시험을 분리 보존 |
