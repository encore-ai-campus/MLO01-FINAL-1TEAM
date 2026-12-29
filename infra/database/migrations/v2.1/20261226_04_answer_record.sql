-- Answer records: who got an answer from which documents, and how that answer was computed.
-- 1. auth_audit_log takes one more action from rag_app, qa_answer (32 in all): the person, the result, where the LLM is,
--    and for every document its grade, whether it was shown and whether it was sent to the LLM. remote means outside the
--    application server, at an address the transfer policy allows; it does not say whether that is outside the company. failed means the
--    evidence had left for the LLM and the request then ended in an error, so nothing was shown. The
--    audit guard refuses any other item, so the question or the answer cannot be written there. Everything else in the guard stays.
-- 2. answer_run: the candidates with their ranks and scores, the judgment, the time of each step and the versions. No user, no
--    text. fn_is_answer_run() refuses unknown items, and times and scores must be numbers, judged values numbers or true/false.
--    Chunk numbers, document numbers and the versions code, prompt and data must have the shape the application makes. The versions
--    dictionary and embedding are names a company chooses, with no agreed shape: 1 to 200 characters without a space, so a sentence
--    is refused but one short word is not. The names of numbers and judged pieces are checked for their shape only, so a new step or
--    a new piece needs no increment. A piece may be judged more than once.
-- 3. answer_pending: the same two records, kept while the company records only answers with feedback. When feedback comes the
--    application takes the row with fn_take_answer_pending(), which returns it only to the person who got the answer and only
--    within pending_hours. The deployment check does not allow rag_app a DELETE on any table, and it needs none.
-- 4. answer_feedback.trace_id: the answer a report is about. NULL when the application could not confirm it.
--    answer_pending_feedback: reports that came before their answer was saved. The save, or a second try after the report, takes
--    them with fn_link_pending_feedback(), which fills trace_id only when the person who reported is the person who got the
--    answer. No foreign key to answer_feedback: it would stop a quarter from being detached.
-- 5. A CHECK for system_setting answer_record with the same rules as rag_shared/policy_settings/answer_record.py;
--    test_system_setting_checks.py compares both. Without a stored row the defaults apply here too (24 hours, 90 days).
-- Service accounts: rag_app may only INSERT into the three tables, rag_batch may only call the two purge functions. Nobody reads them.
-- Release order: the worker and intake (they accept both guards), this increment, then the API. When the API has to go first,
-- store answer_record with mode off until this increment is in: answers go out either way, only their records are missing.
-- Undo: infra/database/proposals/v2.4/answer-record.rollback.sql
DO $answer_record_contract$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_proc
        WHERE oid = 'public.v21_guard_audit_action()'::regprocedure AND proowner = current_user::regrole AND NOT prosecdef
    ) THEN
        RAISE EXCEPTION 'Audit guard replacement requires the existing invoker function to be owned by the migration role';
    END IF;
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class c
        WHERE (c.oid IN ('public.system_setting'::regclass, 'public.answer_feedback'::regclass)
               OR c.oid IN (SELECT inhrelid FROM pg_catalog.pg_inherits WHERE inhparent = 'public.answer_feedback'::regclass))
          AND c.relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'Migration role must own public.system_setting, public.answer_feedback and its partitions';
    END IF;
END;
$answer_record_contract$;

-- The items of a qa_answer audit: exactly these, never text of the question or the answer.
CREATE OR REPLACE FUNCTION public.fn_is_qa_answer(p_event JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_event, ARRAY['trace_id', 'answered_at', 'result', 'llm', 'docs'],
                                    ARRAY['trace_id', 'answered_at', 'result', 'llm', 'docs'])
        AND jsonb_typeof(p_event -> 'trace_id') = 'string' AND p_event ->> 'trace_id' ~ '^[a-z]{1,8}-[0-9a-f]{32}$'
        AND jsonb_typeof(p_event -> 'answered_at') = 'string'
        AND p_event ->> 'answered_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{3}[+]09:00$'
        AND public.fn_setting_is_choice(p_event -> 'result', ARRAY['answered', 'insufficient', 'fallback', 'failed'])
        AND public.fn_setting_is_choice(p_event -> 'llm', ARRAY['none', 'local', 'remote'])
        AND CASE WHEN jsonb_typeof(p_event -> 'docs') = 'array' THEN NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_event -> 'docs') AS d(doc) WHERE NOT coalesce(
                public.fn_setting_is_object(d.doc, ARRAY['doc_id', 'version_id', 'security_level', 'shown', 'sent'],
                                            ARRAY['doc_id', 'version_id', 'security_level', 'shown', 'sent'])
                AND jsonb_typeof(d.doc -> 'doc_id') = 'string' AND length(d.doc ->> 'doc_id') <= 64
                AND d.doc ->> 'doc_id' ~ '^[A-Z0-9]+(?:-[A-Z0-9]+)*$'
                AND jsonb_typeof(d.doc -> 'version_id') = 'string'
                AND d.doc ->> 'version_id' ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
                AND (d.doc -> 'security_level' = 'null'
                     OR public.fn_setting_is_choice(d.doc -> 'security_level', ARRAY['A', 'B', 'C', 'D']))
                AND jsonb_typeof(d.doc -> 'shown') = 'boolean' AND jsonb_typeof(d.doc -> 'sent') = 'boolean', false)) END, false)
