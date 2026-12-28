"""Roll back the complete A and B transactions against disposable CI fixtures."""
import json
from pathlib import Path
import subprocess
import sys

import migrate_v21 as runner


BATCHES = {
    "rag-v2.4.3": (9, ["20261209_03", "20261210_01", "20261220_01"]),
    "rag-v2.4.4": (12, ["20261220_02", "20261221_01", "20261223_01", "20261223_02"]),
}

# PostgreSQL also transfers dependent indexes, toast and the table row type.
# Compare independent objects and the grantees of service privileges separately.
SNAPSHOT = """
SELECT jsonb_build_array(
  (SELECT jsonb_object_agg(oid,jsonb_build_array(conname,pg_get_constraintdef(oid),convalidated))
   FROM pg_constraint
   WHERE conrelid='public.department'::regclass OR confrelid='public.department'::regclass),
  (SELECT jsonb_object_agg(oid,relowner) FROM pg_class
    WHERE relnamespace='public'::regnamespace AND relkind IN ('r','v','p','S','m','f')
      AND oid <> 'public.department'::regclass),
  (SELECT jsonb_object_agg(oid,proowner) FROM pg_proc WHERE pronamespace='public'::regnamespace),
  (SELECT jsonb_agg(jsonb_build_array(grantee,privilege_type,is_grantable)
                 ORDER BY grantee,privilege_type,is_grantable)
   FROM pg_class c, LATERAL aclexplode(coalesce(relacl,acldefault('r',relowner)))
   WHERE c.oid='public.department'::regclass AND grantee<>relowner),
  (SELECT jsonb_agg(jsonb_build_array(attnum,grantee,privilege_type,is_grantable)
                 ORDER BY attnum,grantee,privilege_type,is_grantable)
   FROM pg_attribute a, LATERAL aclexplode(a.attacl)
   WHERE a.attrelid='public.department'::regclass),
  (SELECT jsonb_agg(to_jsonb(d) ORDER BY dept_code) FROM public.department d))
"""
OWNER = "SELECT relowner::regrole::text FROM pg_class WHERE oid='public.department'::regclass;"


def check(container, db, contract):
    if not container.startswith("db-cd-fixture-") or db != "rag_v21_teamdev":
        raise ValueError("Only the isolated CI fixture is supported")

    def query(sql):
        return runner.psql(container, db, sql, stderr=subprocess.PIPE)

    root = Path(__file__).resolve().parents[1]
    count, ids = BATCHES[contract]
    versions = json.loads((root / "releases" / (contract + ".json")).read_bytes())
    plan = runner.read_plan({p.name: p.read_bytes() for p in (root / "migrations/v2.1").glob("*.sql")})
    history = json.loads(query(runner.HISTORY))
    remaining = runner.pending(plan, history)
    if len(history) != count or versions != ids or list(remaining)[:len(ids)] != ids:
        raise ValueError("Wrong release prefix or batch")
    path = root / "releases" / (contract + ".prepare.sql")
    prepare = path.read_bytes() if count == 9 else b""
    if count == 12 and path.exists():
        raise ValueError("B must not change ownership in preparation")
    owner = query(OWNER).strip()
    snapshot = query(SNAPSHOT)
    if count == 9:
        if owner != "postgres":
            raise AssertionError("A needs the original department owner fixture")
        pre = runner.SESSION + "BEGIN;\n" + runner.FINGERPRINT
        for before, after, reason in (
            ("ALTER TABLE public.department OWNER TO rag_admin;", "",
             b"Unexpected migration target or prerequisite owner"),
            ("CREATE SEQUENCE public.guard_seq OWNED BY public.department.dept_code;", "",
             b"Unexpected sequence dependency on department"),
            ("ALTER TABLE public.department ADD COLUMN guard_id bigint GENERATED ALWAYS AS IDENTITY;", "",
             b"Unexpected sequence dependency on department"),
            ("", "DO $$ BEGIN RAISE EXCEPTION 'abort after ownership'; END; $$;",
             b"abort after ownership"),
        ):
            try:
                query(pre + before + "\n" + prepare.decode() + "\n" + after + "\nROLLBACK;")
            except subprocess.CalledProcessError as exc:
                if reason not in exc.stderr:
                    raise
            else:
                raise AssertionError(f"Expected preparation to abort: {reason!r}")
            if (query(OWNER).strip() != owner or query(SNAPSHOT) != snapshot
                    or json.loads(query(runner.HISTORY)) != history):
                raise AssertionError("Preparation abort changed owner, snapshot or history")
        staged = query(pre + prepare.decode() + "\n" + OWNER + SNAPSHOT + "; ROLLBACK;").splitlines()
        if staged != ["rag_db_migrator", snapshot.strip()]:
            raise AssertionError("Preparation changed unrelated owners, ACLs, constraints or rows")
    layout = query(runner.LAYOUT)
    fp = query(runner.SESSION + runner.FINGERPRINT +
               f"SELECT pg_temp.fingerprint({runner.sql_literal(layout)}::jsonb);")
    batch = runner.batch_sql({key: remaining[key] for key in ids}, history, layout, fp,
                             "b" * 40, prepare=prepare)
    if batch.count("COMMIT;") != 1 or not batch.rstrip().endswith("COMMIT;"):
        raise ValueError("Unexpected transaction boundary")
    trial = batch.rstrip().removesuffix("COMMIT;")
    query(trial + "\n" + runner.VERIFY + f"""
    DO $check$
    BEGIN
        IF (SELECT count(*) FROM db_release.migration_history WHERE result='success') <> {count + len(ids)}
           OR ({OWNER.rstrip(';')}) <> 'rag_db_migrator' THEN
            RAISE EXCEPTION 'Batch history or owner mismatch';
        END IF;
    END;
    $check$;
    ROLLBACK;
    """)
    if query(OWNER).strip() != owner or query(SNAPSHOT) != snapshot or json.loads(query(runner.HISTORY)) != history:
        raise AssertionError("Trial leaked a migration, owner, ACL or data change")
    print("PASS", contract, "batch and rollback", count, "->", count + len(ids), "->", count)


if __name__ == "__main__":
    check(*sys.argv[1:])
