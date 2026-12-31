-- 계보 합치기: 토픽의 모든 줄을 레이크에 쌓음(events 는 events.sql). 값은 실행 환경에서(${이름}). 올리는 것은 lineage.py.

-- 형식을 raw 로 읽어, 읽지 못한 줄도 작업을 멈추지 않고 아래에서 갈라짐
CREATE TABLE messages (
    message STRING,
    `topic` STRING NOT NULL METADATA VIRTUAL,
    `partition` INT NOT NULL METADATA VIRTUAL,
    `offset` BIGINT NOT NULL METADATA VIRTUAL
) WITH (
    'connector' = 'kafka',
    'topic-pattern' = 'rag\.cdc\.(audit|intake|job_result|version|data_sync|feedback|answer_run|lineage_outbox)\.v1',
    'properties.bootstrap.servers' = '${KAFKA_BOOTSTRAP}',
    'properties.group.id' = 'rag-stream-lineage',
    'scan.startup.mode' = 'earliest-offset',
    'scan.topic-partition-discovery.interval' = '10s',
    'format' = 'raw'
);

-- 원본은 싣지 않음: 감사 줄이 그 토픽의 보존(7일)을 넘겨 남지 않게
CREATE TABLE dead_letters (
    source_topic STRING,
    source_partition INT,
    source_offset BIGINT,
    code STRING
) WITH (
    'connector' = 'kafka',
    'topic' = 'rag.dlq.v1',
    'properties.bootstrap.servers' = '${KAFKA_BOOTSTRAP}',
    'format' = 'json'
);

CREATE VIEW changes AS
SELECT
    `topic`, `partition`, `offset`,
    JSON_VALUE(message, '$.source.table') AS source_table,
    JSON_VALUE(message, '$.op') AS op,
    CAST(JSON_VALUE(message, '$.source.lsn') AS BIGINT) AS lsn,
    CAST(JSON_VALUE(message, '$.source.ts_ms') AS BIGINT) AS committed_ms,
    JSON_QUERY(message, '$.after') AS `after`
FROM messages;

CREATE VIEW placed AS
SELECT *,
    CASE source_table
        WHEN 'document_version' THEN JSON_VALUE(`after`, '$.doc_id')
        WHEN 'document_intake' THEN JSON_VALUE(`after`, '$.doc_lineage_key')
        WHEN 'pipeline_job_result' THEN JSON_VALUE(`after`, '$.doc_lineage_key')
        WHEN 'doc_lineage_event' THEN COALESCE(JSON_VALUE(`after`, '$.doc_id'), JSON_VALUE(`after`, '$.doc_lineage_key'))
        WHEN 'auth_audit_log' THEN JSON_VALUE(JSON_VALUE(`after`, '$.detail_json'), '$.doc_id')
    END AS doc_id,
    CASE source_table
        WHEN 'auth_audit_log' THEN JSON_VALUE(`after`, '$.log_id')
        WHEN 'document_intake' THEN JSON_VALUE(`after`, '$.intake_id')
        WHEN 'pipeline_job_result' THEN JSON_VALUE(`after`, '$.job_id')
        WHEN 'document_version' THEN JSON_VALUE(`after`, '$.version_id')
        WHEN 'data_sync_log' THEN JSON_VALUE(`after`, '$.sync_id')
        WHEN 'answer_feedback' THEN JSON_VALUE(`after`, '$.feedback_id')
        WHEN 'answer_run' THEN JSON_VALUE(`after`, '$.trace_id')
        WHEN 'doc_lineage_event' THEN JSON_VALUE(`after`, '$.event_id')
    END AS pk,
    CAST(TO_TIMESTAMP_LTZ(committed_ms, 3) AS TIMESTAMP(3)) AS committed_at,
    -- 판이 바뀐 때는 표에 없어 커밋된 때를 씀. Debezium 정각 초(`...Z`)는 소수점이 생략되어 두 꼴을 함께 파싱
    CASE WHEN op = 'u' THEN CAST(TO_TIMESTAMP_LTZ(committed_ms, 3) AS TIMESTAMP(3)) ELSE
        COALESCE(
            TO_TIMESTAMP(REPLACE(SUBSTR(COALESCE(
                JSON_VALUE(`after`, '$.finished_at'), JSON_VALUE(`after`, '$.occurred_at'), JSON_VALUE(`after`, '$.answered_at'),
                JSON_VALUE(`after`, '$.executed_at'), JSON_VALUE(`after`, '$.created_at')), 1, 23), 'T', ' '), 'yyyy-MM-dd HH:mm:ss.SSS'),
            TO_TIMESTAMP(REPLACE(SUBSTR(COALESCE(
                JSON_VALUE(`after`, '$.finished_at'), JSON_VALUE(`after`, '$.occurred_at'), JSON_VALUE(`after`, '$.answered_at'),
                JSON_VALUE(`after`, '$.executed_at'), JSON_VALUE(`after`, '$.created_at')), 1, 19), 'T', ' '), 'yyyy-MM-dd HH:mm:ss')
        ) + INTERVAL '9' HOUR
    END AS occurred_at
FROM changes
WHERE `after` IS NOT NULL AND op IN ('c', 'u', 'r') AND lsn IS NOT NULL AND committed_ms IS NOT NULL;

-- 문서의 지금 상태를 정하는 표 셋. lineage.py 가 문서마다 모아 doc_lineage_index 에 씀. 64자가 넘는 열쇠는 문서 번호가 아님(일괄 이관의 경로)
CREATE VIEW doc_changes AS
SELECT doc_id, source_table, op, lsn, committed_ms, `after`
FROM placed
WHERE source_table IN ('document_version', 'document_intake', 'pipeline_job_result') AND CHAR_LENGTH(doc_id) <= 64;

INSERT INTO dead_letters
SELECT `topic`, `partition`, `offset`, CASE WHEN source_table IS NULL THEN 'NOT_A_CHANGE' ELSE 'NO_ROW' END
FROM changes
WHERE source_table IS NULL OR `after` IS NULL OR op IS NULL OR lsn IS NULL OR committed_ms IS NULL;

-- 감사는 문서를 바꾼 일의 다섯 칸만: 사람 · 사유 · 바뀐 값은 레이크에 가지 않음
INSERT INTO events
SELECT occurred_at, committed_at, pk, op, lsn, doc_id,
    CASE source_table
        WHEN 'auth_audit_log' THEN JSON_VALUE(JSON_VALUE(`after`, '$.detail_json'), '$.version_id')
        ELSE JSON_VALUE(`after`, '$.version_id') END,
    COALESCE(JSON_VALUE(`after`, '$.intake_id'), JSON_VALUE(`after`, '$.source_intake_id')),
    JSON_VALUE(`after`, '$.job_id'),
    CASE source_table
        WHEN 'auth_audit_log' THEN JSON_VALUE(JSON_VALUE(`after`, '$.detail_json'), '$.trace_id')
        ELSE JSON_VALUE(`after`, '$.trace_id') END,
    CASE source_table
        WHEN 'auth_audit_log' THEN JSON_OBJECT(KEY 'action' VALUE JSON_VALUE(`after`, '$.action'))
        ELSE `after` END,
    source_table,
    DATE_FORMAT(occurred_at, 'yyyy-MM-dd')
FROM placed
WHERE source_table <> 'auth_audit_log'
    OR (JSON_VALUE(`after`, '$.action') LIKE 'doc\_%' ESCAPE '\' AND JSON_VALUE(`after`, '$.action') <> 'doc_view');