$$;

-- An object whose values are all numbers or null. The names are free.
CREATE OR REPLACE FUNCTION public.fn_is_number_map(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(CASE WHEN jsonb_typeof(p_value) = 'object' THEN NOT EXISTS (
        SELECT FROM jsonb_each(p_value) AS e(name, value)
        WHERE e.name !~ '^[a-z][a-z0-9_]{0,63}$' OR jsonb_typeof(e.value) NOT IN ('number', 'null')) END, false)
$$;

-- How an answer was computed. Strings are limited to chunk numbers, fixed words, codes and version names.
-- tests/unit/test_answer_record_words.py compares the shapes with the code that makes the values.
CREATE OR REPLACE FUNCTION public.fn_is_answer_run(p_run JSONB)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        public.fn_setting_is_object(p_run, ARRAY['attempts', 'evidence', 'rewrite', 'sentences', 'llm_error', 'ms', 'versions'],
                                    ARRAY['attempts', 'evidence', 'rewrite', 'sentences', 'llm_error', 'ms', 'versions'])
        AND public.fn_setting_is_choice(p_run -> 'rewrite', ARRAY['none', 'rule', 'llm'])
        AND public.fn_is_number_map(p_run -> 'ms')
        AND (p_run -> 'sentences' = 'null' OR public.fn_is_number_map(p_run -> 'sentences'))
        AND (p_run -> 'llm_error' = 'null' OR (jsonb_typeof(p_run -> 'llm_error') = 'string' AND p_run ->> 'llm_error' ~ '^[A-Z_]{1,64}$'))
        AND public.fn_setting_is_object(p_run -> 'versions', ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'policy'],
                                        ARRAY['code', 'prompt', 'dictionary', 'embedding', 'data', 'policy'])
        AND public.fn_is_number_map(p_run #> '{versions,policy}')
        AND NOT EXISTS (
            SELECT FROM (VALUES
                ('code', false, '^[0-9a-f]{16}$'), ('prompt', false, '^[0-9a-f]{16}$'),
                ('dictionary', true, '^\S{1,200}$'), ('embedding', true, '^\S{1,200}$'),
                ('data', true, '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{6})?[+]09:00$')) AS v(name, may_be_null, shape)
            WHERE NOT coalesce(CASE jsonb_typeof(p_run -> 'versions' -> v.name)
                WHEN 'string' THEN p_run -> 'versions' ->> v.name ~ v.shape WHEN 'null' THEN v.may_be_null END, false))
        AND CASE WHEN jsonb_typeof(p_run -> 'evidence') = 'array' THEN NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_run -> 'evidence') AS e(chunk_id)
            WHERE jsonb_typeof(e.chunk_id) <> 'string' OR e.chunk_id #>> '{}' !~ '^[^:]{1,64}::[^:]{1,32}::c[0-9]{3,}$') END
        AND CASE WHEN jsonb_typeof(p_run -> 'attempts') = 'array' THEN NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_run -> 'attempts') AS a(attempt) WHERE NOT coalesce(
                public.fn_setting_is_object(a.attempt,
                    ARRAY['attempt_no', 'query', 'strategy', 'is_fallback', 'reason_codes', 'hits', 'ms', 'judged', 'candidates'],
                    ARRAY['attempt_no', 'query', 'strategy', 'is_fallback', 'reason_codes', 'hits', 'ms', 'judged', 'candidates'])
                AND public.fn_setting_is_int(a.attempt -> 'attempt_no', 0, 9)
                AND public.fn_setting_is_choice(a.attempt -> 'query', ARRAY['question', 'rewritten', 'with_previous'])
                AND public.fn_setting_is_choice(a.attempt -> 'strategy', ARRAY['hybrid', 'graph_hybrid'])
                AND jsonb_typeof(a.attempt -> 'is_fallback') = 'boolean'
                AND jsonb_typeof(a.attempt -> 'reason_codes') = 'array'
                AND a.attempt ->> 'reason_codes' ~ '^\[("[A-Z_]{1,64}"(, )?)*\]$'
                AND public.fn_is_number_map(a.attempt -> 'hits') AND public.fn_is_number_map(a.attempt -> 'ms')
                AND public.fn_setting_is_object(a.attempt -> 'judged', ARRAY['lacking', 'chunks', 'pieces'], ARRAY['lacking', 'chunks', 'pieces'])
                AND jsonb_typeof(a.attempt #> '{judged,lacking}') = 'boolean' AND jsonb_typeof(a.attempt #> '{judged,chunks}') = 'number'
                AND CASE WHEN jsonb_typeof(a.attempt #> '{judged,pieces}') = 'array' THEN NOT EXISTS (
                    SELECT FROM jsonb_array_elements(a.attempt #> '{judged,pieces}') AS j(piece) WHERE NOT coalesce(
                        public.fn_setting_is_object(j.piece, ARRAY['piece', 'value', 'min'], ARRAY['piece', 'value', 'min'])
                        AND jsonb_typeof(j.piece -> 'piece') = 'string' AND j.piece ->> 'piece' ~ '^[a-z][a-z0-9_]{0,63}$'
                        AND jsonb_typeof(j.piece -> 'value') IN ('number', 'boolean', 'null')
                        AND jsonb_typeof(j.piece -> 'min') IN ('number', 'null'), false)) END
                AND CASE WHEN jsonb_typeof(a.attempt -> 'candidates') = 'array' THEN NOT EXISTS (
                    SELECT FROM jsonb_array_elements(a.attempt -> 'candidates') AS c(chunk) WHERE NOT coalesce(
                        jsonb_typeof(c.chunk -> 'chunk_id') = 'string' AND c.chunk ->> 'chunk_id' ~ '^[^:]{1,64}::[^:]{1,32}::c[0-9]{3,}$'
                        AND (c.chunk -> 'grade' = 'null' OR public.fn_setting_is_choice(c.chunk -> 'grade', ARRAY['A', 'B', 'C', 'D']))
                        AND public.fn_is_number_map(c.chunk - ARRAY['chunk_id', 'grade']), false)) END, false)) END, false)
