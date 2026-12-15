"""Exercise the unnumbered LOCAL proposal inside the disposable v2.4 CI fixture."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import migrate_v21 as runner


def main(container, db):
    if (not container.startswith("db-cd-fixture-upgrade-") or db != "rag_v21_teamdev"
            or runner.run(runner.DOCKER + ["inspect", "-f", "{{.HostConfig.NetworkMode}}", container]).strip() != b"none"):
        raise RuntimeError("Expected the network-isolated upgrade fixture")

    def query(sql):
        return runner.psql(container, db, sql, stderr=subprocess.PIPE)

    directory = Path(__file__).resolve().parents[1] / "proposals/local-auth"
    prepare = (directory / "local-auth.prepare.sql").read_bytes()
    body = (directory / "local-auth.sql").read_bytes()
    history = json.loads(query(runner.HISTORY))
    sentinel = "SELECT handle FROM upmutok_auth.db_cicd_identity"
    # The normal upgrade fixture contains a sentinel. Move it only inside rollback-only
    # transactions so the candidate sees the expected absent namespace.
    move = "ALTER SCHEMA upmutok_auth RENAME TO local_ci_sentinel;"
    layout = query(runner.SESSION + f"BEGIN; {move} {runner.LAYOUT}; ROLLBACK;")
    fingerprint = query(runner.SESSION + f"BEGIN; {move} {runner.FINGERPRINT} "
                        f"SELECT pg_temp.fingerprint({runner.sql_literal(layout)}::jsonb); ROLLBACK;")
    plan = {"local-ci-only": ("local-auth.sql", hashlib.sha256(body).hexdigest(), body)}

    def trial(preparation, checks=""):
        sql = runner.batch_sql(plan, history, layout, fingerprint, "a" * 40, prepare=preparation)
        if not sql.rstrip().endswith("COMMIT;") or sql.count("COMMIT;") != 1:
            raise AssertionError("Unexpected transaction boundary")
        sql = sql.rstrip().removesuffix("COMMIT;").replace("BEGIN;", "BEGIN; " + move, 1)
        return query(sql + checks + "\nROLLBACK;")

    if query(sentinel) != "isolated-identity":
        raise AssertionError("Missing isolated fixture")
    for extra, reason in [
        (b"CREATE SCHEMA upmutok_auth;\n" + prepare, "Unexpected database or authentication contract"),
        (prepare + b"GRANT CREATE ON SCHEMA upmutok_auth TO PUBLIC;", "CREATE privilege was not removed"),
    ]:
        try:
            trial(extra)
        except subprocess.CalledProcessError as exc:
            if reason not in exc.stderr.decode():
                raise RuntimeError(exc.stderr.decode()) from exc
        else:
            raise AssertionError("Unsafe LOCAL preparation was accepted")

    checks = """
    DO $check$
    DECLARE subject uuid;
    BEGIN
        IF has_schema_privilege('rag_db_migrator','upmutok_auth','CREATE')
           OR NOT has_database_privilege('rag_auth',current_database(),'CONNECT')
           OR NOT has_column_privilege('rag_auth','public.user_account','password_hash','SELECT')
           OR has_column_privilege('rag_auth','public.user_account','password_hash','UPDATE')
           OR has_any_column_privilege('rag_auth','public.auth_audit_log','INSERT')
           OR has_function_privilege('rag_auth','upmutok_auth.purge_expired_records()','EXECUTE')
           OR NOT has_function_privilege('rag_batch','upmutok_auth.purge_expired_records()','EXECUTE')
           OR NOT has_function_privilege('rag_auth','upmutok_auth.record_login(uuid,text,text)','EXECUTE')
        THEN RAISE EXCEPTION 'Unsafe LOCAL privilege contract'; END IF;

        SELECT user_id INTO STRICT subject FROM public.user_account WHERE login_id='second';
        INSERT INTO upmutok_auth.session(user_id, token_hash, expires_at)
        VALUES (subject, sha256('ci-session'::bytea), now() + interval '1 hour');
        UPDATE public.user_account SET password_hash='fixture-only' WHERE user_id=subject;
        IF NOT EXISTS (SELECT FROM upmutok_auth.session WHERE user_id=subject AND token_hash IS NULL
                       AND revoked_at IS NOT NULL) THEN
            RAISE EXCEPTION 'Password change left an active session';
        END IF;
    END;
    $check$;
    """
    try:
        trial(prepare, checks)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(exc.stderr.decode()) from exc
    if (query(sentinel) != "isolated-identity" or json.loads(query(runner.HISTORY)) != history
            or query("SELECT has_database_privilege('rag_auth',current_database(),'CONNECT')") != "f"
            or query("SELECT to_regclass('upmutok_auth.session') IS NULL") != "t"):
        raise AssertionError("LOCAL rehearsal changed the original fixture")
    print("PASS: LOCAL temporary CREATE, session revocation, role separation and rollback")


if __name__ == "__main__":
    main(*sys.argv[1:])
