-- db-release: new-local-auth-schema
-- Run only as the privileged preparation inside the reviewed DB01 batch.
DO $guard$
BEGIN
 IF current_user <> 'postgres'
    OR to_regprocedure('pg_temp.fingerprint(jsonb)') IS NULL
    OR to_regclass('db_release.migration_history') IS NULL
    OR (SELECT count(*) FROM db_release.migration_history) <> 16
    OR (SELECT max(version) FROM db_release.migration_history) IS DISTINCT FROM '20261223_02'
    OR current_database() <> 'rag_v21_teamdev'
    OR to_regnamespace('upmutok_auth') IS NOT NULL
    OR has_any_column_privilege('rag_auth','public.user_account','INSERT,UPDATE,REFERENCES')
    OR has_table_privilege('rag_auth','public.user_account','DELETE,TRUNCATE,TRIGGER')
    OR has_any_column_privilege('rag_auth','public.auth_audit_log','INSERT,UPDATE,REFERENCES')
    OR has_table_privilege('rag_auth','public.auth_audit_log','DELETE,TRUNCATE,TRIGGER,MAINTAIN')
    OR has_table_privilege('rag_db_migrator','public.auth_audit_log','INSERT')
    OR NOT EXISTS (SELECT FROM pg_class WHERE oid='public.user_account'::regclass AND relowner='rag_db_migrator'::regrole)
    OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rag_db_migrator'
                   AND NOT (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))
    OR EXISTS (SELECT FROM pg_auth_members WHERE 'rag_db_migrator'::regrole IN (member,roleid))
    OR EXISTS (SELECT FROM pg_database d, LATERAL aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
               WHERE d.datname=current_database() AND a.grantee=0 AND a.privilege_type='CONNECT')
    OR EXISTS (
        SELECT FROM pg_attribute WHERE attrelid='public.user_account'::regclass AND attnum>0 AND NOT attisdropped
        AND (has_column_privilege('rag_auth',attrelid,attnum,'SELECT WITH GRANT OPTION')
             OR (attname NOT IN ('user_id','login_id','password_hash','status','auth_provider','name','dept_code','extra_depts','role')
                 AND has_column_privilege('rag_auth',attrelid,attnum,'SELECT')))
    )
    OR to_regclass('public.chunk_history') IS NULL
    OR to_regclass('api_rate.policy') IS NULL
    OR to_regprocedure('public.crypt(text,text)') IS NULL
    OR NOT EXISTS (SELECT FROM pg_attribute a JOIN pg_constraint c
         ON c.conrelid=a.attrelid AND c.conkey=ARRAY[a.attnum] AND c.contype='u'
         WHERE a.attrelid='public.user_account'::regclass AND a.attname='login_id' AND a.attnotnull)
    OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rag_auth' AND rolcanlogin
         AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))
    OR EXISTS (SELECT FROM pg_auth_members WHERE 'rag_auth'::regrole IN (member,roleid))
 THEN RAISE EXCEPTION 'Unexpected database or authentication contract'; END IF;
END
$guard$;
GRANT CONNECT ON DATABASE rag_v21_teamdev TO rag_auth;
GRANT USAGE ON SCHEMA public TO rag_auth;
CREATE SCHEMA upmutok_auth AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA upmutok_auth FROM PUBLIC;
-- The outer runner grants CREATE after preparation and revokes it before commit.
GRANT USAGE ON SCHEMA upmutok_auth TO rag_db_migrator;
GRANT INSERT (action,actor_user_id,target_user_id,detail_json,ip_address)
  ON public.auth_audit_log TO rag_db_migrator;
GRANT USAGE ON SCHEMA upmutok_auth TO rag_auth, rag_batch;
GRANT SELECT (user_id, login_id, password_hash, status, auth_provider, name, dept_code, extra_depts, role)
    ON public.user_account TO rag_auth;
