-- 문서 하나의 이력을 때 순서로. ${DOC_ID} 는 history.py 가 넣음(작은따옴표를 막은 글).
-- 같은 줄이 다시 온 것(커넥터가 다시 뜸, 스냅샷을 다시 읽음)은 앞줄과 같으므로 한 번만 냄
WITH mine AS (
    SELECT *, LAG(`after`) OVER (PARTITION BY source_table, pk ORDER BY lsn) AS before_it FROM events WHERE doc_id = '${DOC_ID}'
), names AS (
    SELECT version_id AS named_id, MAX(JSON_VALUE(`after`, '$.doc_version')) AS doc_version
    FROM events WHERE doc_id = '${DOC_ID}' AND source_table = 'document_version' GROUP BY version_id
)
SELECT DATE_FORMAT(occurred_at, 'yyyy-MM-dd HH:mm:ss') AS at_kst,
    CASE source_table
        WHEN 'document_intake' THEN 'received'
        WHEN 'pipeline_job_result' THEN 'finished'
        WHEN 'document_version' THEN JSON_VALUE(`after`, '$.version_status')
        WHEN 'auth_audit_log' THEN JSON_VALUE(`after`, '$.action')
        ELSE JSON_VALUE(`after`, '$.stage') END AS what,
    doc_version,
    CASE source_table
        WHEN 'document_intake' THEN JSON_VALUE(`after`, '$.via')
        WHEN 'pipeline_job_result' THEN JSON_VALUE(`after`, '$.job_type') || ' ' || JSON_VALUE(`after`, '$.outcome')
            || COALESCE(' ' || JSON_VALUE(`after`, '$.result_code'), '')
        WHEN 'doc_lineage_event' THEN JSON_VALUE(`after`, '$.outcome') END AS detail,
    trace_id
FROM mine LEFT JOIN names ON version_id = named_id
WHERE before_it IS NULL OR before_it <> `after`
ORDER BY occurred_at, lsn
