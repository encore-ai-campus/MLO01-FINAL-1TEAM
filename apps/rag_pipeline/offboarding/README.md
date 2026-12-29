# 퇴사자 폐기를 돌릴 때

`python -m rag_pipeline.jobs purge_offboarded` 는 퇴사한 사람의 이메일 · 사번을 문서의 글, 옛 조각 JSON, 원본에서 지웁니다. 날마다 새벽 묶음(03:00)의 맨 앞에서 1시간 50분까지 돌고, 못 끝낸 것은 다음 밤에 잇습니다. 설정은 `offboarding_purge` 입니다. **지운 것은 되돌릴 수 없습니다.** 확실하지 않은 것은 지우지 않고 알립니다.

## 1. 사람이 짚기

밤 작업이 고르지 않는 퇴사자(관리자가 바로 막은 사람, 설정을 켜기 앞에 나간 사람, 값이 너무 많은 문서에 있어 멈춘 사람)는 사람이 확인하고 짚습니다. 먼저 `--dry-run` 으로 지울 문서를 봅니다.

```
python -m rag_pipeline.jobs purge_offboarded --account <지울 계정의 user_id> --by <시키는 사람의 user_id> --dry-run
```

- 막힌 계정만 되고, `--by` 는 활성 계정이어야 합니다. 누가 짚었는지는 지우기 앞에 감사(`offboarding_purge`)에 남습니다. `--by` 는 적은 대로 믿습니다.
- 까닭 · 기다리는 날 · 지금 있는 문서의 수를 보지 않습니다. 짚은 뒤에 새로 생긴 문서는 `max_documents` 까지만 지웁니다.
- 활성인 사람도 쓰는 값은 지우지 않습니다. 그 뒤로 밤마다 이어지고, 계정이 되살아나면 멈춥니다.

## 2. 알림을 받았을 때

로그의 `raw_id` 가 아래 SQL 의 번호입니다. 문서 번호는 로그의 글에 있습니다. SQL 은 DBA 가 돌리고, 새벽 작업이 도는 동안에는 돌리지 않습니다.

| 로그의 `event` | 뜻 | 할 일 |
|---|---|---|
| `offboarding.unsure` | 줄이 나뉘어 그 사람의 이메일인지 남의 것인지 모름 | 문서를 읽고 남의 것이면 "넘기기". 그 사람의 것이면 고친 글로 새 판을 올림(지난 판의 글과 원본은 남음) |
| `offboarding.left`, `code` 가 `OPS:ORIGINAL_MISSING` | 지운 적이 없는 원본이 저장소에 없음 | 저장소의 주소가 맞는지, 옮기다 만 것이 아닌지 먼저 봄. 정말 잃었으면 "잃은 원본" |
| `offboarding.paused` | 지우다 만 사람이 멈춤(되살아남, 설정이 바뀜, 문서가 너무 많음). 글은 이미 가려졌고 원본이 마지막 사본일 수 있음 | 이어서 지우려면 설정을 고치거나 1절로 짚음. 그대로 두려면 "멈춘 사람" |
| `offboarding.too_many`, `code` 가 `HELD:TOO_MANY` | 값이 든 문서가 `max_documents` 를 넘음 | 공용 메일함이면 그대로 둠. 아니면 1절로 짚음 |

### 넘기기: 남의 이메일이라고 확인한 문서

```sql
UPDATE offboarding_purge SET checked_ids = array_append(checked_ids, '<raw_id>')
WHERE '<raw_id>' = ANY(left_ids);
```

다음 밤에 다시 보고 알림이 그칩니다. `left_ids` 에서 손으로 빼지 않습니다: 그 문서를 다른 사람 때문에 지우던 중이면 남은 원본을 잊습니다. 그 판에서 지금 대상인 사람들에게만 듣습니다. 뒤에 다른 사람이 퇴사해 같은 판이 다시 걸리면 다시 알립니다.

### 잃은 원본: 되찾을 수 없다고 확인한 문서

SQL 이 아니라 명령입니다. 저장소에 정말 없는 판만 적고, 모두 있으면 거절합니다(`storage/README.md` 의 "원본을 잃었을 때").

```
python -m rag_pipeline.store_move gone <문서 번호> --by <적는 사람의 user_id>
```

그 뒤로 폐기는 그 원본을 없는 것으로 보고 지나갑니다. DB 의 글에 값이 있으면 글은 가립니다. 나중에 찾아 `gone --found` 로 되돌리면 다음 폐기가 그 원본을 다시 읽고, 퇴사자의 값이 있으면 지웁니다. 폐기로 지운 원본은 되돌리지 않고, 명령이 알려 준 문서와 판 ID 의 파일을 저장소에서 지워야 합니다.

**버킷이나 폴더를 백업에서 되살리면 폐기한 원본이 돌아옵니다.** 오래된 문서는 밤 작업이 다시 훑지 않으므로 사람이 다시 지웁니다. 지울 것의 목록(DBA):

```sql
SELECT doc_lineage_key, object_version_id FROM document_intake
WHERE intake_id IN (SELECT unnest(removed_originals) FROM offboarding_purge) ORDER BY 1, 2;
```

### 무르기: 잘못 짚은 계정

이미 지운 것은 돌아오지 않습니다. 다음 밤부터 그 사람의 값을 찾지 않습니다. 그 계정이 다시 막히면 그때의 까닭으로 다시 판정합니다.

```sql
UPDATE offboarding_purge SET state = 'reactivated' WHERE user_id = '<user_id>' AND by_hand;
```

### 멈춘 사람: 지우다 만 원본을 그대로 두기

```sql
UPDATE offboarding_purge SET left_ids = '{}' WHERE user_id = '<user_id>' AND state IN ('reactivated', 'stopped', 'waiting', 'too_many');
```

알림이 그치고 원본은 남습니다. 어느 계정인지는 `SELECT user_id, state, left_ids FROM offboarding_purge WHERE left_ids <> '{}'` 로 봅니다.