$$;

CREATE TABLE IF NOT EXISTS public.answer_run (
    trace_id TEXT PRIMARY KEY CONSTRAINT chk_answer_run_trace_id CHECK (trace_id ~ '^[a-z]{1,8}-[0-9a-f]{32}$'),
    answered_at TIMESTAMPTZ NOT NULL,
    run JSONB NOT NULL CONSTRAINT chk_answer_run_run CHECK (public.fn_is_answer_run(run))
);
CREATE INDEX IF NOT EXISTS idx_answer_run_answered_at ON public.answer_run (answered_at);

CREATE TABLE IF NOT EXISTS public.answer_pending (
    trace_id TEXT PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES public.user_account (user_id) ON DELETE CASCADE,
    ip_address VARCHAR(64),
    answered_at TIMESTAMPTZ NOT NULL,
    event JSONB NOT NULL CONSTRAINT chk_answer_pending_event CHECK (public.fn_is_qa_answer(event) AND event ->> 'trace_id' = trace_id),
    run JSONB NOT NULL CONSTRAINT chk_answer_pending_run CHECK (public.fn_is_answer_run(run))
);
CREATE INDEX IF NOT EXISTS idx_answer_pending_answered_at ON public.answer_pending (answered_at);

ALTER TABLE public.answer_feedback
    ADD COLUMN IF NOT EXISTS trace_id TEXT,
    DROP CONSTRAINT IF EXISTS chk_answer_feedback_trace_id,
    ADD CONSTRAINT chk_answer_feedback_trace_id CHECK (trace_id ~ '^[a-z]{1,8}-[0-9a-f]{32}$');

CREATE TABLE IF NOT EXISTS public.answer_pending_feedback (
    trace_id TEXT NOT NULL CONSTRAINT chk_answer_pending_feedback_trace_id CHECK (trace_id ~ '^[a-z]{1,8}-[0-9a-f]{32}$'),
    feedback_id UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,  -- of the report: the partition key of answer_feedback
    user_id UUID NOT NULL REFERENCES public.user_account (user_id) ON DELETE CASCADE,
    PRIMARY KEY (trace_id, feedback_id)
);

CREATE OR REPLACE FUNCTION public.fn_take_answer_pending(p_trace_id TEXT, p_user_id UUID)
RETURNS TABLE (event JSONB, run JSONB, ip_address TEXT, answered_at TIMESTAMPTZ)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    DELETE FROM public.answer_pending p
    WHERE p.trace_id = p_trace_id AND p.user_id = p_user_id
      AND p.answered_at > now() - make_interval(hours => coalesce(
          (SELECT (s.setting_value ->> 'pending_hours')::int FROM public.system_setting s WHERE s.setting_key = 'answer_record'), 24))
    RETURNING p.event, p.run, p.ip_address::text, p.answered_at
$$;

