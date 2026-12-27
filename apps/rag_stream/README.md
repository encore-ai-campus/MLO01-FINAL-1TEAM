# 문서 이력 추적의 스트리밍

DB 가 바뀐 것을 Debezium 이 Kafka 로 보내고, Flink 작업 둘이 읽습니다. 앱(APP · PIPE)은 이것이 없어도 그대로 돌고, 여기서 쓰는 표를 읽지 않습니다.

| 작업 | 하는 일 | 쓰는 자리 |
|---|---|---|
| `lineage` | 문서와 답변의 모든 이력을 쌓고, 문서마다 지금 상태를 씀 | 레이크(S3 버킷이나 폴더)의 `events/`, DB `doc_lineage_index` |
| `anomalies` | 이상한 일 여섯 가지를 찾음(설정 `anomaly_rules`) | DB `ops_debug_incident` |

## 1. 필요한 것
- **PostgreSQL 17**: `wal_level = logical`(DB 를 다시 띄워야 함), `max_replication_slots` · `max_wal_senders` 에 빈 자리 하나 이상, `max_slot_wal_keep_size` 에 한도(커넥터가 멈춘 동안 붙잡아 둘 WAL 의 끝. 없으면 멈춘 커넥터가 DB 디스크를 채우므로 `activate.sql` 이 거절함), 증분 `20261227_09`.
- **계정 둘**(DBA 가 만듦): `CREATE ROLE rag_cdc LOGIN REPLICATION PASSWORD …`, `CREATE ROLE rag_ops_writer LOGIN PASSWORD …`. `pg_hba.conf` 에서 두 계정의 접속을 이 서버의 주소와 이 DB 로 좁힙니다(`rag_cdc` 는 `replication` 줄도).
- **레이크의 자리 하나**(리니지 전용). A급 문서의 번호가 들어 있으므로 보는 사람을 정합니다. 둘 가운데 고릅니다.
  - **S3 버킷**: 읽고 쓰는 열쇠 하나와, 새벽에 지우고 합치는 PIPE 배치의 열쇠(`ListBucketVersions` · `GetObject` · `PutObject` · `DeleteObject` · `DeleteObjectVersion`)를 나눕니다. 버킷 규칙에 `AbortIncompleteMultipartUpload`(7일)를 둡니다. 일꾼이 갑자기 죽으면 올리다 만 조각이 남는데 앱에서는 보이지 않습니다.
  - **폴더**(NFS · SAN 처럼 서버가 마운트한 것): 이 서버와 PIPE 배치가 도는 서버가 함께 마운트합니다. S3 열쇠는 비워 둡니다. 준비는 파일 서버의 관리자가 한 번 합니다. 그룹은 PIPE 배치의 계정(10001)이 드는 것으로 만들고, 그 번호를 `LINEAGE_LAKE_GID` 에 적습니다. 그룹이 다르면 Flink 가 만든 날짜 폴더에서 배치가 지우지 못합니다.
    ```
    mkdir -p /mnt/rag/lineage/.staging && echo lineage > /mnt/rag/lineage/.rag-store
    chgrp -R <그룹 번호> /mnt/rag/lineage && chmod 2770 /mnt/rag/lineage /mnt/rag/lineage/.staging
    ```
    `.env` 에는 `LINEAGE_LAKE_URL=file:///mnt/rag/lineage` 와 `LINEAGE_LAKE_FOLDER=/mnt/rag/lineage` 를 적습니다. 관리와 일꾼이 같은 경로로 봅니다. `.rag-store` 가 보이지 않으면(마운트가 풀림) 뜨지 않습니다. 체크포인트는 지금처럼 볼륨 `checkpoints` 에 둡니다.
- **메모리**: 이 참고 설치본의 상한 합은 5.1GB 입니다(Kafka 768MB, Connect 1,100MB, Flink 관리 1,200MB, 일꾼 2,000MB). 이력 조회(5절)는 도는 동안 하나를 더 띄웁니다. 토픽을 들여다보는 도구를 Kafka 컨테이너 안에서 여럿 띄우지 않습니다(메모리가 모자라 Kafka 가 죽음).

