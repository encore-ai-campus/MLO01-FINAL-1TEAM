# API 명세 — 법령 조회

- **판** v1.0 · 2026-12-26(`dev` 병합 완료)
- **적용 범위** 2경로 구현 · 검토 완료. v1.0 범위 밖의 후속 경로입니다.
- **작성**: 백엔드
- **목록 · 구현과 맞추기**: `api.md`
- **공통 규칙**: `api/common.md` (주소, 인증, 상태 코드, 오류 모양, 공통 값)
- **근거**
  - 경계 계약(`boundary_contract.md`) 4.15(법령), 1.3(`law_reference` · `law_chunk`)
  - `architecture/pipeline.md` §7(법령 동기화), `architecture/builder.md` 5.1(사규 빌더가 부르는 모양)
  - 회사 설정 `law_sync`([정책 설정](policy_settings.md) 3.11)
- **검토**: 사규 빌더 담당, 서브기획(법령을 보여 주는 화면)

## 1. 개요

- **하는 일**: 기준일에 시행 중인 법령의 조문을 찾고(3.1), 법 하나의 조문을 모두 봅니다(3.2). 사규 빌더가 근거로 쓸 조문을 고르고, 검색 결과의 "관련 법령"에서 조문 전체를 열 때 씁니다.
- **데이터**: 법제처 국가법령정보센터의 법령과 행정규칙. 처음은 법령팩으로 넣고 날마다 02:00 에 법제처와 맞춥니다.
- **받는 앱**: 서버(`rag_api`)
- **누가 쓰나**: 승인된 임직원(`ACTIVE`)이면 누구나. 공개 자료라 역할이나 부서로 가르지 않습니다. 로그인하지 않았으면 `401 UNAUTHENTICATED`, 승인 전 · 거절 · 막힌 계정과 이용 종료일이 지난 계정은 `403 ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED`.
- **감사**: 남기지 않습니다. 사내 정보를 본 일이 아닙니다. 접근 로그에는 검색어가 남지 않습니다.
- **출처 표시**: 법령을 보여 주는 화면은 응답의 `source`(법제처 국가법령정보센터)를 함께 적습니다. 이용 조건입니다.

## 2. 법령 번호와 기준일

- **`law_id`** 는 개정돼도 바뀌지 않는 번호입니다. 법령은 숫자 여섯 자리(`001872` 근로기준법), 고시 · 예규 같은 행정규칙은 `ADM-` 뒤에 0 으로 시작하지 않는 숫자(`ADM-22093`)입니다.
- **`as_of_date`** 는 `YYYY-MM-DD` 입니다. 비우면 오늘(한국 날짜)입니다. **앞날도 됩니다.** 2027-02-01 에 시행할 규정을 12월에 쓰면, 그날까지 시행될 개정판의 조문을 봅니다.
- **지난 날짜는 가진 판까지만 됩니다.** 법령팩에 든 첫 판보다 앞 날짜면 보기는 `404` 이고, 찾기에서는 그 법만 빠지며 따로 알리지 않습니다. 예: 근로기준법은 2026-12-10 판부터 있습니다. 기준일이 오늘보다 앞일 필요가 없으면 오늘로 묻습니다.
- **`future_known`** 이 `false` 면 앞으로 바뀔 판을 알 수 없습니다. 행정규칙이거나(법제처가 시행 예정 판을 주지 않음) 법령 받기를 끈 회사입니다. 앞날 기준일에 이 값이 `false` 면 화면이 "시행 전에 바뀌었는지 다시 확인하세요"를 보여 줍니다.

## 3. 기능

성공 응답은 `Cache-Control: private, no-store` 입니다.

### 3.1 조문 찾기

```
GET /api/v1/laws?q=연차 유급휴가&as_of_date=2027-02-01&limit=10
```

| 입력 | 필수 | 설명 |
|---|---|---|
| `q` | ○ | 찾을 말. 길이는 회사 설정 `request_limits.search_query_max_chars`(기본 200자) |
| `as_of_date` | | 기준일. 2절 |
| `limit` | | 조문 수. 기본 10, 최대 30(회사 설정 `request_limits`) |

