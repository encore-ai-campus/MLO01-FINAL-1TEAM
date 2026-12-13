"""Preserve the enrolled DB01 write fence across backup, commit and recovery."""

import json
import os
import socket
import stat
import subprocess

from migrate_v21 import psql


def require_db01():
    if os.geteuid() != 0 or socket.gethostname().split(".", 1)[0] != "db01":
        raise SystemExit("Expected root on the enrolled DB01 host")
    os.umask(0o077)


def private_path(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise RuntimeError(f"Untrusted DB01 state path: {path.name}")
    return path


def require_timer_hold():
    status = subprocess.check_output(["systemctl", "show", "db-migrations.timer", "-p", "ActiveState",
                                      "-p", "UnitFileState"], text=True).splitlines()
    if set(status) != {"ActiveState=inactive", "UnitFileState=disabled"}:
        raise RuntimeError("Expected the existing DB migration timer hold")


class WriteFence:
    def __init__(self, container, database, state, sha, verify):
        self.container = container
        self.database = database
        self.state = private_path(state, stat.S_ISDIR)
        # Honor a fence left by the existing operator entry point.
        self.path = state / "v23-service-fence.json"
        self.record = {"database": database, "source_sha": sha, "previous_limit": -1}
        self.verify = verify

    def require_idle(self, limit):
        result = psql(self.container, self.database, """
            BEGIN READ ONLY;
            SELECT json_build_object('limit', datconnlimit, 'other_clients', (
                SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
                AND pid <> pg_backend_pid() AND backend_type = 'client backend'))
            FROM pg_database WHERE datname = current_database() AND datallowconn;
            ROLLBACK;
        """)
        if json.loads(result) != {"limit": limit, "other_clients": 0}:
            raise RuntimeError("Unsafe database connection boundary or concurrent clients")

    def __call__(self, mode):
        require_timer_hold()
        fenced = self.path.exists() or self.path.is_symlink()
        if mode == "preflight":
            if fenced:
                raise RuntimeError("Previous write fence requires reconciliation")
            self.require_idle(-1)
        elif mode == "pause":
            self.require_idle(-1)
            with self.path.open("x") as marker:
                json.dump(self.record, marker)
                marker.flush()
                os.fsync(marker.fileno())
            state_fd = os.open(self.state, os.O_DIRECTORY)
            try:
                os.fsync(state_fd)
            finally:
                os.close(state_fd)
            psql(self.container, self.database, 'ALTER DATABASE rag_v21_teamdev CONNECTION LIMIT 0;')
            self.require_idle(0)
        elif mode == "verify":
            self.require_idle(0)
            self.verify()
        elif mode == "resume":
            if not fenced:
                self.require_idle(-1)
                return
            saved = json.loads(private_path(self.path, stat.S_ISREG).read_bytes())
            if saved != self.record:
                raise RuntimeError("Unconfirmed write restriction state")
            if (self.state / "recovery-required").exists():
                self.require_idle(0)
                self.verify()
            psql(self.container, self.database, 'ALTER DATABASE rag_v21_teamdev CONNECTION LIMIT -1;')
            self.path.unlink()
        else:
            raise ValueError("Unknown service-check mode")