## 2. 켜기
1. `psql -v ON_ERROR_STOP=1 -f activate.sql`(DBA). 하나라도 맞지 않으면 모두 되돌아갑니다.
2. 이미지를 짓고(`docker build -f apps/rag_stream/Dockerfile -t <이름> .`, 저장소 맨 위에서) 이 폴더에서 `.env.example` 을 `.env` 로 복사해 채운 뒤(비밀번호는 작은따옴표로 쌈) `docker compose up -d`. 아래의 `docker compose` 명령도 모두 이 폴더에서 돌립니다.
3. 커넥터를 올립니다: `curl -X PUT -H 'Content-Type: application/json' --data @connector.json http://127.0.0.1:8083/connectors/rag-cdc/config`. 비밀번호는 Connect 의 환경 변수에서 읽으므로 이 파일에 적지 않습니다.
4. PIPE 배치의 환경 변수에 `LINEAGE_LAKE_BUCKET`(폴더면 `LINEAGE_LAKE_URL`, 배치 서버가 마운트한 경로)을 더합니다. 새벽 작업 `purge_lineage_lake` 가 답변 기록을 `answer_record.keep_days` 까지만 레이크에 두고, `compact_lineage_lake` 가 문서 이력의 작은 파일을 합칩니다(5절). 합치는 동안 임시 폴더에 하루치의 두세 배가 놓이므로, `/tmp` 가 작으면(PIPE 참고 설치본은 256MB) `TMPDIR` 을 넓은 곳으로 둡니다. 다른 공간의 자리와 겹치면 거절합니다. 폴더에서 지울 수 없으면 지울 것이 없는 첫날부터 실패로 알립니다.

켠 뒤 확인:
- 4절의 첫 명령에 `rag-lineage` · `rag-anomalies` 가 `RUNNING`. DB 나 Kafka 가 늦게 뜨면 올라갈 때까지 30초마다 다시 합니다.
- 아래에서 두 수가 같아집니다(첫 스냅샷이 끝난 뒤).
  ```sql
  SELECT (SELECT count(DISTINCT doc_id) FROM document_version) AS documents, (SELECT count(*) FROM doc_lineage_index WHERE current_version_id IS NOT NULL OR latest_stage NOT IN ('received', 'finished')) AS indexed;
  ```
- `rag.dlq.v1` 이 비어 있음.

작업은 관리(`jobmanager`)가 뜰 때마다 `start-jobs.sh` 가 마지막 체크포인트에서 이어 올립니다. 체크포인트가 없으면 `anomalies` 는 **지금부터**, `lineage` 는 토픽의 처음부터 읽습니다. `anomalies` 를 처음부터 다시 읽히면 지난 일이 오늘 기준으로 다시 판정되므로 하지 않습니다.

## 3. 끄기
1. 커넥터를 멈춥니다(`docker compose stop connect`).
2. `psql -v ON_ERROR_STOP=1 -f deactivate.sql`(DBA). 슬롯 · 발행 · 권한이 켜기 전과 같아집니다. 두 표에 쌓인 줄은 남아 더 바뀌지 않습니다.
3. `docker compose down -v`. 토픽과 체크포인트의 볼륨까지 지웁니다. 남겨 두면 사용자 번호와 접속 주소가 든 감사 토픽이 지워지지 않습니다. 다시 켤 때는 2절을 처음부터 합니다.
4. PIPE 배치의 `LINEAGE_LAKE_BUCKET`(또는 `LINEAGE_LAKE_URL`)은 **그대로 둡니다.** 빼면 레이크에 남은 답변 기록이 더는 지워지지 않습니다. 레이크를 비운 뒤에 뺍니다.

규칙 하나만 끌 때는 설정 `anomaly_rules` 의 `enabled` 를 바꿉니다. 10초 안에 따라옵니다.

## 4. 지켜보기

**작업 둘과 읽지 못한 줄.** 이상 찾기가 꺼져 있어도 다른 곳에는 드러나지 않습니다.

```
# 두 이름이 모두 "state":"RUNNING" 이 아니면 알림
docker compose exec -T jobmanager curl -s localhost:8081/jobs/overview
# 토픽:조각:끝 번호. 늘어나면 알림(보존이 지나 지워져도 줄지 않음. 토픽 · 위치 · 코드만 들어 있음)
docker compose exec -T -e KAFKA_HEAP_OPTS=-Xmx128m kafka /opt/kafka/bin/kafka-get-offsets.sh --bootstrap-server kafka:9092 --topic rag.dlq.v1
```

**커넥터 상태로 알리지 않습니다.** 슬롯이 버려져도 커넥터가 30분까지 `RUNNING` 으로 보일 수 있습니다. DB 에서 봅니다.

