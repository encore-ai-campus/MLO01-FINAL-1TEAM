-- 리니지 레이크의 한 표. 원래 표와 한국 날짜로 폴더를 나눔: events/source_table=<표>/event_date=<날짜>/
-- 시각은 모두 한국 시각. committed_at 은 DB 에 커밋된 때이고, 첫 스냅샷의 줄(op = 'r')은 스냅샷을 읽은 때. 같은 줄이 두 번 있을 수 있어 읽을 때 거름(history.sql).
CREATE TABLE events (
    occurred_at TIMESTAMP(3),
    committed_at TIMESTAMP(3),
    pk STRING,
    op STRING,
    lsn BIGINT,
    doc_id STRING,
    version_id STRING,
    intake_id STRING,
    job_id STRING,
    trace_id STRING,
    `after` STRING,
    source_table STRING,
    event_date STRING
) PARTITIONED BY (source_table, event_date) WITH (
    'connector' = 'filesystem',
    'path' = '${LINEAGE_LAKE_URL}/events',
    'format' = 'parquet',
    'auto-compaction' = 'true'
)