```json
{"laws": [{"article": "제28조", "heading": "연차유급휴가",
           "text": "제28조(연차유급휴가) ① 기관의 장은 기간제근로자의 연차유급휴가에 대하여 「근로기준법」 에서 정하는 바에 …",
           "law_id": "ADM-22093", "title": "고용노동부 기간제근로자 운영규정", "effective_from": "2026-05-19", "effective_to": null,
           "source_url": "https://www.law.go.kr/admRulLsInfoP.do?admRulSeq=2100000279470"}],
 "as_of_date": "2026-12-26", "future_known": false, "source": "법제처 국가법령정보센터",
 "status": {"complete": true, "is_fallback": false, "reason_codes": []}, "trace_id": "law-…"}
```

- 관련도순입니다. 같은 조문은 한 번만 나오고, 점수는 내보내지 않습니다. 관련 있는 조문이 없으면 빈 배열입니다. 기준은 검색의 "관련 법령"과 같습니다([통합 검색](search_documents.md) 3절).
- `future_known` 은 결과 가운데 하나라도 앞날을 알 수 없으면 `false` 입니다.
- `status` 는 통합 검색과 같습니다. 임베딩 서버가 멈추면 키워드로만 찾고 `is_fallback = true` 입니다.
- **조문을 정확히 아는 때는 찾기가 아니라 보기(3.2)를 씁니다.** "근로기준법 제60조"를 찾으면 시행령 제60조가 먼저 나올 수 있습니다.

### 3.2 조문 보기

```
GET /api/v1/laws/{law_id}?as_of_date=2027-02-01
```

```json
{"law_id": "001872", "title": "근로기준법", "effective_from": "2026-12-10", "effective_to": "2026-12-31",
 "articles": [{"article": "제1조", "heading": "목적", "text": "제1조(목적) 이 법은 헌법에 따라 근로조건의 기준을 정함으로써 …"}],
 "versions": [{"effective_from": "2026-12-10", "effective_to": "2026-12-31", "state": "in_force"},
              {"effective_from": "2027-01-01", "effective_to": "2027-06-09", "state": "scheduled"},
              {"effective_from": "2027-06-10", "effective_to": null, "state": "scheduled"}],
 "future_known": true, "source": "법제처 국가법령정보센터",
 "source_url": "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=286771&efYd=20261210", "trace_id": "law-…"}
```

| 필드 | 설명 |
|---|---|
| `articles[]` | 그날 시행 중인 판의 조문 전부. 부칙과 별표는 없습니다. 원문 주소에서 봅니다 |
| `.article` · `.heading` | `제60조` · `연차 유급휴가`. 삭제된 조문은 `heading` 이 `삭제`, 다른 자리로 옮겨 간 조문은 `이동` 입니다. 조문이 없는 행정규칙은 `Ⅱ` 처럼 장 번호가 오고, 나눌 수 없으면 `본문` 하나입니다 |
| `.text` | `제60조(연차 유급휴가)` 로 시작하는 조문 글 |
| `versions[]` | 가진 판의 목록. `state` 는 **오늘** 기준으로 `past` · `in_force` · `scheduled` 입니다. 화면이 "1월 1일부터 바뀝니다"를 보여 줄 수 있습니다 |
| `source_url` | 그 판의 법제처 화면 |

- 큰 법은 응답이 0.7MB 까지 됩니다.

## 4. 오류

| 상태 | 코드 | 때 |
|---|---|---|
| 401 | `UNAUTHENTICATED` | 로그인하지 않음 |
| 403 | `ACCOUNT_PENDING` · `ACCOUNT_REJECTED` · `ACCOUNT_INACTIVE` · `ACCOUNT_EXPIRED` | 승인 전 · 거절 · 막힌 계정, 이용 종료일이 지난 계정 |
| 404 | `NOT_FOUND` | (보기) 없는 번호이거나, 기준일에 시행 중인 판이 없음. 아직 시행 전 · 폐지 · 회사가 뺀 법을 서로 가르지 않습니다 |
| 422 | `VALIDATION_FAILED` | 번호 꼴이 틀림, 날짜가 `YYYY-MM-DD` 가 아님, 모르는 입력 |
| 429 | `RATE_LIMITED` | 호출 한도. 찾기는 검색(`search`) 몫, 보기는 원문 보기(`document`) 몫을 함께 씁니다 |
| 503 | `SERVICE_UNAVAILABLE` | DB 나 공용 호출 한도를 확인하지 못함 |

## 5. 바뀐 곳

- v1.0(2026-12-26). 처음 씀.
