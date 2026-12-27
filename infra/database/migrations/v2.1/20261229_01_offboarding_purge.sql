-- Removing the e-mail address and the employee number of people who left from the documents (job purge_offboarded of PIPE).
-- 1. CHECK for the setting key offboarding_purge, with the same judgement as rag_shared/policy_settings/offboarding_purge.py;
--    test_system_setting_checks.py compares both on generated values. The CHECK is chk_system_setting_offboarding_purge. Do not take it
--    for the table below: the setting says who is removed and when, the table says how far the removal got.
-- 2. Table offboarding_purge, one row per account whose data is removed. The audit row that says the account was closed leaves the
--    database with its quarter, so this table is what later nights read. It holds no e-mail address, employee number or login name:
--    the job reads them from user_account each time. Only rag_pipeline reads and writes it, and nobody deletes a row.
-- 3. The job marks an original it removes in document_intake.original_gone_at of 20261227_11, which must be there: every part of PIPE that
--    expects an original in the store already looks at that column. A person can set the same mark for a file that is lost, so the job also
--    writes the intake into offboarding_purge.removed_originals in the same transaction: such an original is never called back.
-- 4. fn_redact_offboarded_section(): the two functions of 20261202_01 and 20261208_00 rewrite the document and the text of a chunk but
--    not the heading path of a chunk, which repeats the headings of the document. Like them it works on a version already marked removed.
-- 5. The audit guard takes offboarding_purge from rag_pipeline when it names who asked (actor) and whose data (target): the job writes it
--    before it removes anything for an account that a person picked (--account). rag_app may not write it. The same goes for
--    original_mark with an actor: a person said that an original is not in the store, or is back (store_move). Everything else stays.
-- rag_pipeline must be able to read login_id, email and employee_no of user_account (17th reply, line 60), and must not be able to read
-- password_hash. Only an administrator can be sure to give that right: releases/rag-v2.4.31.prepare.sql.
-- Release order: the prepare file, this increment, then every worker of PIPE, then the nightly job. A worker of an older release skips
-- the next upload of a document whose original was removed.
-- Undo: proposals/v2.4/offboarding-purge.rollback.sql. What was removed from documents and from the store does not come back.
-- If a stored offboarding_purge row already fails the check the migration stops and names the key (never the value). Safe to run twice.

DO $offboarding_contract$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_class
        WHERE oid IN ('public.system_setting'::regclass, 'public.chunk'::regclass,
                      'public.chunk_history'::regclass, to_regclass('public.offboarding_purge'))
          AND relowner <> current_user::regrole
    ) THEN
        RAISE EXCEPTION 'The offboarding purge requires system_setting, chunk and chunk_history to be owned by the migration role';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_proc WHERE oid = 'public.v21_guard_audit_action()'::regprocedure
                     AND proowner = current_user::regrole AND NOT prosecdef) THEN
        RAISE EXCEPTION 'The migration role must own the audit guard';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_attribute WHERE attrelid = 'public.document_intake'::regclass
                     AND attname = 'original_gone_at' AND NOT attisdropped) THEN
        RAISE EXCEPTION 'The offboarding purge requires document_intake.original_gone_at (20261227_11)';
    END IF;
    IF NOT (has_column_privilege('rag_pipeline', 'public.user_account', 'login_id', 'SELECT')
            AND has_column_privilege('rag_pipeline', 'public.user_account', 'email', 'SELECT')
            AND has_column_privilege('rag_pipeline', 'public.user_account', 'employee_no', 'SELECT')) THEN
        RAISE EXCEPTION 'rag_pipeline must read login_id, email and employee_no of public.user_account (release prepare file)';
    END IF;
    IF has_column_privilege('rag_pipeline', 'public.user_account', 'password_hash', 'SELECT') THEN
        RAISE EXCEPTION 'rag_pipeline must not read public.user_account.password_hash';
    END IF;
END;
$offboarding_contract$;

