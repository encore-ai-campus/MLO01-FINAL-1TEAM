#!/usr/bin/python3
"""DB-only maintenance hook for the enrolled, unused team development target."""

import json
import os
import re
from pathlib import Path
import socket
import stat
import subprocess
import sys

ROOT = Path("/opt/database/db-cd")
DATABASE = "rag_v21_teamdev"
CONTAINER = "rag-postgres"
V22_SHA = "3acd54b4bfba5589b1424334df614d39145fe493"
SHA = sys.argv[3] if len(sys.argv) == 4 else ""
if not re.fullmatch(r"[a-f0-9]{40}", SHA):
    raise SystemExit("Expected the approved v2.3 source SHA")
CHECKSUM = "e21a89ed3ac5b783b8635fe69b75f8c927a569e934dca573e2adc9a06f4dc570"
RELEASE = ROOT / "releases" / SHA
STATE = ROOT / "state"
FENCE = STATE / "v23-service-fence.json"
sys.path.insert(0, str(RELEASE / "bin"))


def private_json(path):
    file = path.lstat()
    if not stat.S_ISREG(file.st_mode) or file.st_uid != 0 or file.st_mode & 0o077:
        raise RuntimeError(f"Untrusted state file {path.name}")
    return json.loads(path.read_bytes())


def query(sql):
    from migrate_v21 import psql

    return psql(CONTAINER, DATABASE, sql)


def current_boundary():
    return json.loads(query("""
        BEGIN READ ONLY;
        SELECT json_build_object('limit', datconnlimit, 'other_clients', (
            SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
            AND pid <> pg_backend_pid() AND backend_type = 'client backend'))
        FROM pg_database WHERE datname = current_database() AND datallowconn;
        ROLLBACK;
    """))


def require_idle(limit):
    if current_boundary() != {"limit": limit, "other_clients": 0}:
        raise RuntimeError("Unsafe database connection boundary or concurrent clients")


def set_limit(limit):
    if limit not in (-1, 0):
        raise RuntimeError("Unexpected maintenance limit")
    query(f"ALTER DATABASE rag_v21_teamdev CONNECTION LIMIT {limit};")


def verified_catalog():
    from migrate_v21 import VERIFY

    result = json.loads(query("BEGIN READ ONLY;\n" + VERIFY + """
        SELECT json_build_object(
            'ledger', (SELECT json_agg(json_build_array(version, filename, checksum, commit_sha) ORDER BY version)
                FROM db_release.migration_history),
            'active_departments', (SELECT count(*) FROM public.department WHERE is_active),
            'warnings', EXISTS(
                SELECT FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
                WHERE a.attrelid='public.document_intake'::regclass AND a.attname='warnings'
                  AND NOT a.attisdropped AND a.attnotnull AND a.atttypid='text[]'::regtype
                  AND pg_get_expr(d.adbin,d.adrelid)='''{}''::text[]'),
            'login_id', EXISTS(SELECT FROM pg_attribute WHERE attrelid = 'public.user_account'::regclass
                AND attname = 'login_id' AND NOT attisdropped AND attnotnull),
            'queue', (SELECT count(*) FROM public.document_ingest_queue
                WHERE process_status IN ('pending', 'processing')),
            'app', has_table_privilege('rag_app','public.department','SELECT'),
            'pipeline', has_table_privilege('rag_pipeline','public.document_intake','INSERT')
                AND has_table_privilege('rag_pipeline','public.pipeline_job_result','INSERT')
                AND has_column_privilege('rag_pipeline','public.pipeline_job','job_status','UPDATE')
                AND NOT has_table_privilege('rag_pipeline','public.pipeline_job','UPDATE')
        );
        ROLLBACK;
    """))
    expected = {
        "ledger": [
            ["20261202_01", "20261202_01_rag_v22.sql", CHECKSUM, V22_SHA],
            ["20261203_01", "20261203_01_rag_v23.sql",
             "8630ee7e40f2b07674b70d30588953a2f9d7bc828e58ec0373e4145697a1da2f", SHA],
        ],
        "active_departments": 10, "warnings": True, "login_id": True,
        "queue": 0, "app": True, "pipeline": True,
    }
    if result != expected:
        raise RuntimeError("Live v2.3 catalog or least-privilege contract differs")


def check(mode):
    if mode == "preflight":
        if FENCE.exists() or FENCE.is_symlink():
            raise RuntimeError("Previous write fence requires reconciliation")
        require_idle(-1)
    elif mode == "pause":
        require_idle(-1)
        with FENCE.open("x") as marker:
            json.dump({"database": DATABASE, "source_sha": SHA, "previous_limit": -1}, marker)
            marker.flush()
            os.fsync(marker.fileno())
        state_fd = os.open(STATE, os.O_DIRECTORY)
        try:
            os.fsync(state_fd)
        finally:
            os.close(state_fd)
        set_limit(0)
        require_idle(0)
    elif mode == "verify":
        require_idle(0)
        verified_catalog()
    elif mode == "resume":
        if not FENCE.exists() and not FENCE.is_symlink():
            require_idle(-1)
            return
        saved = private_json(FENCE)
        if saved != {"database": DATABASE, "source_sha": SHA, "previous_limit": -1}:
            raise RuntimeError("Unconfirmed write restriction state")
        if (STATE / "recovery-required").exists():
            # The existing runner invokes resume after its post-commit verifier.
            require_idle(0)
            verified_catalog()
        set_limit(saved["previous_limit"])
        FENCE.unlink()
    else:
        raise ValueError("Unknown service-check mode")


def main():
    from migrate_v21 import verify_identity

    if len(sys.argv) != 4 or sys.argv[2:] != [DATABASE, SHA]:
        raise SystemExit("Expected the approved DB01 v2.3 target and source SHA")
    if os.geteuid() != 0 or socket.gethostname().split(".", 1)[0] != "db01":
        raise SystemExit("Expected root on the enrolled DB01 host")
    os.umask(0o077)
    if subprocess.check_output(["systemctl", "show", "db-migrations.timer",
                                "-p", "ActiveState", "--value"], text=True).strip() != "inactive":
        raise RuntimeError("Unexpected active DB migration timer")
    state = STATE.lstat()
    if not stat.S_ISDIR(state.st_mode) or state.st_uid != 0 or state.st_mode & 0o077:
        raise RuntimeError("Untrusted DB01 deployment state directory")
    verify_identity(CONTAINER, DATABASE, private_json(ROOT / "target.json"))
    check(sys.argv[1])
    print(f"DB01 v2.3 service check passed: {sys.argv[1]}")


if __name__ == "__main__":
    main()