```sql
-- 줄이 있으면 알림: 버려짐 / 꺼진 지 5분 / 밀림 1GB(경고) · 4GB(심각)
SELECT slot_name, active, wal_status, inactive_since, pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) AS behind_bytes
FROM pg_replication_slots
WHERE slot_name = 'rag_cdc' AND (wal_status = 'lost' OR inactive_since < now() - interval '5 minutes'
                                 OR pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) > 1073741824);

-- 찾은 이상(critical 은 바로 알림). 누가 했는지는 trace_id 로 감사 화면에서 봄
SELECT detected_at, severity, rule_name, doc_id, trace_id, detail_json FROM ops_debug_incident WHERE detected_at > now() - interval '10 minutes' ORDER BY detected_at;

-- 문서 하나의 지금 상태. "게시돼 있으나 마지막 올리기는 실패"가 함께 보임
SELECT latest_stage, latest_outcome, latest_code, current_version_id, origin_type, updated_at FROM doc_lineage_index WHERE doc_id = '…';
```

`latest_stage` 는 `received`(접수) · `finished`(작업이 끝났으나 판이 없음) · `pending_review` · `published` · `retired`(내림) · `rejected`. `latest_outcome` 은 마지막 작업의 결과이고, 처리한 작업이 없는 문서(팩)는 `none` 입니다. `applied_dict_version` · `embed_model` 은 비어 있습니다. 멈춘 접수는 시한이 지나고 30 ~ 45초 뒤에 알립니다.

## 5. 문서 하나의 이력

```
docker compose run --rm --no-deps -T jobmanager /opt/rag/rag_stream/history.sh IT-FIN-008
```

때 · 일 · 판 · 결과 · `trace_id` 를 때 순서로 냅니다. 레이크에는 `LINEAGE_CHECKPOINT_INTERVAL`(기본 5분)마다 쌓이므로 방금 한 일은 그만큼 늦게 보입니다.

종료 코드가 `0` 이면 읽은 것이고(줄이 없으면 그 문서의 이력이 없거나 레이크가 아직 비어 있음. 어느 쪽인지 알려 줌), `1` 이면 읽지 못한 것입니다. 자리나 열쇠가 틀렸거나, 레이크에 깨진 파일이 있을 때입니다. 깨진 파일 하나가 다른 문서의 조회까지 막습니다.

문서의 표마다 그 주기로 파일이 하나씩 늘므로, 새벽 작업 `compact_lineage_lake` 가 지난 날짜의 폴더마다 하나(`merged-….parquet`)로 합칩니다. 합친 파일을 되읽어 줄이 그대로인 것을 확인한 뒤에 옛 파일을 지웁니다. 한 시간을 넘기면 나머지는 다음 밤에 잇습니다. 합치는 동안 조회하면 한 번 더 읽고, 그래도 안 되면 실패로 끝나므로 잠시 뒤 다시 돌립니다.

**깨진 파일이 있을 때**: `compact_lineage_lake` 가 그 폴더를 그대로 두고 날마다 실패로 알립니다(지난 날짜의 폴더만 봄). 로그에 표 · 날짜 · 파일 이름이 있습니다.
1. `events/source_table=<표>/event_date=<날짜>/<이름>` 을 레이크 **밖으로** 옮깁니다. 지우지 않고 까닭을 볼 때까지 둡니다.
2. 작업을 다시 부릅니다: PIPE 배치에서 `python -m rag_pipeline.jobs compact_lineage_lake`.

그 파일의 줄은 돌아오지 않습니다. 6절로 되살려도 지금 상태만 다시 읽습니다. 로그에 이름 대신 "꼴이 다른 이름"이라고 나오면 스트리밍이 쓴 것이 아니라 사람이 둔 파일이므로 그 폴더에서 찾습니다.

## 6. 슬롯이 버려졌을 때

`wal_status = 'lost'` 면 그 사이의 일을 이어 읽을 수 없습니다. `CONNECT_URL=http://127.0.0.1:8083 ADMIN_DATABASE_URL=… ./recover-slot.sh` 가 커넥터를 멈추고, 슬롯과 읽던 자리를 지우고, 첫 스냅샷부터 다시 읽게 합니다. 돌리기 전에 **두 주소가 같은 환경인지** 봅니다(슬롯 이름이 환경마다 같음). Flink 작업은 그대로 둡니다. 중간에 멈추면 커넥터가 `STOPPED` 로 남으므로, 까닭을 고치고 **같은 명령을 다시** 돌립니다.

끊긴 사이에 들어와 멈춘 접수는 알려지지 않으므로 끝난 뒤 한 번 봅니다.

```sql
SELECT i.intake_id, i.doc_lineage_key, i.via, i.created_at FROM document_intake i
WHERE i.kind = 'ingest' AND i.created_at BETWEEN now() - interval '7 days' AND now() - interval '30 minutes'
  AND NOT EXISTS (SELECT FROM pipeline_job_result r WHERE r.intake_id = i.intake_id);
```

