-- Correction of rows that goes with 20261227_07_feature_permissions.sql. Not a migration: the release tool keeps every existing row, so a
-- DBA runs this once by hand, as the migration role and in one transaction (SET ROLE rag_db_migrator; psql --single-transaction).
-- Rewrites the target of waiting requests for a new department-only (grade B) term: "term" becomes "DEPT term", the key the
-- application of that release writes (candidate_key), so that departments no longer block each other and the same department still has
-- one waiting request per term. A term key never contains a space. A row stays as it is when the new key is already waiting; of two
-- long terms cut to the same key the older one gets it. Reviewed requests are not touched.
-- When: once every older application instance has stopped (it still writes the old key), before the new ones start. Needs nothing of the
-- increment. Safe to run twice; run it again if an older instance was started in between.
-- Until it has run every waiting request is shown, approved and rejected as usual, but with an older one waiting its own department can
-- send the same term once more, and another department that asks for the same term for all employees is told that a request is
-- waiting, which shows it that a department-only request exists.

UPDATE public.review_task AS t
SET target_id = k.new_id
FROM (SELECT DISTINCT ON (new_id) task_id, left((payload_json #>> '{values,allowed_depts,0}') || ' ' || target_id, 128) AS new_id
      FROM public.review_task
      WHERE status = 'pending' AND task_type = 'ontology_candidate' AND target_type = 'concept_request'
        AND payload_json ->> 'op' = 'create' AND payload_json #>> '{values,security_level}' = 'B'
        AND strpos(target_id, ' ') = 0
      ORDER BY new_id, created_at, task_id) AS k
WHERE t.task_id = k.task_id AND t.status = 'pending' AND k.new_id IS NOT NULL
  AND NOT EXISTS (SELECT FROM public.review_task AS w
                  WHERE w.status = 'pending' AND w.task_type = t.task_type AND w.target_type = t.target_type AND w.target_id = k.new_id);
