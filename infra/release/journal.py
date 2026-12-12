"""Serialize release acceptance and deployment attempts in a local SQLite journal."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta

from .contract import MAX_OBSERVATION_AGE, Authorization, InvalidRelease, require_eligible


class Journal:
    def __init__(self, path):
        self.path = path
        with self._transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS manifests (
                    sequence INTEGER PRIMARY KEY,
                    digest TEXT NOT NULL UNIQUE
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS deployments (
                    sequence INTEGER NOT NULL REFERENCES manifests(sequence),
                    service TEXT NOT NULL,
                    artifact TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'PENDING',
                    PRIMARY KEY (sequence, service)
                )
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_deployment
                ON deployments (service)
                WHERE state IN ('DEPLOYING', 'VERIFYING', 'RECOVERY_REQUIRED')
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS authorizations (
                    sequence INTEGER PRIMARY KEY,
                    manifest_hash TEXT NOT NULL REFERENCES manifests(digest),
                    service TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    issued_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS db_resolutions (
                    sequence INTEGER PRIMARY KEY REFERENCES manifests(sequence),
                    history_hash TEXT NOT NULL,
                    successor INTEGER REFERENCES manifests(sequence),
                    reconciled_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS target_authorization
                ON authorizations (manifest_hash, service, sequence)
            """)

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def add_manifest(self, manifest):
        with self._transaction() as db:
            existing = db.execute(
                "SELECT digest FROM manifests WHERE sequence = ?", (manifest.sequence,)
            ).fetchone()
            if existing:
                if existing[0] != manifest.digest:
                    raise InvalidRelease("release history changed")
                return False
            previous = db.execute(
                "SELECT sequence, digest FROM manifests ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            sequence, digest = previous or (0, None)
            if (manifest.sequence, manifest.previous_hash) != (sequence + 1, digest):
                raise InvalidRelease("release history has a gap or a different predecessor")
            db.execute("INSERT INTO manifests VALUES (?, ?)", (manifest.sequence, manifest.digest))
            db.executemany(
                "INSERT INTO deployments (sequence, service, artifact) VALUES (?, ?, ?)",
                [(manifest.sequence, target.service, target.artifact_key) for target in manifest.targets],
            )
            return True

    def add_authorization(self, authorization):
        values = (
            authorization.sequence, authorization.manifest_hash, authorization.service,
            authorization.decision, authorization.mode,
            authorization.issued_at.isoformat(), authorization.expires_at.isoformat(),
        )
        with self._transaction() as db:
            existing = db.execute(
                "SELECT * FROM authorizations WHERE sequence = ?", (authorization.sequence,)
            ).fetchone()
            if existing:
                if existing != values:
                    raise InvalidRelease("approval history changed")
                return False
            (sequence,) = db.execute("SELECT COALESCE(MAX(sequence), 0) FROM authorizations").fetchone()
            if authorization.sequence != sequence + 1:
                raise InvalidRelease("approval history has a gap")
            target = db.execute("""
                SELECT 1 FROM deployments JOIN manifests USING (sequence)
                WHERE digest = ? AND service = ?
            """, (authorization.manifest_hash, authorization.service)).fetchone()
            if target is None:
                raise InvalidRelease("approval is for an unregistered target")
            previous = db.execute("""
                SELECT decision FROM authorizations WHERE manifest_hash = ? AND service = ?
                ORDER BY sequence DESC LIMIT 1
            """, (authorization.manifest_hash, authorization.service)).fetchone()
            if previous and previous[0] == "revoke":
                raise InvalidRelease("a revoked release cannot be reapproved")
            if previous and previous[0] == "hold" and authorization.decision == "deploy":
                if authorization.mode != "independent":
                    raise InvalidRelease("lifting a hold requires independent approval")

            db.execute("INSERT INTO authorizations VALUES (?, ?, ?, ?, ?, ?, ?)", values)
            return True

    def state(self, manifest, service):
        with self._transaction() as db:
            return self._deployment_state(db, manifest, service)

    @staticmethod
    def _deployment_state(db, manifest, service):
        row = db.execute("""
            SELECT state FROM deployments JOIN manifests USING (sequence)
            WHERE sequence = ? AND digest = ? AND service = ?
        """, (manifest.sequence, manifest.digest, service)).fetchone()
        if row is None:
            raise InvalidRelease("release target has not been registered")
        return row[0]

    def check_authorization(self, manifest, service, receipts, *, observed_at, now):
        """Reject an ineligible target before any host preflight or pause."""
        with self._transaction() as db:
            if self._deployment_state(db, manifest, service) != "PENDING":
                raise InvalidRelease("release target is no longer pending")
            self._require_authorization(db, manifest, service, receipts, observed_at, now)

    @staticmethod
    def _require_authorization(db, manifest, service, receipts, observed_at, now):
        row = db.execute("""
            SELECT * FROM authorizations WHERE manifest_hash = ? AND service = ?
            ORDER BY sequence DESC LIMIT 1
        """, (manifest.digest, service)).fetchone()
        if row is None:
            raise InvalidRelease("target is awaiting approval")
        auth = Authorization(*row[:5], *(datetime.fromisoformat(date) for date in row[5:]))
        require_eligible(manifest, service, auth, receipts, observed_at=observed_at, now=now)

    def start(self, manifest, service, receipts, *, observed_at, now):
        """Reserve the target before doing service work. Reconcile any unfinished attempt first."""
        target = manifest.target(service)
        with self._transaction() as db:
            if self._deployment_state(db, manifest, service) != "PENDING":
                return False
            active = db.execute("""
                SELECT 1 FROM deployments WHERE service = ?
                AND state IN ('DEPLOYING', 'VERIFYING', 'RECOVERY_REQUIRED')
            """, (service,)).fetchone()
            if active:
                raise InvalidRelease("an existing attempt requires completion or recovery")
            failed = db.execute("""
                SELECT 1 FROM deployments WHERE service = ? AND artifact = ?
                AND state IN ('FAILED', 'ROLLED_BACK')
            """, (service, target.artifact_key)).fetchone()
            if failed:
                raise InvalidRelease("this artifact has a prior failed deployment")
            if service == "DB01":
                pending = db.execute("""
                    SELECT 1 FROM deployments WHERE service = ? AND sequence < ?
                    AND state NOT IN ('DEPLOYED', 'SUPERSEDED')
                """, (service, manifest.sequence)).fetchone()
                if pending:
                    raise InvalidRelease("an earlier database release needs resolution")
            self._require_authorization(db, manifest, service, receipts, observed_at, now)

            if service != "DB01":
                db.execute("""
                    UPDATE deployments SET state = 'SUPERSEDED'
                    WHERE service = ? AND sequence < ? AND state = 'PENDING'
                """, (service, manifest.sequence))
            db.execute(
                "UPDATE deployments SET state = 'DEPLOYING' WHERE sequence = ? AND service = ?",
                (manifest.sequence, service),
            )
            return True

    def reconcile_db(self, manifest, history, approval, *, identity, now, successor=None):
        """Resolve one failed or revoked DB release using signed database evidence."""
        if identity != {
            "database": "rag_v21_teamdev", "oid": history.oid, "system_identifier": history.system_identifier,
        }:
            raise InvalidRelease("recovery history does not match the enrolled database")
        target = manifest.target("DB01")
        if (history.sequence, history.manifest_hash, history.artifact_key) != (
            manifest.sequence, manifest.digest, target.artifact_key
        ):
            raise InvalidRelease("database history concerns another release")
        if (approval.manifest_hash, approval.history_hash) != (manifest.digest, history.digest):
            raise InvalidRelease("database resolution approval does not match its history")
        if not approval.issued_at <= now < approval.expires_at:
            raise InvalidRelease("database resolution approval expired or not yet applicable")
        if not timedelta(0) <= now - history.observed_at <= MAX_OBSERVATION_AGE:
            raise InvalidRelease("database recovery history is stale")

        expected = tuple((version, digest) for version, _, digest in target.artifact.entries)
        recorded = dict(history.entries)
        if history.entries[-len(expected):] == expected:
            next_state = "DEPLOYED"
            if successor is not None or approval.successor_hash is not None:
                raise InvalidRelease("an applied database batch cannot be superseded")
        else:
            if any(version in recorded for version, _ in expected) or (
                history.entries and history.entries[-1][0] >= expected[0][0]
            ):
                raise InvalidRelease("database history only partly matches the reviewed batch")
            if successor is None or approval.successor_hash != successor.digest:
                raise InvalidRelease("database recovery needs an independently approved replacement")
            replacement = successor.target("DB01").artifact.entries
            if replacement[:len(expected)] != target.artifact.entries:
                raise InvalidRelease("replacement does not preserve the original migration order and hashes")
            next_state = "SUPERSEDED"

        with self._transaction() as db:
            state = self._deployment_state(db, manifest, "DB01")
            resolution = db.execute(
                "SELECT history_hash, successor FROM db_resolutions WHERE sequence = ?",
                (manifest.sequence,),
            ).fetchone()
            successor_sequence = successor.sequence if successor is not None else None
            if resolution == (history.digest, successor_sequence):
                return False
            if resolution:
                raise InvalidRelease("database release already has a recorded resolution")

            revoked = db.execute("""
                SELECT 1 FROM authorizations WHERE manifest_hash = ? AND service = 'DB01'
                AND decision = 'revoke'
            """, (manifest.digest,)).fetchone()
            if state not in ("FAILED", "ROLLED_BACK", "RECOVERY_REQUIRED") and not (
                state == "PENDING" and revoked
            ):
                raise InvalidRelease("database release is not awaiting recovery")

            if successor is not None:
                replacement_state = self._deployment_state(db, successor, "DB01")
                (next_sequence,) = db.execute("""
                    SELECT MIN(sequence) FROM deployments WHERE service = 'DB01' AND sequence > ?
                """, (manifest.sequence,)).fetchone()
                if replacement_state != "PENDING" or next_sequence != successor_sequence:
                    raise InvalidRelease("replacement must be the next pending database release")

            db.execute(
                "INSERT INTO db_resolutions VALUES (?, ?, ?, ?)",
                (manifest.sequence, history.digest, successor_sequence, now.isoformat()),
            )
            db.execute("""
                UPDATE deployments SET state = ? WHERE sequence = ? AND service = 'DB01'
            """, (next_state, manifest.sequence))
            return True

    def verifying(self, manifest, service):
        with self._transaction() as db:
            if self._deployment_state(db, manifest, service) != "DEPLOYING":
                raise InvalidRelease("deployment was not reserved")
            db.execute(
                "UPDATE deployments SET state = 'VERIFYING' WHERE sequence = ? AND service = ?",
                (manifest.sequence, service),
            )

    def finish(self, manifest, receipt):
        """Persist the outcome of a reserved attempt from a verified receipt."""
        service = receipt.service
        target = manifest.target(service)
        if (receipt.sequence, receipt.manifest_hash, receipt.artifact_key) != (
            manifest.sequence, manifest.digest, target.artifact_key
        ):
            raise InvalidRelease("receipt is for another deployment")
        if receipt.status == "DEPLOYED" and receipt.provides != target.provides:
            raise InvalidRelease("receipt differs from the release contract")
        with self._transaction() as db:
            state = self._deployment_state(db, manifest, service)
            if receipt.status == state:
                return False
            if state not in ("DEPLOYING", "VERIFYING", "RECOVERY_REQUIRED") or (
                receipt.status == "DEPLOYED" and state == "DEPLOYING"
            ):
                raise InvalidRelease("deployment cannot transition to this outcome")
            db.execute(
                "UPDATE deployments SET state = ? WHERE sequence = ? AND service = ?",
                (receipt.status, manifest.sequence, service),
            )
            return True
