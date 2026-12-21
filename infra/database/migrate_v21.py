#!/usr/bin/env python3
"""Apply an append-only v2.1 SQL plan after verifying a restorable backup."""

import argparse
import base64
from contextlib import contextmanager, suppress
from difflib import diff_bytes, unified_diff
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from uuid import uuid4


HERE = Path(__file__).resolve().parent
MIGRATIONS = "infra/database/migrations/v2.1"
NAME = re.compile(r"([0-9]{8}_[0-9]{2})_[a-z0-9_]+\.sql")
IMAGE = "timescale/timescaledb-ha@sha256:c72b4cb8aaa0a52c0870c2b0a48173c595ee9bef0f3d8f92c3f546c69fef3567"
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
VERIFY = (HERE / "migration-verify.sql").read_text(encoding="utf-8")
MAX_SQL_BYTES = 256 * 1024


def run(args, *, input=None, stdin=None, stdout=subprocess.PIPE, stderr=None, timeout=120):
    return subprocess.run(args, input=input, stdin=stdin, stdout=stdout, stderr=stderr,
                          timeout=timeout, check=True).stdout


def sql_literal(value):
    return "'" + value.replace("'", "''") + "'"


def psql(container, database, sql, *, stderr=None):
    return run(DOCKER + ["exec", "-i", "--user", "postgres", container, "psql", "-XwqAt",
                         "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database],
               input=sql.encode("utf-8"), stderr=stderr, timeout=900).decode("utf-8").strip()


def pg_tool(container, tool, *args, **kwargs):
    return run(DOCKER + ["exec", "-i", "--user", "postgres",
                         "-e", "PGOPTIONS=-c TimeZone=UTC -c DateStyle=ISO,YMD",
                         container, tool, "-w",
                         "-U", "postgres", *args], timeout=900, **kwargs)


def read_plan(files):
    plan = {}
    for name, content in sorted(files.items()):
        match = NAME.fullmatch(name)
        if not match or match[1] in plan:
            raise ValueError(f"Invalid or duplicate migration filename: {name}")
        if not content.strip() or len(content) > MAX_SQL_BYTES or b"\x00" in content or b"\r" in content:
            raise ValueError(f"Use a nonempty UTF-8/LF SQL file up to 256 KiB: {name}")
        content.decode("utf-8")
        plan[match[1]] = (name, hashlib.sha256(content).hexdigest(), content)
    return plan


def pending(plan, history):
    if list(history) != list(plan)[:len(history)]:
        raise ValueError("Applied migrations must be an exact prefix of the release plan")
    for version, record in history.items():
        if list(plan[version][:2]) != record:
            raise ValueError(f"Applied migration changed: {version}")
    return {version: record for version, record in plan.items() if version not in history}


def git_plan(repository, commit):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Expected a full git commit SHA")
    git = ["git", "-C", str(repository)]
    listing = run(git + ["ls-tree", "-z", commit, f"{MIGRATIONS}/"])
    files = {}
    for entry in listing.split(b"\x00")[:-1]:
        metadata, path = entry.decode("utf-8").split("\t", 1)
        mode, kind, oid = metadata.split()
        if mode != "100644" or kind != "blob":
            raise ValueError(f"Migration must be a regular non-executable SQL file: {path}")
        files[path.removeprefix(MIGRATIONS + "/")] = run(git + ["cat-file", "blob", oid])
    return read_plan(files)


HISTORY = """
SELECT to_regclass('db_release.migration_history') IS NOT NULL AS has_history \\gset
\\if :has_history
SELECT coalesce(json_object_agg(version, json_build_array(filename, checksum) ORDER BY version), '{}')
  FROM db_release.migration_history;
\\else
SELECT '{}';
\\endif
"""

TARGET_IDENTITY = """
SELECT json_build_object('database', current_database(), 'oid', d.oid::bigint,
                         'system_identifier', s.system_identifier::text)
  FROM pg_database d CROSS JOIN pg_control_system() s
 WHERE d.datname = current_database() AND NOT pg_is_in_recovery();
"""


def verify_identity(container, database, expected):
    observed = psql(container, database, "BEGIN READ ONLY;\n" + TARGET_IDENTITY + "COMMIT;")
    if not observed or json.loads(observed) != expected:
        raise RuntimeError("Database identity does not match the enrolled target")

# The same function inspects an isolated restore and the equivalent live rows.
# Projections stay fixed when additive migrations introduce columns.
FINGERPRINT = """
CREATE OR REPLACE FUNCTION pg_temp.fingerprint(layout jsonb) RETURNS jsonb
LANGUAGE plpgsql SET search_path = pg_catalog AS $body$
DECLARE
    item record;
    value text;
    result jsonb := '{}'::jsonb;
BEGIN
    FOR item IN SELECT * FROM jsonb_each_text(layout) ORDER BY key LOOP
        EXECUTE format(
            'SELECT md5(coalesce(string_agg(hash, %L ORDER BY hash), %L)) '
            'FROM (SELECT md5(to_jsonb(row_data)::text) AS hash '
            'FROM (SELECT %s FROM %s) row_data) rows',
            '', '', item.value, item.key) INTO value;
        result := result || jsonb_build_object(item.key, value);
    END LOOP;
    RETURN result;
END;
$body$;
"""

LAYOUT = """
SELECT coalesce(jsonb_object_agg(relation, columns), '{}')
FROM (
    SELECT format('%I.%I', n.nspname, c.relname) AS relation,
           string_agg(quote_ident(a.attname), ',' ORDER BY a.attnum) AS columns
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    JOIN pg_attribute a ON a.attrelid = c.oid
    WHERE n.nspname IN ('public','upmutok_auth') AND c.relkind IN ('r','p')
      AND NOT c.relispartition AND a.attnum > 0 AND NOT a.attisdropped
      AND NOT EXISTS (
        SELECT FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
          AND d.objid = c.oid AND d.deptype = 'e'
      )
    GROUP BY n.nspname, c.relname
) app_tables
"""

SESSION = """
SET timezone = 'UTC';
SET datestyle = 'ISO, YMD';
SET intervalstyle = 'postgres';
SET bytea_output = 'hex';
SET extra_float_digits = 3;
SET search_path = pg_catalog, public;
"""


VARCHAR_LITERAL = rb"'(?:[^']|'')*'::character varying"
VARCHAR_ANY = re.compile(rb"ANY \(\(ARRAY\[(" + VARCHAR_LITERAL +
                         rb"(?:, " + VARCHAR_LITERAL + rb")*)\]\)::text\[\]\)")


def schema_dump(container, database):
    dump = pg_tool(container, "pg_dump", "--schema-only", "--create", database)

    def normalize_any(match):
        # PG 17 can deparse the same constant array cast element-by-element
        # after a restore. Keep every value and cast in the comparison.
        elements = re.findall(VARCHAR_LITERAL, match[1])
        return b"ANY (ARRAY[" + b", ".join(b"(" + element + b")::text" for element in elements) + b"])"

    return [VARCHAR_ANY.sub(normalize_any, line) for line in dump.splitlines(keepends=True)
            if not line.startswith((b"\\restrict ", b"\\unrestrict "))]


@contextmanager
def measure(log, stage):
    """Record durations locally. A logging error must never change recovery behavior."""
    start = time.monotonic_ns()
    result = "failed"
    try:
        yield
        result = "ok"
    finally:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        with suppress(OSError, ValueError):
            log.write(f"DB_TIMING stage={stage} elapsed_ms={elapsed} result={result}\n".encode("ascii"))


def wait_for_restore(scratch, log):
    # Only the final PostgreSQL process accepts TCP. Probe more often during
    # normal startup, then back off without extending the readiness deadline.
    deadline = time.monotonic() + 90
    delay = 0.25
    while (remaining := deadline - time.monotonic()) > 0:
        ready = subprocess.run(DOCKER + ["exec", scratch, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                               stdout=log, stderr=log, timeout=min(5, remaining))
        if ready.returncode == 0:
            return
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
        delay = min(2, delay + 0.25)
    raise RuntimeError("Isolated restore container was not ready")


def offline_restore(container, database, backup, log, changes, history, sha, *, prepare=b""):
    archive = backup / "before.dump"
    with measure(log, "backup"):
        with archive.open("wb") as stream:
            pg_tool(container, "pg_dump", "-Fc", database, stdout=stream, stderr=log)
        with archive.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            os.fsync(stream.fileno())
        (backup / "before.dump.sha256").write_text(f"{checksum}  before.dump\n", encoding="ascii")
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise RuntimeError("Backup checksum verification failed")
            stream.seek(0)
            pg_tool(container, "pg_restore", "--list", stdin=stream, stdout=log, stderr=log)
    role_sql = psql(container, database, """
        SELECT format('CREATE ROLE %I %s;', rolname, CASE WHEN rolcanlogin THEN 'LOGIN' ELSE 'NOLOGIN' END)
        FROM pg_roles WHERE oid >= 16384 AND rolname <> 'postgres' ORDER BY rolname;
    """, stderr=log)
    scratch = "db-cd-restore-" + uuid4().hex
    run(DOCKER + ["run", "--pull=never", "--detach", "--network=none", "--shm-size=512m",
                  "--name", scratch, "-e", "POSTGRES_PASSWORD=" + uuid4().hex,
                  IMAGE, "-c", "shared_preload_libraries=timescaledb,pg_textsearch"], stderr=log)
    try:
        with measure(log, "restore_ready"):
            wait_for_restore(scratch, log)
        with measure(log, "restore_verify"):
            psql(scratch, "postgres", role_sql, stderr=log)
            with archive.open("rb") as stream:
                pg_tool(scratch, "pg_restore", "--create", "--exit-on-error", "-d", "postgres",
                        stdin=stream, stdout=log, stderr=log)
            source_schema = schema_dump(container, database)
            restored_schema = schema_dump(scratch, database)
            if source_schema != restored_schema:
                log.writelines(diff_bytes(unified_diff, source_schema, restored_schema,
                                          fromfile=b"source schema", tofile=b"restored schema"))
                raise RuntimeError("Restored schema, ownership or database/object ACL differs")
            psql(scratch, database, SESSION + VERIFY, stderr=log)
            layout = psql(scratch, database, LAYOUT, stderr=log)
            fingerprint = psql(scratch, database, SESSION + FINGERPRINT +
                               f"SELECT pg_temp.fingerprint({sql_literal(layout)}::jsonb);", stderr=log)
        with measure(log, "rehearse_sql"):
            psql(scratch, database, batch_sql(changes, history, layout, fingerprint, sha, prepare=prepare),
                 stderr=log)
        return layout, fingerprint
    finally:
        run(DOCKER + ["rm", "-fv", scratch], stdout=log, stderr=log)


def batch_sql(plan, history, layout, fingerprint, sha, identity=None, *, prepare=b""):
    layout_arg = sql_literal(layout) + "::jsonb"
    expected_rows = sql_literal(fingerprint) + "::jsonb"
    expected_history = sql_literal(json.dumps(history)) + "::jsonb"
    payloads = []
    history_rows = []
    for version, (name, digest, content) in plan.items():
        payloads.append(sql_literal(base64.b64encode(content).decode("ascii")))
        values = ", ".join(map(sql_literal, (version, name, digest, sha)))
        history_rows.append(f"({values})")
    identity_guard = ""
    if identity is not None:
        expected = sql_literal(json.dumps(identity))
        identity_guard = f"""
DO $identity$
BEGIN
    IF ({TARGET_IDENTITY.strip().removesuffix(';')})::jsonb IS DISTINCT FROM {expected}::jsonb THEN
        RAISE EXCEPTION 'Database identity changed before deployment';
    END IF;
END;
$identity$;
"""
    # Only a reviewed preparation that explicitly creates a new auth namespace
    # can opt in. The outer role issues and revokes the grant as a pair.
    local_auth = prepare.splitlines()[:1] == [b"-- db-release: new-local-auth-schema"]
    preparation = ""
    grant = revoke = ""
    if local_auth:
        grant = """
DO $auth_grant$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_namespace WHERE nspname='upmutok_auth'
                   AND nspowner='postgres'::regrole
                   AND NOT has_schema_privilege('rag_db_migrator',oid,'CREATE')) THEN
        RAISE EXCEPTION 'Expected a new authentication schema without CREATE';
    END IF;
    GRANT CREATE ON SCHEMA upmutok_auth TO rag_db_migrator;
END;
$auth_grant$;
"""
        revoke = "REVOKE CREATE ON SCHEMA upmutok_auth FROM rag_db_migrator;"
    if prepare:
        payload = sql_literal(base64.b64encode(prepare).decode("ascii"))
        preparation = f"DO $prepare$ BEGIN EXECUTE convert_from(decode({payload}, 'base64'), 'UTF8'); END; $prepare$;"
    return SESSION + f"""
BEGIN;
{identity_guard}
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '180s';
DO $lock$
DECLARE table_name text;
BEGIN
    IF NOT pg_try_advisory_xact_lock(1990875, 21) THEN
        RAISE EXCEPTION 'Another database deployment holds the lock';
    END IF;
    FOR table_name IN SELECT jsonb_object_keys({layout_arg}) ORDER BY 1 LOOP
        EXECUTE format('LOCK TABLE %s IN SHARE MODE', table_name);
    END LOOP;
END;
$lock$;
{FINGERPRINT}
DO $before$
BEGIN
    IF ({LAYOUT}) IS DISTINCT FROM {layout_arg} OR
       pg_temp.fingerprint({layout_arg}) IS DISTINCT FROM {expected_rows} THEN
        RAISE EXCEPTION 'Live data changed since the verified backup; retry with a fresh snapshot';
    END IF;
END;
$before$;
CREATE SCHEMA IF NOT EXISTS db_release AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA db_release FROM PUBLIC;
CREATE TABLE IF NOT EXISTS db_release.migration_history (
    version text PRIMARY KEY,
    filename text NOT NULL UNIQUE,
    checksum text NOT NULL CHECK (checksum ~ '^[0-9a-f]{{64}}$'),
    commit_sha text NOT NULL CHECK (commit_sha ~ '^[0-9a-f]{{40}}$'),
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE db_release.migration_history ADD COLUMN IF NOT EXISTS duration_ms bigint CHECK (duration_ms >= 0);
ALTER TABLE db_release.migration_history ADD COLUMN IF NOT EXISTS result text NOT NULL DEFAULT 'success' CHECK (result = 'success');
DO $history$
BEGIN
    IF (SELECT nspowner FROM pg_namespace WHERE nspname='db_release') <> 'postgres'::regrole
       OR (SELECT relowner FROM pg_class WHERE oid='db_release.migration_history'::regclass) <> 'postgres'::regrole
       OR has_schema_privilege('rag_db_migrator','db_release','USAGE,CREATE') THEN
        RAISE EXCEPTION 'Migration history must stay under the administrator role';
    END IF;
    IF (SELECT coalesce(jsonb_object_agg(version, jsonb_build_array(filename, checksum)), '{{}}')
        FROM db_release.migration_history) IS DISTINCT FROM {expected_history} THEN
        RAISE EXCEPTION 'Migration history changed concurrently';
    END IF;
    IF EXISTS (SELECT FROM pg_namespace WHERE nspname='upmutok_auth'
               AND ({local_auth} OR has_schema_privilege('rag_db_migrator',oid,'CREATE'))) THEN
        RAISE EXCEPTION 'Unexpected existing authentication schema or CREATE privilege';
    END IF;
END;
$history$;
{preparation}
{grant}
CREATE FUNCTION pg_temp.run_migrations(payloads text[]) RETURNS bigint[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $migration$
DECLARE
    payload text;
    started timestamptz;
    elapsed bigint[] := ARRAY[]::bigint[];
BEGIN
    FOREACH payload IN ARRAY payloads LOOP
        started := clock_timestamp();
        EXECUTE convert_from(decode(payload, 'base64'), 'UTF8');
        elapsed := array_append(elapsed, (extract(epoch FROM clock_timestamp() - started) * 1000)::bigint);
    END LOOP;
    RETURN elapsed;
END;
$migration$;
ALTER FUNCTION pg_temp.run_migrations(text[]) OWNER TO rag_db_migrator;
REVOKE ALL ON FUNCTION pg_temp.run_migrations(text[]) FROM PUBLIC;
WITH timing AS MATERIALIZED (
    SELECT pg_temp.run_migrations(ARRAY[{", ".join(payloads)}]::text[]) AS elapsed
), release AS (
    SELECT *, row_number() OVER (ORDER BY version) AS ordinal
    FROM (VALUES {", ".join(history_rows)}) AS items(version, filename, checksum, commit_sha)
)
INSERT INTO db_release.migration_history(version, filename, checksum, commit_sha, duration_ms)
SELECT version, filename, checksum, commit_sha, elapsed[ordinal::integer] FROM release CROSS JOIN timing;
DROP FUNCTION pg_temp.run_migrations(text[]);
{revoke}
DO $auth_cleanup$
BEGIN
    IF EXISTS (SELECT FROM pg_namespace WHERE nspname='upmutok_auth'
               AND has_schema_privilege('rag_db_migrator',oid,'CREATE')) THEN
        RAISE EXCEPTION 'Unexpected remaining CREATE on authentication schema';
    END IF;
END;
$auth_cleanup$;
SET CONSTRAINTS ALL IMMEDIATE;
{VERIFY}
DO $after$
BEGIN
    IF pg_temp.fingerprint({layout_arg}) IS DISTINCT FROM {expected_rows} THEN
        RAISE EXCEPTION 'Migration modified or removed existing application data';
    END IF;
END;
$after$;
COMMIT;
"""


def apply(container, database, state, plan, sha, *, service_checks=None, identity=None, reviewed_release=None):
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or database != "rag_v21_teamdev":
        raise ValueError("Use the v2.1 team development database and a full release SHA")
    state.mkdir(mode=0o700, exist_ok=True)
    if state.stat().st_uid != os.geteuid() or state.stat().st_mode & 0o077:
        raise ValueError("Deployment state must be private and owned by the deploying user")
    os.umask(0o077)
    with (state / "deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if identity is not None:
            verify_identity(container, database, identity)
        marker = state / "recovery-required"
        if marker.exists():
            raise RuntimeError("Previous attempt requires administrator review; see recovery-required")
        history = json.loads(psql(container, database, HISTORY))
        changes = pending(plan, history)
        if not changes:
            print("No pending migrations")
            return
        prepare = b""
        if reviewed_release is not None:
            if service_checks is None or identity is None:
                raise ValueError("Release held: enrolled target and reviewed service checks are required")
            reviewed_release.verify_history(history)
            reviewed_release.verify_plan(database, sha, changes)
            reviewed_release.check_approval()
            prepare = reviewed_release.prepare
        elif service_checks is not None:
            from release_policy import verify_release
            verify_release(changes)
        image_id = run(DOCKER + ["inspect", "-f", "{{.Image}}", container]).decode().strip()
        reviewed_id = run(DOCKER + ["image", "inspect", "-f", "{{.Id}}", IMAGE]).decode().strip()
        if image_id != reviewed_id:
            raise RuntimeError("Running container does not match the reviewed image")
        backup = Path(tempfile.mkdtemp(prefix="backup-", dir=state))
        print(f"Release {sha}; private backup and logs: {backup}", flush=True)
        with (backup / "deploy.log").open("ab", buffering=0) as log:
            psql(container, database, SESSION + VERIFY + """
                DO $gate$
                BEGIN
                    IF EXISTS (SELECT FROM pg_extension WHERE extname = 'timescaledb')
                       OR NOT EXISTS (
                           SELECT FROM pg_roles WHERE rolname = 'rag_db_migrator' AND
                           NOT (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
                       )
                       OR EXISTS (SELECT FROM pg_auth_members
                                  WHERE member = 'rag_db_migrator'::regrole OR roleid = 'rag_db_migrator'::regrole)
                       OR has_schema_privilege('rag_db_migrator','public','CREATE') IS NOT TRUE
                       OR EXISTS (SELECT FROM pg_namespace
                                  WHERE nspname = 'upmutok_auth' AND
                                        has_schema_privilege('rag_db_migrator', oid, 'CREATE')) THEN
                        RAISE EXCEPTION 'Unapproved Timescale extension or unsafe migration role';
                    END IF;
                END;
                $gate$;
            """, stderr=log)
            def check(mode):
                if service_checks is not None:
                    with measure(log, "service_" + mode):
                        if callable(service_checks):
                            service_checks(mode)
                        else:
                            run([str(service_checks), mode, database, sha], stdout=log, stderr=log)

            check("preflight")
            try:
                check("pause")
                if reviewed_release is not None:
                    psql(container, database, (HERE / "v23-cutover-readiness.sql").read_text(encoding="utf-8"),
                         stderr=log)
                batch_options = {"prepare": prepare} if prepare else {}
                layout, fingerprint = offline_restore(container, database, backup, log, changes, history, sha,
                                                      **batch_options)
                if reviewed_release is not None:
                    reviewed_release.reserve()
                apply_batch(container, database, state, plan, changes, history, layout, fingerprint, sha,
                            backup, marker, log, check, identity, **batch_options)
            except Exception:
                if not marker.exists():
                    check("resume")
                raise
        print(f"Applied and verified {len(changes)} migration(s)")


def apply_batch(container, database, state, plan, changes, history, layout, fingerprint, sha, backup, marker, log,
                check, identity, *, prepare=b""):
    # A disconnect during COMMIT can be ambiguous. Leave a durable marker
    # until fresh DB and service checks verify the release.
    with marker.open("x") as handle:
        handle.write(f"{sha}\n{backup}\n")
        handle.flush()
        os.fsync(handle.fileno())
    state_fd = os.open(state, os.O_DIRECTORY)
    try:
        os.fsync(state_fd)
        with measure(log, "apply_sql"):
            psql(container, database, batch_sql(changes, history, layout, fingerprint, sha, identity, prepare=prepare),
                 stderr=log)
        with measure(log, "post_commit"):
            if identity is not None:
                verify_identity(container, database, identity)
            applied = json.loads(psql(container, database, SESSION + "BEGIN READ ONLY;\n" +
                                       VERIFY + HISTORY + "COMMIT;\n", stderr=log))
            if pending(plan, applied):
                raise RuntimeError("Post-commit migration history is incomplete")
        check("verify")
        check("resume")
        marker.unlink()
        os.fsync(state_fd)
    finally:
        os.close(state_fd)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--container", required=True)
    args = parser.parse_args()
    plan = read_plan({file.name: file.read_bytes() for file in args.fixture.iterdir()})
    apply(args.container, "rag_v21_teamdev", args.state, plan, "0" * 40)


if __name__ == "__main__":
    main()
