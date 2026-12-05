"""Run against the network-isolated PostgreSQL fixture started by the shell test."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from migrate_v21 import TARGET_IDENTITY, apply, psql, read_plan, verify_identity


database = "rag_v21_teamdev"
container, state, fixture = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
identity = json.loads(psql(container, database, TARGET_IDENTITY))
verify_identity(container, database, identity)
try:
    verify_identity(container, database, {**identity, "oid": identity["oid"] + 1})
except RuntimeError as error:
    assert "identity" in str(error)
else:
    raise AssertionError("A different database identity was accepted")

spec = importlib.util.spec_from_file_location("pull", Path(__file__).resolve().parents[1] / "pull-migrations.py")
pull = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pull)
with patch.object(pull, "run", side_effect=[b"1" * 40 + b"\n", b"", b"2" * 40 + b"\n",
                                           subprocess.CalledProcessError(1, "merge-base")]) as git:
    try:
        pull.fetch_dev(state)
    except subprocess.CalledProcessError:
        assert git.call_count == 4
        assert "--is-ancestor" in git.call_args.args[0]
    else:
        raise AssertionError("A non-descendant revision advanced the trusted ref")

plan = read_plan({file.name: file.read_bytes() for file in fixture.iterdir()})
permission_test = read_plan({"99991231_01_denied_auth_write.sql":
                             b"ALTER TABLE upmutok_auth.db_cicd_identity ADD COLUMN forbidden int;\n"})
try:
    apply(container, database, state, plan | permission_test, "1" * 40, identity=identity)
except subprocess.CalledProcessError:
    assert not (state / "recovery-required").exists()
    assert any("must be owner" in log.read_text() or "permission denied" in log.read_text()
               for log in state.glob("backup-*/deploy.log"))
else:
    raise AssertionError("The migration role could change the auth schema")

hooks = state / "fixture-service-checks"
hooks.write_text('#!/bin/sh\n[ "$1" != verify ]\n')
hooks.chmod(0o700)
change = read_plan({"99991231_02_service_probe.sql":
                    b"ALTER TABLE public.db_cicd_fixture ADD COLUMN probe boolean;\n"})
try:
    apply(container, database, state, plan | change, "2" * 40, service_checks=hooks, identity=identity)
except subprocess.CalledProcessError:
    assert (state / "recovery-required").is_file()
    assert psql(container, database, "SELECT count(*) FROM db_release.migration_history "
                "WHERE version='99991231_02';") == "1"
else:
    raise AssertionError("A post-commit service failure was accepted")
try:
    apply(container, database, state, plan | change, "2" * 40, identity=identity)
except RuntimeError as error:
    assert "requires administrator review" in str(error)
else:
    raise AssertionError("An unresolved post-commit recovery hold permitted another run")
print("Target identity, rewritten ref, scoped role and post-commit recovery hold verified")
