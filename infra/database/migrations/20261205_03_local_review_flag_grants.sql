-- Local v2.3 grants for preserving pending quarterly review during classification.
BEGIN;

GRANT SELECT (task_type, target_type, target_id, status),
      INSERT (task_type, target_type, target_id, target_dept_owner)
ON review_task TO rag_pipeline;

COMMIT;