-- Returns how many reports it linked. VOLATILE on purpose: the caller takes the lock of this answer in the statement before, and only a
-- volatile function then sees what the other side committed.
CREATE OR REPLACE FUNCTION public.fn_link_pending_feedback(p_trace_id TEXT, p_user_id UUID)
RETURNS INT
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_report RECORD;
    v_linked INT := 0;
BEGIN
    -- answer_feedback is touched only when a report waits: saving any other answer must not lock its partitions.
    FOR v_report IN
        DELETE FROM public.answer_pending_feedback p WHERE p.trace_id = p_trace_id AND p.user_id = p_user_id RETURNING p.feedback_id, p.created_at
    LOOP
        UPDATE public.answer_feedback f SET trace_id = p_trace_id
        WHERE f.feedback_id = v_report.feedback_id AND f.created_at = v_report.created_at AND f.user_id = p_user_id AND f.trace_id IS NULL;
        IF FOUND THEN
            v_linked := v_linked + 1;
        END IF;
    END LOOP;
    RETURN v_linked;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_purge_answer_runs()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_deleted INT;
BEGIN
    DELETE FROM public.answer_run WHERE answered_at < now() - make_interval(days => coalesce(
        (SELECT (setting_value ->> 'keep_days')::int FROM public.system_setting WHERE setting_key = 'answer_record'), 90));
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

-- Everything goes when the company turned recording off: those rows are never moved. Returns the rows deleted from both tables.
CREATE OR REPLACE FUNCTION public.fn_purge_answer_pending()
RETURNS INT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_setting JSONB := (SELECT setting_value FROM public.system_setting WHERE setting_key = 'answer_record');
    v_deleted INT;
    v_reports INT;
BEGIN
    DELETE FROM public.answer_pending
    WHERE v_setting ->> 'mode' = 'off'
       OR answered_at <= now() - make_interval(hours => coalesce((v_setting ->> 'pending_hours')::int, 24));
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    DELETE FROM public.answer_pending_feedback
    WHERE v_setting ->> 'mode' = 'off'
       OR created_at <= now() - make_interval(hours => coalesce((v_setting ->> 'pending_hours')::int, 24));
    GET DIAGNOSTICS v_reports = ROW_COUNT;
    RETURN v_deleted + v_reports;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_is_qa_answer(JSONB), public.fn_is_number_map(JSONB), public.fn_is_answer_run(JSONB),
    public.fn_take_answer_pending(TEXT, UUID), public.fn_link_pending_feedback(TEXT, UUID), public.fn_purge_answer_runs(),
    public.fn_purge_answer_pending() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_is_qa_answer(JSONB), public.fn_is_number_map(JSONB), public.fn_is_answer_run(JSONB),
    public.fn_take_answer_pending(TEXT, UUID), public.fn_link_pending_feedback(TEXT, UUID) TO rag_app;
GRANT EXECUTE ON FUNCTION public.fn_purge_answer_runs(), public.fn_purge_answer_pending() TO rag_batch;
GRANT INSERT ON public.answer_run, public.answer_pending, public.answer_pending_feedback TO rag_app;

CREATE OR REPLACE FUNCTION public.v21_guard_audit_action() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
    IF current_user = 'rag_db_migrator' AND NEW.action = 'doc_expire' THEN
        RETURN NEW;
    END IF;
    IF session_user = 'rag_pipeline' OR current_user = 'rag_pipeline' THEN
        IF NEW.action = 'doc_expire' AND NEW.actor_user_id IS NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, and doc_expire without an actor' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','builder_publish','pack_switch',
             'dict_update','relation_type_update','audit_log_view','policy_update','ojt_update','golden_export','qa_answer') OR NEW.action IS NULL THEN
            RAISE EXCEPTION 'Audit action is outside the API policy' USING ERRCODE = '42501';
        END IF;
    END IF;
    -- Nested on purpose: the other accounts may not execute fn_is_qa_answer, and that is checked even when an AND before it is false.
    IF NEW.action = 'qa_answer' THEN
        IF NEW.actor_user_id IS NULL OR NEW.target_user_id IS NOT NULL OR NOT public.fn_is_qa_answer(NEW.detail_json) THEN
            RAISE EXCEPTION 'A qa_answer audit needs the person who got the answer and only the agreed items' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$guard$;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_answer_record,
    ADD CONSTRAINT chk_system_setting_answer_record CHECK (
        setting_key <> 'answer_record' OR coalesce(
            public.fn_setting_is_object(setting_value, ARRAY['mode', 'pending_hours', 'keep_days'], ARRAY['mode', 'pending_hours', 'keep_days'])
            AND public.fn_setting_is_choice(setting_value -> 'mode', ARRAY['all', 'feedback_only', 'off'])
            AND public.fn_setting_is_int(setting_value -> 'pending_hours', 1, 168)
            AND public.fn_setting_is_int(setting_value -> 'keep_days', 7, 365), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_answer_record;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: answer_record. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;
