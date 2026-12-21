"""Rehearse both APP grants as one release before the per-version upgrade tests."""

import json
from pathlib import Path
import subprocess
import sys

import migrate_v21 as runner


RESULT = "public.pipeline_job_result"
DENIED = b"Expected rag_app read-only access to public.pipeline_job_result"


def expect_denied(action):
    try:
        action()
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 3 or DENIED not in exc.stderr:
            raise RuntimeError(exc.stderr.decode()) from exc
    else:
        raise AssertionError("Unsafe pipeline_job_result privileges accepted")


def receipts(container, db, query, plan, versions):
    import runpy
    import tempfile
    from functools import partial
    from unittest.mock import Mock, patch

    import db_receipt
    from infra.release.contract import Manifest, Migrations, Receipt, Target
    from infra.release.db01 import entries, now

    register = runpy.run_path(str(runner.HERE / "register-db-receipt.py"))["register_verified_receipt"]
    sha = query("SELECT commit_sha FROM db_release.migration_history WHERE version='20261209_02'")
    target = Target("DB01", Migrations(entries({v: plan[v] for v in versions})), frozenset({"rag-v2.4.2"}), ())
    manifest = Manifest(2, "b" * 64, "c" * 64, sha, "high", (target,))
    journal = Mock()
    journal.state.return_value = "VERIFYING"

    # Exercise the real psql queries and post-signature gate. Only capture stderr
    # for expected database errors, never invoke a signer or the DB01 journal.
    with tempfile.TemporaryDirectory() as tmp, patch.object(
        db_receipt, "psql", partial(runner.psql, stderr=subprocess.PIPE)
    ):
        state = Path(tmp)

        def observe():
            return json.loads(db_receipt.observed_receipt(container, db, manifest, journal, state))

        observed = observe()
        if observed["status"] != "DEPLOYED":
            raise AssertionError("Expected a successful fixture observation")
        receipt = Receipt("DB01", manifest.digest, manifest.sequence, target.artifact_key,
                          target.provides, observed["status"], now())

        def finish():
            register(container, db, manifest, receipt, journal, state)

        for change, undo in (("REVOKE SELECT ON", "GRANT SELECT ON"),
                             ("GRANT UPDATE (outcome) ON", "REVOKE UPDATE (outcome) ON"),
                             ("GRANT INSERT ON", "REVOKE INSERT ON")):
            def alter(statement):
                direction = "TO" if statement.startswith("GRANT") else "FROM"
                query(f"{statement} {RESULT} {direction} rag_app;")

            alter(change)
            try:
                expect_denied(observe)
                expect_denied(finish)
                journal.finish.assert_not_called()
            finally:
                alter(undo)
            print(f"PASS: observation and registration rejected {change} {RESULT}")
        observe()
        finish()
        journal.finish.assert_called_once_with(manifest, receipt)
        print("PASS: valid DEPLOYED observation and post-signature registration gate")