**`lineage` 의 체크포인트를 잃었을 때**도 토픽(30일)만 다시 읽으면 오래된 문서의 `origin_type` 이 틀려집니다. 작업을 취소하고(`docker compose exec jobmanager flink cancel <번호>`) `/checkpoints/lineage` 를 비운 뒤, `./recover-slot.sh any`(살아 있는 슬롯도 지움)와 `docker compose exec jobmanager /opt/rag/rag_stream/start-jobs.sh` 를 차례로 돌립니다.

## 7. 켠 뒤 DB 증분을 낼 때

**스트리밍을 켜 둔 채로는 증분이 들어가지 않습니다.** 배포 도구는 다른 접속이 없어야 하고 백업한 뒤 적용할 때까지 내용이 그대로여야 하는데, 커넥터가 10초마다 `cdc_heartbeat` 를 고칩니다.

1. `docker compose stop connect jobmanager taskmanager`(Kafka 는 둬도 됨)
2. DB 백업부터 증분 적용 · 배포 검사까지
3. `docker compose start connect jobmanager taskmanager`, 4절로 두 작업을 봄

멈춘 동안의 일은 슬롯이 들고 있다가 켜면 이어집니다. 그 사이 쌓인 WAL 이 `max_slot_wal_keep_size` 를 넘기 전에 끝냅니다. 넘기면 6절처럼 되살립니다.

증분의 내용에서 지킬 것:
- 발행에 든 칸은 **형을 바꾸거나 지울 수 없습니다**(PostgreSQL 이 거절). 끄고 → 증분 → 켭니다.
- 칸을 더하는 것은 됩니다. 새 칸은 저절로 나가지 않습니다. 보낼지 정해 `activate.sql` 에 적고 `python -m rag_stream.connector` 로 `connector.json` 을 다시 만듭니다(안 하면 시험이 실패합니다).
- 새 분기 표는 할 일이 없습니다.
- **감사 표의 줄을 고치는 증분은 실패합니다**(줄을 거른 발행의 성질). 파티션을 떼어 낸 동안 옮기는 `20261228_01` 은 됩니다. 계정 행을 지우는 것도 감사의 사용자 칸을 비우려다 실패합니다. 계정은 비활성으로만 둡니다.

## 8. 남는 위험
- **`rag_cdc` 는 복제 권한이 있어, `test_decoding` 으로 슬롯을 만들면 발행과 상관없이 모든 표의 바뀐 값(문서 본문 · 비밀번호 해시 포함)을 볼 수 있습니다.** DB 권한으로는 막히지 않습니다. DB 서버에서 `test_decoding` 을 빼고, 접속을 커넥터 서버로 좁히고, 비밀번호를 이 서버에만 둡니다.
- 사용자 번호와 접속 주소, 문서를 관리한 사유의 글은 토픽 `rag.cdc.audit.v1` 에만 있고 7일이 지나고 하루 안에 지워집니다. Kafka 는 바깥에 열지 않고 Flink 만 읽습니다.
- 토픽의 보존은 만들 때 정해져, 뒤에 `connector.json` 을 고쳐도 듣지 않습니다. 바꿀 때는 `docker compose exec -T -e KAFKA_HEAP_OPTS=-Xmx128m kafka /opt/kafka/bin/kafka-configs.sh --bootstrap-server kafka:9092 --alter --topic rag.cdc.audit.v1 --add-config retention.ms=259200000`(3일)처럼 합니다.
- `/checkpoints/anomalies` 에도 세는 동안의 사용자 번호가 남습니다. 새 체크포인트가 생기면 앞의 것은 지워집니다. 이 볼륨은 서버 관리자만 봅니다.
- 레이크에는 같은 줄이 두 번 있을 수 있습니다(커넥터나 Flink 가 갑자기 죽었다 켜질 때). 읽을 때 `(source_table, pk, lsn)` 으로 한 번만 셉니다.
- **레이크를 폴더에 두면**: 일꾼이 갑자기 죽을 때 쓰던 파일(점으로 시작)이 남습니다. 이력 조회는 읽지 않고, `purge_lineage_lake` 가 보관 날이 지난 날짜 폴더에서 마지막으로 고친 지 7일이 넘은 것만 지웁니다. 파일 서버의 전원이 나가면 막 쓴 파일을 잃을 수 있습니다(Flink 는 파일 시스템에 넘긴 뒤의 보존을 약속하지 않음). 줄 수가 DB 와 다르면 6절의 되살리기로 다시 읽습니다.
- 커넥터가 갑자기 죽었다 켜지면 같은 이상이 한 번 더 적힐 수 있습니다(마지막 1분의 줄을 다시 읽음).
- 알림은 표에 적는 데까지입니다. Grafana 가 4절의 조회문으로 알리게 될 때까지 아무에게도 가지 않습니다.
