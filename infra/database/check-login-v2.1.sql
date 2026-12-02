-- Read-only preflight for the v2.2 login rollout. No table contents are read.
WITH objects AS (
    SELECT to_regclass('public.user_account') AS account_table,
           to_regclass('upmutok_auth.session') AS session_table,
           to_regclass('upmutok_auth.login_failure') AS failure_table,
           to_regclass('upmutok_auth.failure_state') AS failure_state_table,
           to_regclass('upmutok_auth.ip_limit') AS ip_table
)
SELECT current_database() AS target_database,
       account_table IS NOT NULL AS v21_account_table,
       EXISTS (
           SELECT FROM pg_attribute
           WHERE attrelid = account_table AND attname = 'login_id'
             AND attnum > 0 AND NOT attisdropped
       ) AS login_id_column,
       EXISTS (
           SELECT FROM pg_attribute
           WHERE attrelid = session_table AND attname = 'expires_at'
             AND attnum > 0 AND NOT attisdropped
       ) AS v22_session_table,
       failure_table IS NOT NULL AS failure_table,
       failure_state_table IS NOT NULL AS failure_state_table,
       ip_table IS NOT NULL AS ip_limit_table,
       COALESCE((SELECT rolcanlogin FROM pg_roles WHERE rolname = 'rag_auth'), false) AS auth_role_can_login
FROM objects;
