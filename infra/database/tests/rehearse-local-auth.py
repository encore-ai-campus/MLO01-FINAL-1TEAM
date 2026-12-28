"""Verify the LOCAL release inside the disposable DB upgrade fixture."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile

import migrate_v21 as runner


def main(container, db):
    if (not container.startswith("db-cd-fixture-upgrade-") or db != "rag_v21_teamdev"
            or runner.run(runner.DOCKER + ["inspect", "-f", "{{.HostConfig.NetworkMode}}", container]).strip() != b"none"):
        raise RuntimeError("Expected the network-isolated upgrade fixture")

    def query(sql):
        return runner.psql(container, db, sql, stderr=subprocess.PIPE)

    root = Path(__file__).resolve().parents[1]
    versions = json.loads((root / "releases/rag-v2.4.5.json").read_bytes())
    prepare = (root / "releases/rag-v2.4.5.prepare.sql").read_bytes()
    if prepare.splitlines()[:1] != [b"-- db-release: new-local-auth-schema"]:
        raise AssertionError("Missing temporary CREATE contract")
    history = json.loads(query(runner.HISTORY))
    migrations = runner.read_plan({p.name: p.read_bytes() for p in (root / "migrations/v2.1").glob("*.sql")})
    remaining = runner.pending(migrations, history)
    if len(history) != 16 or max(history) != "20261223_02":
        raise AssertionError("Expected the complete rag-v2.4.4 prefix (16 migrations)")
    if versions != ["20261223_04"] or list(remaining)[:1] != versions:
        raise AssertionError("Expected the isolated LOCAL batch immediately after the applied prefix")
    plan = {v: remaining[v] for v in versions}
    sentinel = "SELECT handle FROM upmutok_auth.db_cicd_identity"
    # Move only the test sentinel. An existing auth schema on any real target is a stop condition.
    move = "ALTER SCHEMA upmutok_auth RENAME TO local_ci_sentinel;"
    layout = query(runner.SESSION + f"BEGIN; {move} {runner.LAYOUT}; ROLLBACK;")
    fingerprint = query(runner.SESSION + f"BEGIN; {move} {runner.FINGERPRINT} "
                        f"SELECT pg_temp.fingerprint({runner.sql_literal(layout)}::jsonb); ROLLBACK;")

    def rollback_sql(preparation, before=move):
        sql = runner.batch_sql(plan, history, layout, fingerprint, "a" * 40, prepare=preparation)
        if not sql.rstrip().endswith("COMMIT;") or sql.count("COMMIT;") != 1:
            raise AssertionError("Unexpected transaction boundary")
        return sql.rstrip().removesuffix("COMMIT;").replace("BEGIN;", "BEGIN; " + before, 1)

    def trial(preparation, checks=""):
        return query(rollback_sql(preparation) + checks + "\nROLLBACK;")

    if query(sentinel) != "isolated-identity":
        raise AssertionError("Missing isolated fixture")
    unrelated = b"SELECT 1;"
    for preparation in (b"", unrelated):
        sql = rollback_sql(preparation)
        if any(op + " CREATE ON SCHEMA upmutok_auth" in sql for op in ("GRANT", "REVOKE")):
            raise AssertionError("Non-auth migration would modify authentication grants")
        for grantee in ("rag_db_migrator", "PUBLIC"):
            # Model a privilege that predates even an unrelated preparation.
            prior = move + " CREATE SCHEMA upmutok_auth AUTHORIZATION postgres; "
            prior += f"GRANT CREATE ON SCHEMA upmutok_auth TO {grantee};"
            try:
                query(rollback_sql(preparation, prior) + "\nROLLBACK;")
            except subprocess.CalledProcessError as exc:
                if "Unexpected existing authentication schema or CREATE privilege" not in exc.stderr.decode():
                    raise RuntimeError(exc.stderr.decode()) from exc
            else:
                raise AssertionError("Existing authentication CREATE was not rejected")

    for extra, reason in [
        (b"CREATE SCHEMA upmutok_auth;\n" + prepare, "Unexpected database or authentication contract"),
        (prepare + b"GRANT CREATE ON SCHEMA upmutok_auth TO PUBLIC;", "without CREATE"),
        (prepare + b"GRANT CREATE ON SCHEMA upmutok_auth TO rag_db_migrator;", "without CREATE"),
    ]:
        try:
            trial(extra)
        except subprocess.CalledProcessError as exc:
            if reason not in exc.stderr.decode():
                raise RuntimeError(exc.stderr.decode()) from exc
        else:
            raise AssertionError("Unsafe LOCAL preparation was accepted")

    # Inject each bad grant before the reviewed preparation and verify the entire
    # transaction is rolled back, including namespace, CONNECT and the ledger.
    audit_acl = ("SELECT relacl FROM pg_class WHERE oid='public.auth_audit_log'::regclass; "
                 "SELECT attacl FROM pg_attribute WHERE attrelid='public.auth_audit_log'::regclass "
                 "AND attname='action';")
    for privilege in ("DELETE", "UPDATE (action)", "INSERT (action)", "TRUNCATE", "TRIGGER", "MAINTAIN"):
        grant = f"GRANT {privilege} ON public.auth_audit_log TO rag_auth;"
        before = query(audit_acl)
        try:
            query(rollback_sql(prepare, move + grant) + "ROLLBACK;")
        except subprocess.CalledProcessError as exc:
            if b"Unexpected database or authentication contract" not in exc.stderr:
                raise RuntimeError(exc.stderr.decode()) from exc
        else:
            raise AssertionError(f"LOCAL accepted audit privilege: {privilege}")
        after = query(audit_acl)
        if before != after or json.loads(query(runner.HISTORY)) != history or query(sentinel) != "isolated-identity":
            raise AssertionError("Rejected preparation changed ACLs, history or schema")

    for mutation, reason in (
        ("DELETE FROM db_release.migration_history WHERE version='20261223_02';",
         "missing a prerequisite for 20261223_04"),
        ("UPDATE db_release.migration_history SET filename='unexpected.sql' WHERE version='20261223_04';",
         "Unexpected LOCAL migration filename"),
        ("GRANT DELETE ON public.auth_audit_log TO rag_auth;", "Unexpected LOCAL audit"),
        ("GRANT UPDATE (action) ON public.auth_audit_log TO rag_auth;", "Unexpected LOCAL audit"),
        ("ALTER TABLE public.user_account DISABLE TRIGGER revoke_inactive_session;", "LOCAL session revocation"),
        ("DROP TRIGGER revoke_inactive_session ON public.user_account;", "LOCAL session revocation"),
        ("GRANT EXECUTE ON FUNCTION upmutok_auth.revoke_inactive_session() TO rag_auth;", "LOCAL session revocation"),
        ("CREATE OR REPLACE FUNCTION upmutok_auth.revoke_inactive_session() RETURNS trigger "
         "LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$ "
         "BEGIN RETURN NEW; END $$;", "LOCAL session revocation"),
        ("DROP TRIGGER revoke_inactive_session ON public.user_account; "
         "CREATE TRIGGER revoke_inactive_session AFTER UPDATE OF status ON public.user_account "
         "FOR EACH ROW EXECUTE FUNCTION upmutok_auth.revoke_inactive_session();", "LOCAL session revocation"),
    ):
        try:
            trial(prepare, mutation + runner.VERIFY)
        except subprocess.CalledProcessError as exc:
            if reason not in exc.stderr.decode():
                raise RuntimeError(exc.stderr.decode()) from exc
        else:
            raise AssertionError(f"Catalog drift accepted: {mutation}")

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
        INSERT INTO upmutok_auth.session(user_id, token_hash, expires_at)
        VALUES (subject, sha256('ci-provider'::bytea), now() + interval '1 hour');
        UPDATE public.user_account SET auth_provider='ad' WHERE user_id=subject;
        IF EXISTS (SELECT FROM upmutok_auth.session WHERE user_id=subject
                   AND (token_hash IS NOT NULL OR revoked_at IS NULL)) THEN
            RAISE EXCEPTION 'Provider change left an active session';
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
    # Rehearse the exact bytes on a restored copy before installing in this disposable
    # fixture. Restore the sentinel for the later backup and migration-role tests.
    query(move)
    with tempfile.TemporaryDirectory() as tmp:
        backup = Path(tmp)
        with (backup / "deploy.log").open("wb") as log:
            try:
                layout, fingerprint = runner.offline_restore(
                    container, db, backup, log, plan, history, "a" * 40, prepare=prepare)
            except Exception:
                log.flush()
                for line in (backup / "deploy.log").read_text(errors="replace").splitlines():
                    if line.startswith(("ERROR:", "FATAL:", "DETAIL:", "HINT:")):
                        print(line, file=sys.stderr)
                raise
    try:
        query(runner.batch_sql(plan, history, layout, fingerprint, "a" * 40, prepare=prepare))
        query("""
            BEGIN;
            ALTER TABLE local_ci_sentinel.db_cicd_identity SET SCHEMA upmutok_auth;
            DROP SCHEMA local_ci_sentinel;
            COMMIT;
        """)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(exc.stderr.decode()) from exc
    expected = history | {v: list(row[:2]) for v, row in plan.items()}
    if query(sentinel) != "isolated-identity" or json.loads(query(runner.HISTORY)) != expected:
        raise AssertionError("LOCAL fixture identity or migration history mismatch")
    print("PASS: LOCAL existing CREATE blocked, temporary grant isolated, session revocation, roles and rollback")


if __name__ == "__main__":
    main(*sys.argv[1:])
