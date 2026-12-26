-- Rolling back or reactivating a version also narrows the document's access to what that version's header allowed.
-- rag_pipeline moves the version but may not write security_level, allowed_depts or is_discoverable, and still may not:
-- it calls this function in the same transaction, and the function refuses any value wider than the stored one.
-- The rule is narrower_access() in rag_shared/policy/__init__.py; test_restore_access.py compares both on every pair of values.
-- 1. A grade may only stay or become stricter (A is the strictest, then B, C, D).
-- 2. Departments may only stay or be removed; a document open to PUBLIC or ALL_EMP may take any list. ALL_EMP cannot become
--    PUBLIC because PUBLIC needs grade D, which rule 1 refuses.
--    A department name that is empty or only spaces (the characters str.strip() removes in Python) is refused.
-- 3. is_discoverable is never turned on, and goes off when the document is not grade B. Pairs of grade and departments that
--    the CHECKs of public.document refuse stay refused; grade A with PUBLIC or ALL_EMP is refused here.
-- The caller holds the document row already; the function locks it again so that it is safe on its own.
-- Release order: this increment, then the worker, then the API. Before it, a request that would narrow a document is refused.
-- Undo: infra/database/proposals/v2.4/narrow-document-access.rollback.sql
DO $narrow_access_contract$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_class WHERE oid = 'public.document'::regclass AND relowner = current_user::regrole) THEN
        RAISE EXCEPTION 'Migration role must own public.document';
    END IF;
END;
$narrow_access_contract$;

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
    -- A missing document or a NULL value makes the condition NULL, which is refused too.
    IF (p_security_level IN ('A', 'B', 'C', 'D')
        AND ascii(p_security_level) <= ascii(v_level)
        AND (p_security_level IN ('C', 'D') OR NOT p_allowed_depts && ARRAY['PUBLIC', 'ALL_EMP'])
        AND NOT EXISTS (SELECT FROM unnest(p_allowed_depts) AS name WHERE btrim(name,
            E'\u0009\u000A\u000B\u000C\u000D\u001C\u001D\u001E\u001F \u0085\u00A0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200A\u2028\u2029\u202F\u205F\u3000') = '')
        AND (v_depts && ARRAY['PUBLIC', 'ALL_EMP'] OR p_allowed_depts <@ v_depts)) IS NOT TRUE THEN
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
