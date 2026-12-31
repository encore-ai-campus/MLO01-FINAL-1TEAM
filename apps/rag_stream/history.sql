-- 문서 하나의 이력을 때 순서로. 문서의 표만 적어 답변 기록 같은 다른 폴더의 파일은 열지 않음. ${DOC_ID} 는 history.py 가 넣음(작은따옴표를 막은 글).
-- 같은 줄이 다시 온 것(커넥터가 다시 뜸, 스냅샷을 다시 읽음)은 앞줄과 같으므로 한 번만 냄
WITH mine AS (
    -- compared: 앞줄과 달라졌는지 보는 값. 판은 상태만 보여 주므로 상태만(폐기 · 보관 고정은 상태를 바꾸지 않음)
    SELECT *, CASE source_table WHEN 'document_version' THEN JSON_VALUE(`after`, '$.version_status') ELSE `after` END AS compared FROM events
    WHERE doc_id = '${DOC_ID}' AND source_table IN ('document_intake', 'pipeline_job_result', 'document_version', 'auth_audit_log', 'doc_lineage_event')
), paired AS (
    SELECT *, LAG(compared) OVER (PARTITION BY source_table, pk ORDER BY lsn) AS compared_before FROM mine
), happened AS (
    -- 이미 본 줄이 스냅샷에서 달라져 있으면 끊긴 사이에 바뀐 것: 언제인지는 몰라 스냅샷을 읽은 때로 적음
    SELECT *, CASE WHEN op = 'r' AND compared_before IS NOT NULL THEN committed_at ELSE occurred_at END AS happened_at
    FROM paired WHERE compared_before IS NULL OR compared_before <> compared
), names AS (
    SELECT version_id AS named_id, MAX(JSON_VALUE(`after`, '$.doc_version')) AS doc_version
    FROM events WHERE doc_id = '${DOC_ID}' AND source_table = 'document_version' GROUP BY version_id
)
SELECT DATE_FORMAT(happened_at, 'yyyy-MM-dd HH:mm:ss') AS at_kst,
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
FROM happened LEFT JOIN names ON version_id = named_id
ORDER BY happened_at, lsn
