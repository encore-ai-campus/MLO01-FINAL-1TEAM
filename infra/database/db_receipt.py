"""Observe the live DB01 result for the existing independently signed receipt flow."""

import json
from pathlib import Path

from infra.release.contract import InvalidRelease
from infra.release.db01 import SERVICE, db_target, now
from infra.release.publish_teamdev_v22 import encode
from migrate_v21 import VERIFY, psql


def verify_applied(container, database, manifest, *, verify_catalog=True):
    target = db_target(manifest)
    rows = json.loads(psql(container, database, "BEGIN READ ONLY;\n" + (VERIFY if verify_catalog else "") + """
        SELECT json_agg(json_build_array(version, filename, checksum, commit_sha, result) ORDER BY version)
          FROM db_release.migration_history;
        ROLLBACK;
    """))
    expected = [[version, Path(path).name, digest, manifest.source_sha, "success"]
                for version, path, digest in target.artifact.entries]
    if rows is None or rows[-len(expected):] != expected:
        raise InvalidRelease("live migration history differs from the signed release")


def observed_receipt(container, database, manifest, journal, state):
    if journal.state(manifest, SERVICE) != "VERIFYING" or (state / "recovery-required").exists():
        raise InvalidRelease("DB01 is not ready to issue a successful result")
    verify_applied(container, database, manifest)
    target = db_target(manifest)
    return encode({
        "schema_version": 1, "environment": "teamdev", "service": SERVICE, "sequence": manifest.sequence,
        "manifest_sha256": manifest.digest, "artifact_key": target.artifact_key, "provides": sorted(target.provides),
        "status": "DEPLOYED", "observed_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
