-- Isolated fixtures only. Run after creating the test service roles and v2.1 schema.
GRANT USAGE, CREATE ON SCHEMA public TO rag_db_migrator;
CREATE SCHEMA upmutok_auth AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA upmutok_auth FROM PUBLIC;
GRANT CREATE ON SCHEMA upmutok_auth TO rag_db_migrator;
GRANT USAGE ON SCHEMA upmutok_auth TO rag_db_migrator WITH GRANT OPTION;
ALTER TABLE public.user_account OWNER TO rag_db_migrator;
GRANT INSERT (action, actor_user_id, target_user_id, detail_json, ip_address)
    ON public.auth_audit_log TO rag_db_migrator;