CREATE OR REPLACE FUNCTION public.fn_check_setting_offboarding_purge(p_value JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys CONSTANT TEXT[] := ARRAY['enabled', 'reasons', 'wait_days', 'min_digits', 'max_documents'];
BEGIN
    IF NOT coalesce(
        public.fn_setting_is_object(p_value, keys, keys)
        AND jsonb_typeof(p_value -> 'enabled') = 'boolean'
        AND public.fn_setting_is_int(p_value -> 'wait_days', 0, 365)
        AND public.fn_setting_is_int(p_value -> 'min_digits', 7, 20)
        AND public.fn_setting_is_int(p_value -> 'max_documents', 1, 100000)
        AND public.fn_setting_is_list(p_value -> 'reasons', NULL, 1),
        false) THEN
        RETURN false;
    END IF;
    RETURN NOT EXISTS (SELECT FROM jsonb_array_elements(p_value -> 'reasons') AS e(item) WHERE NOT public.fn_setting_is_trimmed(e.item, 100));
END;
$$;
REVOKE ALL ON FUNCTION public.fn_check_setting_offboarding_purge(JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_check_setting_offboarding_purge(JSONB) TO rag_app;

ALTER TABLE public.system_setting
    DROP CONSTRAINT IF EXISTS chk_system_setting_offboarding_purge,
    ADD CONSTRAINT chk_system_setting_offboarding_purge CHECK (
        setting_key <> 'offboarding_purge' OR coalesce(public.fn_check_setting_offboarding_purge(setting_value), false)) NOT VALID;
DO $setting_validate$
BEGIN
    ALTER TABLE public.system_setting VALIDATE CONSTRAINT chk_system_setting_offboarding_purge;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'system_setting values fail the new checks for: offboarding_purge. Fix that row through the policy API or by hand, then re-run';
END;
$setting_validate$;

CREATE TABLE IF NOT EXISTS public.offboarding_purge (
    user_id         UUID PRIMARY KEY REFERENCES public.user_account (user_id) ON DELETE CASCADE,
    deactivated_at  TIMESTAMPTZ NOT NULL,           -- time of the audit row that closed the account; for by_hand the time it was picked
    reason          TEXT,                           -- reason in that audit row, compared with the setting every night; NULL for by_hand
    by_hand         BOOLEAN NOT NULL DEFAULT false, -- picked by a person (--account): the setting is not looked at
    state           VARCHAR(16) NOT NULL DEFAULT 'open' CONSTRAINT chk_offboarding_purge_row_state
                    -- waiting: wait_days not over; stopped: the setting no longer names the reason; too_many: over max_documents
                    CHECK (state IN ('open', 'done', 'reactivated', 'waiting', 'stopped', 'too_many')),
    first_done_at   TIMESTAMPTZ,                    -- first time every place was read again and held none of the values
    seen_until      TIMESTAMPTZ,                    -- everything created up to here was looked at by a walk that reached the end
    lap_from        TIMESTAMPTZ,                    -- the walk that has not reached the end: what seen_until becomes, and where to go on
    lap_at          TIMESTAMPTZ,
    lap_id          UUID,
    searched        TEXT[] NOT NULL DEFAULT '{}'    -- names of the account columns that were looked for, never their values
                    CONSTRAINT chk_offboarding_purge_row_searched CHECK (searched <@ ARRAY['email', 'employee_no', 'login_id']),
    left_ids        UUID[] NOT NULL DEFAULT '{}',   -- versions and intakes to look at again: could not be read or removed
    checked_ids     UUID[] NOT NULL DEFAULT '{}',   -- a person looked at the unsure address in these: it belongs to somebody else
    purged_docs     TEXT[] NOT NULL DEFAULT '{}',   -- documents removed because of this account, counted against max_documents
    removed_originals UUID[] NOT NULL DEFAULT '{}', -- intakes whose original this job removed because of this account
    CONSTRAINT chk_offboarding_purge_row_lap CHECK (num_nulls(lap_from, lap_at, lap_id) IN (0, 3)),
    CONSTRAINT chk_offboarding_purge_row_reason CHECK (by_hand OR reason IS NOT NULL)
);
REVOKE ALL ON public.offboarding_purge FROM PUBLIC, rag_app, rag_pipeline, rag_batch;
GRANT SELECT, INSERT, UPDATE ON public.offboarding_purge TO rag_pipeline;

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
        IF NEW.action = 'offboarding_purge' AND NEW.actor_user_id IS NOT NULL AND NEW.target_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action = 'original_mark' AND NEW.actor_user_id IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.action IS NULL OR NEW.action NOT IN ('doc_upload', 'acl_denied', 'builder_publish') THEN
            RAISE EXCEPTION 'rag_pipeline can only write doc_upload, acl_denied and builder_publish audits, doc_expire without an actor, original_mark with an actor, and offboarding_purge with an actor and a target' USING ERRCODE = '42501';
        END IF;
    ELSIF session_user = 'rag_app' OR current_user = 'rag_app' THEN
        IF NEW.action NOT IN ('signup','approve','deactivate','reactivate','role_dept_change','login',
             'signup_revision_requested','signup_reject','acl_denied','doc_view','doc_approve','doc_reject','doc_abandon',
             'doc_unpublish','doc_verify','doc_extend','doc_expire','doc_reactivate','doc_acl_update',
             'doc_acl_rollback','doc_rollback','review_revoke','pack_switch',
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

CREATE OR REPLACE FUNCTION public.fn_redact_offboarded_section(p_chunk_id VARCHAR(128), p_section_path TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    UPDATE public.chunk c SET section_path = p_section_path
      FROM public.document_version dv
     WHERE c.chunk_id = p_chunk_id AND c.version_id = dv.version_id AND dv.pii_purged_at IS NOT NULL;
    IF FOUND THEN
        RETURN TRUE;
    END IF;
    UPDATE public.chunk_history c SET section_path = p_section_path
      FROM public.document_version dv
     WHERE c.chunk_id = p_chunk_id AND c.version_id = dv.version_id AND dv.pii_purged_at IS NOT NULL;
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_redact_offboarded_section(VARCHAR, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_redact_offboarded_section(VARCHAR, TEXT) TO rag_pipeline;
