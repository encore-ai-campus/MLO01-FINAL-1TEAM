-- Rolling back or reactivating a version also sets the document's access (grade, departments, is_discoverable).
-- The rule is restored_access() in rag_shared/policy/access_scope.py:
--   * the version that was published last, reactivated: the document keeps its present access, unless that access was widened
--     (or moved to other departments) while no version was current (closed, or past its end date and not closed yet);
--   * any other version: the narrower of the document's access and what the version's header allowed. Never wider.
-- 1. fn_access_within() compares two values. test_restore_access.py compares it with the Python rule on every pair of values.
--    A grade may only stay or become stricter (A is the strictest, then B, C, D). Departments may only stay or be removed; a
--    document open to PUBLIC or ALL_EMP may take any list (ALL_EMP cannot become PUBLIC: that needs grade D). Grade A or B with
--    PUBLIC or ALL_EMP is refused, and so is a name that is empty or only spaces (what str.strip() removes in Python).
-- 2. fn_narrow_document_access(): rag_pipeline moves the version but may not write security_level, allowed_depts or
--    is_discoverable, and still may not. It calls this function in the same transaction, and the function refuses any value
--    wider than the stored one. is_discoverable is never turned on, and goes off when the document is not grade B.
--    The caller holds the document row already; the function locks it again so that it is safe on its own.
-- 3. document.last_published_version_id: the version that is published now or was published last. NULL when access was widened
--    while that version was not current, even if it was narrowed again afterwards; it stays NULL until a version is published.
--    "Current" means the same as current_predicate() in rag_shared/current_version.py (test_last_published_version.py compares
--    them). Only the trigger writes the column (no service account has the right). It is written when the pointer moves to a
--    version, not when the document closes: a version can be past its end date for hours before the daily job closes it.
--    NULL gives the narrower access. No foreign key: versions are never deleted, and the value is only compared.
--    Documents that have a current version now are filled in once, when the column is added. Closed documents and versions past
--    their end date stay NULL: nobody knows whether their access was widened since. The fill must not look like an edit, so
--    trg_document_updated_at is off for that one statement. ADD COLUMN already holds an ACCESS EXCLUSIVE lock on the table until
--    commit: other sessions wait and never write without the trigger, and a failure rolls the switch back too.
-- Release order: this increment, then the worker, then the API. Before it, a request that would narrow a document is refused
-- and every reactivated version gets the narrower access.
-- Undo: infra/database/proposals/v2.4/narrow-document-access.rollback.sql
DO $narrow_access_contract$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_class WHERE oid = 'public.document'::regclass AND relowner = current_user::regrole) THEN
        RAISE EXCEPTION 'Migration role must own public.document';
    END IF;
END;
$narrow_access_contract$;

-- True when the first access is the same as the second one or narrower. Anything unreadable (NULL included) is false.
CREATE OR REPLACE FUNCTION public.fn_access_within(p_level TEXT, p_depts TEXT[], p_from_level TEXT, p_from_depts TEXT[])
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        p_level IN ('A', 'B', 'C', 'D')
        AND ascii(p_level) <= ascii(p_from_level)
        AND (p_level IN ('C', 'D') OR NOT p_depts && ARRAY['PUBLIC', 'ALL_EMP'])
        AND NOT EXISTS (SELECT FROM unnest(p_depts) AS name WHERE btrim(name,
            E'\u0009\u000A\u000B\u000C\u000D\u001C\u001D\u001E\u001F \u0085\u00A0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200A\u2028\u2029\u202F\u205F\u3000') = '')
        AND (p_from_depts && ARRAY['PUBLIC', 'ALL_EMP'] OR p_depts <@ p_from_depts), false)
$$;
REVOKE ALL ON FUNCTION public.fn_access_within(TEXT, TEXT[], TEXT, TEXT[]) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.fn_narrow_document_access(p_doc_id VARCHAR, p_security_level TEXT, p_allowed_depts TEXT[])
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_level TEXT;
    v_depts TEXT[];
BEGIN
    SELECT security_level, allowed_depts INTO v_level, v_depts FROM public.document WHERE doc_id = p_doc_id FOR UPDATE;
    IF NOT public.fn_access_within(p_security_level, p_allowed_depts, v_level, v_depts) THEN  -- a missing document too
        RAISE EXCEPTION 'Document access may only be narrowed' USING ERRCODE = 'check_violation';
    END IF;
    UPDATE public.document
       SET security_level = p_security_level, allowed_depts = p_allowed_depts,
           is_discoverable = is_discoverable AND p_security_level = 'B'
     WHERE doc_id = p_doc_id;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_narrow_document_access(VARCHAR, TEXT, TEXT[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_narrow_document_access(VARCHAR, TEXT, TEXT[]) TO rag_pipeline;

DO $last_published_column$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_attribute
               WHERE attrelid = 'public.document'::regclass AND attname = 'last_published_version_id' AND NOT attisdropped) THEN
        RETURN;  -- a second run must not fill in what the trigger has cleared
    END IF;
    ALTER TABLE public.document ADD COLUMN last_published_version_id UUID;
    ALTER TABLE public.document DISABLE TRIGGER trg_document_updated_at;
    UPDATE public.document d SET last_published_version_id = v.version_id
      FROM public.document_version v
     WHERE v.version_id = d.current_version_id AND v.version_status = 'active'
       AND (v.effective_to IS NULL OR v.effective_to >= (now() AT TIME ZONE 'Asia/Seoul')::date);
    ALTER TABLE public.document ENABLE TRIGGER trg_document_updated_at;
END;
$last_published_column$;

CREATE OR REPLACE FUNCTION public.fn_keep_last_published_version()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NEW.current_version_id IS NOT NULL AND NEW.current_version_id IS DISTINCT FROM OLD.current_version_id THEN
        NEW.last_published_version_id := NEW.current_version_id;
    END IF;
    IF NOT public.fn_access_within(NEW.security_level, NEW.allowed_depts, OLD.security_level, OLD.allowed_depts)
       AND NOT EXISTS (SELECT FROM public.document_version v
                       WHERE v.version_id = NEW.current_version_id AND v.version_status = 'active'
                         AND (v.effective_to IS NULL OR v.effective_to >= (now() AT TIME ZONE 'Asia/Seoul')::date)) THEN
        NEW.last_published_version_id := NULL;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_keep_last_published_version() FROM PUBLIC;
CREATE OR REPLACE TRIGGER trg_document_last_published
    BEFORE UPDATE OF current_version_id, security_level, allowed_depts ON public.document
    FOR EACH ROW EXECUTE FUNCTION public.fn_keep_last_published_version();