def main(container, db, mode=None):
    if (not container.startswith("db-cd-fixture-upgrade-") or db != "rag_v21_teamdev"
            or runner.run(runner.DOCKER + ["inspect", "-f", "{{.HostConfig.NetworkMode}}", container]).strip() != b"none"):
        raise RuntimeError("Expected the network-isolated upgrade fixture")

    def query(sql):
        return runner.psql(container, db, sql, stderr=subprocess.PIPE)

    root = Path(__file__).resolve().parents[1]
    versions = json.loads((root / "releases/rag-v2.4.2.json").read_bytes())
    prepare = (root / "releases/rag-v2.4.2.prepare.sql").read_bytes()
    plan = runner.read_plan({p.name: p.read_bytes() for p in (root / "migrations/v2.1").glob("*.sql")})
    if mode == "--receipts":
        return receipts(container, db, query, plan, versions)
    if mode is not None:
        raise ValueError("Unexpected fixture mode")
    history = json.loads(query(runner.HISTORY))
    remaining = runner.pending(plan, history)
    if versions != ["20261209_01", "20261209_02"] or list(remaining)[:2] != versions:
        raise AssertionError("APP grants must be the next two migrations")
    layout = query(runner.LAYOUT)
    fingerprint = query(runner.SESSION + runner.FINGERPRINT +
                        f"SELECT pg_temp.fingerprint({runner.sql_literal(layout)}::jsonb);")
    batch = {v: remaining[v] for v in versions}
    sql = runner.batch_sql(batch, history, layout, fingerprint, "a" * 40, prepare=prepare)
    if not sql.rstrip().endswith("COMMIT;") or sql.count("COMMIT;") != 1:
        raise AssertionError("Unexpected transaction boundary")
    trial = sql.rstrip().removesuffix("COMMIT;")
    state = """
        SELECT relowner, relacl::text FROM pg_class
        WHERE oid IN ('public.review_task'::regclass, 'public.pipeline_job_result'::regclass)
        ORDER BY oid;
        SELECT attrelid, attnum, attacl::text FROM pg_attribute
        WHERE attrelid IN ('public.review_task'::regclass, 'public.pipeline_job_result'::regclass)
        ORDER BY attrelid, attnum;
        SELECT * FROM db_release.migration_history ORDER BY version;
    """
    before = query(state)
    for table in ("review_task", "pipeline_job_result"):
        drift = f"ALTER TABLE public.{table} OWNER TO rag_admin;"
        try:
            query(trial.replace("BEGIN;", "BEGIN; " + drift, 1) + "\nROLLBACK;")
        except subprocess.CalledProcessError as exc:
            if b"Unexpected DB01 grant batch target or table owner" not in exc.stderr:
                raise RuntimeError(exc.stderr.decode()) from exc
        else:
            raise AssertionError(f"Unexpected {table} owner accepted")

    # Commit the faulty grants first. The actual batch must abort before COMMIT
    # and leave even the original bad ACL intact, including column grants.
    for privilege in ("UPDATE (outcome)", "UPDATE"):
        query(f"GRANT {privilege} ON {RESULT} TO rag_app;")
        try:
            query(runner.VERIFY)  # No restore-results contract on v2.4.1.
            original = query(state)
            expect_denied(lambda: query(sql))
            if original == before or query(state) != original:
                raise AssertionError("Rollback changed owners, table/column ACLs or history")
        finally:
            query(f"REVOKE {privilege} ON {RESULT} FROM rag_app;")
        print(f"PASS: pre-existing {privilege} rejected, both migrations rolled back")

    for privilege in ("INSERT", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN",
                      "INSERT (outcome)", "REFERENCES (outcome)", "SELECT", "SELECT (outcome)"):
        option = " WITH GRANT OPTION" if privilege.startswith("SELECT") else ""
        drift = f"GRANT {privilege} ON {RESULT} TO rag_app{option};"
        expect_denied(lambda: query(trial.replace("BEGIN;", "BEGIN; " + drift, 1) + "\nROLLBACK;"))
        print(f"PASS: rejected {privilege}{option}")
    drift = f"""CREATE ROLE fixture_result_writer NOLOGIN;
        GRANT UPDATE (outcome) ON {RESULT} TO fixture_result_writer;
        GRANT fixture_result_writer TO rag_app WITH INHERIT TRUE;"""
    expect_denied(lambda: query(trial.replace("BEGIN;", "BEGIN; " + drift, 1) + "\nROLLBACK;"))
    print("PASS: inherited column UPDATE rejected")

    # The runner checks the exact four review_task UPDATE columns against history.
    try:
        query(trial + """
        DO $check$
        BEGIN
            IF NOT has_table_privilege('rag_app','public.pipeline_job_result','SELECT')
               OR has_any_column_privilege('rag_app','public.pipeline_job_result','INSERT,UPDATE,REFERENCES')
               OR has_table_privilege('rag_app','public.pipeline_job_result','DELETE,TRUNCATE,TRIGGER')
               OR NOT has_table_privilege('rag_pipeline','public.pipeline_job_result','SELECT')
               OR NOT has_table_privilege('rag_pipeline','public.pipeline_job_result','INSERT')
               OR NOT has_table_privilege('rag_batch','public.pipeline_job_result','SELECT')
               OR (SELECT count(*) FROM db_release.migration_history
                   WHERE version IN ('20261209_01','20261209_02') AND result='success') <> 2
            THEN RAISE EXCEPTION 'Unexpected APP grants or history'; END IF;
        END;
        $check$;
        ROLLBACK;
        """)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(exc.stderr.decode()) from exc
    if query(state) != before or json.loads(query(runner.HISTORY)) != history:
        raise AssertionError("Grant batch changed fixture ownership, grants or history")
    print("PASS: APP grant batch, owner rejection and rollback")


if __name__ == "__main__":
    main(*sys.argv[1:])
