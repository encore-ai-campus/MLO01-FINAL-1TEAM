-- Corrections of rows that go with 20261227_06_doc_align.sql. Not a migration: the release tool keeps every existing row, so a DBA runs
-- this once by hand, as the migration role and in one transaction (SET ROLE rag_db_migrator; psql --single-transaction).
-- 1. knowledge_assertion rows made from a document header keep document numbers in the two name columns, never titles. An older
--    row could hold the title of a grade A document that a grade C document points to.
-- 2. Every version waiting for review gets its open doc_classify task in review_task. The worker opens it for new ones.
-- 3. A document flagged quarterly_overdue that never had a task gets one, because the flags are now computed from open tasks only.
-- 4. The two review columns of document are counted again from the open tasks, with the statement of rag_shared/review_tasks.py.
-- When: after 20261227_06 and after every worker and intake is new (an older one still writes titles and opens no task), before the
-- API of that release starts. Safe to run twice; run it again if an older worker was started in between.
-- Until it has run nothing is lost and nothing leaks: the review list is read from the waiting versions, not from the tasks, and no
-- application reads the two name columns. But the titles stay stored, a decision on an older waiting version leaves its audit row and
-- no task, the review mark of a document (is_admin_review_needed, counted by the metrics) can be missing, and a document can lose its
-- quarterly mark until the nightly job quarterly_overdue opens the task.

UPDATE public.knowledge_assertion SET subject_name = subject_key, object_name = object_key
WHERE source_type = 'rule' AND (subject_name, object_name) IS DISTINCT FROM (subject_key, object_key);

-- The reason is the one in the header of the waiting version, as the review screen reads it.
INSERT INTO public.review_task (task_type, target_type, target_id, target_dept_owner, reason)
SELECT 'doc_classify', 'document_version', v.version_id::text, d.dept_owner,
       coalesce(substring(left(v.raw_markdown, 4096) FROM '\nreview_reason: *(low_confidence|sensitive_dept|manual_review) *\r?\n'),
                CASE WHEN d.review_reason <> 'quarterly_overdue' THEN d.review_reason END, 'manual_review')
FROM public.document_version v JOIN public.document d ON d.doc_id = v.doc_id
WHERE v.version_status = 'pending_review'
ON CONFLICT (task_type, target_type, target_id) WHERE status = 'pending' DO NOTHING;

INSERT INTO public.review_task (task_type, target_type, target_id, target_dept_owner)
SELECT 'quarterly_overdue', 'document', d.doc_id, d.dept_owner
FROM public.document d
WHERE d.is_admin_review_needed AND d.review_reason = 'quarterly_overdue'
  AND NOT EXISTS (SELECT FROM public.review_task t
                  WHERE t.task_type = 'quarterly_overdue' AND t.target_type = 'document' AND t.target_id = d.doc_id);

UPDATE public.document d SET is_admin_review_needed = t.reason IS NOT NULL, review_reason = t.reason
FROM (SELECT o.doc_id, (
          SELECT CASE t.task_type WHEN 'doc_classify' THEN coalesce(t.reason, 'manual_review') ELSE t.task_type END
          FROM public.review_task t
          WHERE t.status = 'pending' AND t.task_type IN ('doc_classify', 'quarterly_overdue')
            AND ((t.target_type = 'document' AND t.target_id = o.doc_id)
                 OR (t.target_type = 'document_version' AND t.target_id IN (
                        SELECT v.version_id::text FROM public.document_version v
                        WHERE v.doc_id = o.doc_id AND v.version_status = 'pending_review')))
          ORDER BY t.task_type = 'quarterly_overdue', t.created_at DESC LIMIT 1) AS reason
      FROM public.document o) t
WHERE t.doc_id = d.doc_id AND (d.is_admin_review_needed, d.review_reason) IS DISTINCT FROM (t.reason IS NOT NULL, t.reason);
