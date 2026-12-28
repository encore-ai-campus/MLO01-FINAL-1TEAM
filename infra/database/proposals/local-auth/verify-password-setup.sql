-- DBA read-only gate after the separately approved account/one-time-link proposals.
-- This checks the installed interface, not API policy or end-to-end token behavior.
BEGIN READ ONLY;
SET LOCAL search_path = pg_catalog, pg_temp;
DO $contract$
DECLARE
    signature text;
    fn oid;
BEGIN
    IF current_database() <> 'rag_v21_teamdev'
       OR to_regnamespace('upmutok_auth') IS NULL OR to_regnamespace('upmutok_accounts') IS NULL
       OR to_regclass('upmutok_accounts.password_setup_token') IS NULL
       OR to_regclass('upmutok_accounts.password_setup_rate') IS NULL
       OR to_regprocedure('upmutok_accounts.register(uuid,text,text,text,text)') IS NOT NULL
       OR (SELECT count(*) FROM pg_roles
           WHERE rolname IN ('rag_auth','rag_account_owner','rag_account_ops')
             AND rolcanlogin = (rolname <> 'rag_account_owner')
             AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) <> 3
    THEN RAISE EXCEPTION 'One-time setup is not ready; keep account writes disabled'; END IF;

    IF EXISTS (SELECT FROM pg_auth_members WHERE member IN
               ('rag_auth'::regrole,'rag_account_owner'::regrole,'rag_account_ops'::regrole)
               OR roleid IN ('rag_auth'::regrole,'rag_account_owner'::regrole,'rag_account_ops'::regrole))
       OR NOT has_database_privilege('rag_account_ops',current_database(),'CONNECT')
       OR NOT has_schema_privilege('rag_account_ops','upmutok_accounts','USAGE')
       OR has_schema_privilege('rag_auth','upmutok_accounts','USAGE,CREATE')
       OR has_schema_privilege('rag_account_ops','upmutok_auth','USAGE,CREATE')
       OR has_schema_privilege('rag_account_ops','upmutok_accounts','CREATE')
       OR has_schema_privilege('rag_db_migrator','upmutok_auth','CREATE')
       OR EXISTS (SELECT FROM unnest(ARRAY['public.user_account','upmutok_accounts.password_setup_token',
                                             'upmutok_accounts.password_setup_rate']) AS t
                  WHERE has_any_column_privilege('rag_account_ops',t,'SELECT,INSERT,UPDATE,REFERENCES')
                     OR has_table_privilege('rag_account_ops',t,'DELETE,TRUNCATE,TRIGGER'))
    THEN RAISE EXCEPTION 'Unexpected direct or inherited account privileges'; END IF;

    FOREACH signature IN ARRAY ARRAY['register(uuid,text,text,text)', 'setup_list(uuid)',
        'approve(uuid,uuid,text,text,text)', 'review_application(uuid,uuid,text,text,text)',
        'setup_issue(uuid,uuid,bytea,boolean)', 'setup_token(bytea,text)', 'setup_limit(inet)']
    LOOP
        fn := to_regprocedure('upmutok_accounts.' || signature);
        IF NOT EXISTS (
            SELECT FROM pg_proc p WHERE p.oid=fn AND p.proowner='rag_account_owner'::regrole AND p.prosecdef
              AND 'search_path=pg_catalog' = ANY(p.proconfig)
              AND has_function_privilege('rag_account_ops',p.oid,'EXECUTE')
              AND NOT has_function_privilege('rag_account_ops',p.oid,'EXECUTE WITH GRANT OPTION')
              AND NOT has_function_privilege('rag_auth',p.oid,'EXECUTE')
              AND NOT EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                              WHERE a.privilege_type='EXECUTE' AND a.grantee NOT IN
                              (p.proowner,'rag_account_ops'::regrole))
        ) THEN RAISE EXCEPTION 'Unsafe or missing password setup function %', signature; END IF;
    END LOOP;
END;
$contract$;
ROLLBACK;
