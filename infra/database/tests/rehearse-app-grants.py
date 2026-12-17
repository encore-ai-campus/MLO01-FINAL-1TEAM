"""Rehearse both APP grants as one release before the per-version upgrade tests."""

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

    root = Path(__file__).resolve().parents[1]
    versions = json.loads((root / "releases/rag-v2.4.2.json").read_bytes())
    prepare = (root / "releases/rag-v2.4.2.prepare.sql").read_bytes()
    plan = runner.read_plan({p.name: p.read_bytes() for p in (root / "migrations/v2.1").glob("*.sql")})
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
        SELECT attnum, attacl::text FROM pg_attribute
        WHERE attrelid = 'public.review_task'::regclass ORDER BY attnum;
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

    # The runner checks the exact four review_task UPDATE columns against history.
    try:
        query(trial + """
        DO $check$
        BEGIN
            IF NOT has_table_privilege('rag_app','public.pipeline_job_result','SELECT')
               OR has_any_column_privilege('rag_app','public.pipeline_job_result','INSERT,UPDATE,REFERENCES')
               OR has_table_privilege('rag_app','public.pipeline_job_result','DELETE,TRUNCATE,TRIGGER')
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
