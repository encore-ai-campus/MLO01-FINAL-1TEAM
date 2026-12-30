import hashlib
import importlib.util
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import migrate_v21 as runner
from release_policy import BASELINE_SHA, REVIEWED_SHA, TEAM_DATABASE, TEAM_V23, ReviewedTeamdevRelease, ReviewedTeamdevV22Release, verify_release
from infra.release.contract import InvalidRelease, read_authorization
from infra.release.journal import Journal


def encode(document):
    return (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()


def release_inputs(source):
    rows = [dict(version=version, path=path, sha256=digest) for version, path, digest in TEAM_V23]
    manifest = encode(dict(schema_version=1, environment="teamdev", sequence=1,
                           previous_manifest_sha256=None, source_sha=source, risk="high",
                           targets=[dict(service="DB01", artifact={"migrations": rows}, provides=[], requires=[])]))
    evidence = encode(dict(schema_version=1, target=TEAM_DATABASE, source_sha=source,
                           migration_sha=REVIEWED_SHA, baseline_sha=BASELINE_SHA, migrations=rows))
    changes = {version: (Path(path).name, digest, b"") for version, path, digest in TEAM_V23}
    return manifest, evidence, changes


class MigrationVerifyTableTests(unittest.TestCase):
    """The table in migration-verify.sql names every increment and what it adds: the audit guard body, the checks and
    functions of system_setting, and the functions only rag_batch runs."""

    FUNCTION = re.compile(r"CREATE OR REPLACE FUNCTION\s+(public\.\w+)\s*\((.*?)\)\s*RETURNS\s.*?AS\s+\$(\w*)\$(.*?)\$\3\$", re.S | re.I)

    @staticmethod
    def signature(name, arguments):
        """Types only: 'p_value JSONB, p_min INT DEFAULT 0' becomes 'jsonb,int'."""
        kinds = (re.sub(r"\s+DEFAULT\s.*", "", item.strip(), flags=re.I).split()[-1].lower()
                 for item in arguments.split(",") if item.strip())
        return f"{name}({','.join(kinds)})"

    def added(self, sql):
        functions = {self.signature(name, args): body for name, args, _, body in self.FUNCTION.findall(sql)}
        found = {"setting_checks": set(re.findall(r"ADD CONSTRAINT chk_system_setting_(\w+)", sql)),
                 "setting_functions": {f for f in functions if f.startswith(("public.fn_setting_is_", "public.fn_check_setting_"))}}
        batch = {name for names, roles in re.findall(r"GRANT EXECUTE ON FUNCTION ([^;]*?) TO ([\w, ]+);", sql)
                 if roles.strip() == "rag_batch" for name in re.findall(r"public\.\w+", names)}
        found["definers"] = {f for f in functions if f.split("(")[0] in batch}
        guard = functions.get("public.v21_guard_audit_action()")
        if guard is not None:
            found["audit_guard"] = hashlib.sha256(guard.encode()).hexdigest()
        return found

    def test_table_follows_the_migration_files(self):
        table = json.loads(re.search(r"\$increments\$(.*?)\$increments\$", runner.VERIFY, re.S)[1])
        files = sorted((Path(runner.HERE) / "migrations/v2.1").glob("*.sql"))
        self.assertEqual([entry["version"] for entry in table], [file.name[:11] for file in files])
        seen = {"setting_checks": set(), "setting_functions": set(), "definers": set()}
        for entry, file in zip(table, files):
            if entry["version"] < "20261220_02":  # the first increment whose result the release check pins
                continue
            with self.subTest(entry["version"]):
                found = self.added(file.read_text(encoding="utf-8"))
                self.assertEqual(entry.get("audit_guard"), found.pop("audit_guard", None))
                for key, names in found.items():
                    # A function replaced later keeps the line of the increment that brought it.
                    listed = set(entry.get(key, ()))
                    self.assertLessEqual(names - seen[key], listed, key)
                    seen[key] |= names | listed


class ReviewedReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.journal = Journal(self.temp / "test-only.sqlite")
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.source = "a" * 40
        self.manifest, self.evidence, self.changes = release_inputs(self.source)
        self.verifier = self.enterContext(patch("infra.release.contract.GitHubAttestations.verify", autospec=True))

    def gate(self, evidence=None, observed=None):
        return ReviewedTeamdevRelease(self.manifest, self.evidence if evidence is None else evidence,
                                      self.journal, {}, observed or self.now)

    def authorization(self, gate, *, sequence=1, decision="deploy", mode="independent", expired=False):
        start = self.now - timedelta(hours=2 if expired else 0, seconds=10)
        stamp = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        document = encode(dict(schema_version=1, environment="teamdev", sequence=sequence,
                               manifest_sha256=gate.manifest.digest, service="DB01", decision=decision, mode=mode,
                               issued_at=stamp(start), expires_at=stamp(start + timedelta(hours=1))))
        self.journal.add_authorization(read_authorization(document, Mock()))

    def test_approved_exact_batch_and_one_reservation(self):
        gate = self.gate()
        gate.verify_plan(TEAM_DATABASE, self.source, self.changes)
        self.journal.add_manifest(gate.manifest)
        self.authorization(gate)
        gate.check_approval()
        self.assertEqual(self.journal.state(gate.manifest, "DB01"), "PENDING")
        gate.reserve()
        self.assertEqual(self.journal.state(gate.manifest, "DB01"), "DEPLOYING")
        with self.assertRaisesRegex(ValueError, "no longer pending"):
            gate.reserve()
        self.assertEqual(self.verifier.call_args_list[1].args[1:], (self.evidence, "db-revalidation"))
        self.assertEqual(self.verifier.call_args_list[1].kwargs, {"source_sha": self.source})

    def v22_manifest(self):
        document = json.loads(self.manifest)
        document["targets"][0]["artifact"]["migrations"] = document["targets"][0]["artifact"]["migrations"][:1]
        return document

    def test_separately_approved_v22_selects_only_one_sql_from_the_revalidated_pair(self):
        gate = ReviewedTeamdevV22Release(encode(self.v22_manifest()), self.evidence, self.journal, {}, self.now)
        self.journal.add_manifest(gate.manifest)
        self.authorization(gate)
        selected = gate.select_plan(self.changes)
        self.assertEqual(list(selected), ["20261202_01"])
        gate.verify_plan(TEAM_DATABASE, self.source, selected)
        gate.check_approval()
        gate.reserve()
        self.assertEqual(self.journal.state(gate.manifest, "DB01"), "DEPLOYING")
        with self.assertRaisesRegex(ValueError, "order or checksums"):
            gate.verify_plan(TEAM_DATABASE, self.source, self.changes)
        with self.assertRaisesRegex(ValueError, "protected dev plan"):
            gate.select_plan({**self.changes, "20261208_00": ("v24", "b", b"")})

    def test_v22_pull_entry_passes_one_file_to_the_runner(self):
        spec = importlib.util.spec_from_file_location("pull_migrations", runner.HERE / "pull-migrations.py")
        pull = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pull)
        with (
            patch.object(pull, "enabled_identity", return_value={"database": TEAM_DATABASE}),
            patch.object(pull, "fetch_dev", return_value=self.source),
            patch.object(pull, "protected_dev", return_value=True),
            patch.object(pull, "approved_merge", return_value=True),
            patch.object(pull, "successful_run", return_value=123),
            patch.object(pull, "reviewed_hooks", return_value=Path("/fixture/service-checks")),
            patch.object(pull, "git_plan", return_value=self.changes),
            patch.object(pull, "apply") as apply,
        ):
            pull.reviewed_teamdev_v22_release(encode(self.v22_manifest()), self.evidence,
                                              self.journal, {}, self.now)
            apply.assert_called_once()
            self.assertEqual(list(apply.call_args.args[3]), ["20261202_01"])
            self.assertIsInstance(apply.call_args.kwargs["reviewed_release"], ReviewedTeamdevV22Release)

    def test_pair_manifest_or_approval_cannot_authorize_v22(self):
        with self.assertRaisesRegex(ValueError, "unexpected teamdev migration manifest"):
            ReviewedTeamdevV22Release(self.manifest, self.evidence, self.journal, {}, self.now)
        pair = self.gate()
        self.journal.add_manifest(pair.manifest)
        self.authorization(pair)
        doc = self.v22_manifest()
        doc["sequence"] = 2
        doc["previous_manifest_sha256"] = pair.manifest.digest
        v22 = ReviewedTeamdevV22Release(encode(doc), self.evidence, self.journal, {}, self.now)
        self.journal.add_manifest(v22.manifest)
        with self.assertRaisesRegex(InvalidRelease, "awaiting approval"):
            v22.check_approval()

    def test_missing_or_mismatched_evidence_and_attestation_fail_closed(self):
        for raw in (b"", self.evidence.replace(b"rag_v21_teamdev", b"rag_dev"),
                    self.evidence.replace(b"20261203_01", b"20261208_00"),
                    self.evidence.replace(self.source.encode(), b"d" * 40)):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "evidence"):
                self.gate(raw)
        self.verifier.side_effect = [None, InvalidRelease("bad attestation")]
        with self.assertRaisesRegex(InvalidRelease, "bad attestation"):
            self.gate()

    def test_plan_excludes_other_targets_hashes_order_and_versions(self):
        gate = self.gate()
        tampered = dict(self.changes)
        first = next(iter(tampered))
        name, _, payload = tampered[first]
        tampered[first] = (name, "0" * 64, payload)
        for target, sha, entries in (("rag_dev", self.source, self.changes),
                                     (TEAM_DATABASE, "b" * 40, self.changes),
                                     (TEAM_DATABASE, self.source, tampered),
                                     (TEAM_DATABASE, self.source, dict(reversed(list(self.changes.items())))),
                                     (TEAM_DATABASE, self.source, {**self.changes, "20261208_00": ("v24", "b", b"")})):
            with self.subTest(target=target, sha=sha, entries=entries), self.assertRaisesRegex(ValueError, "differ"):
                gate.verify_plan(target, sha, entries)
        with self.assertRaisesRegex(ValueError, "Release held"):
            verify_release(self.changes)

    def test_missing_revoked_or_stale_approval_remains_blocked(self):
        gate = self.gate()
        self.journal.add_manifest(gate.manifest)
        with self.assertRaisesRegex(InvalidRelease, "awaiting approval"):
            gate.check_approval()
        with self.assertRaisesRegex(InvalidRelease, "awaiting approval"):
            gate.reserve()
        self.authorization(gate)
        with self.assertRaisesRegex(InvalidRelease, "feed is stale"):
            self.gate(observed=self.now - timedelta(minutes=6)).reserve()
        self.authorization(gate, sequence=2, decision="revoke")
        with self.assertRaisesRegex(InvalidRelease, "held, revoked or expired"):
            gate.reserve()

    def test_other_approval_mode_or_expiry_is_rejected(self):
        gate = self.gate()
        self.journal.add_manifest(gate.manifest)
        self.authorization(gate, mode="protected-dev")
        with self.assertRaisesRegex(InvalidRelease, "separate approval"):
            gate.reserve()
        self.authorization(gate, sequence=2, expired=True)
        with self.assertRaisesRegex(InvalidRelease, "held, revoked or expired"):
            gate.reserve()

    def test_cutover_runner_requires_queue_backup_and_approval_before_commit(self):
        events = []
        gate = Mock()
        gate.prepare = b""
        gate.verify_plan.side_effect = lambda *args: events.append("plan")
        gate.check_approval.side_effect = lambda: events.append("approval")
        gate.reserve.side_effect = lambda: events.append("reserve")

        def sql(*args, **kwargs):
            if args[2] == runner.HISTORY:
                return "{}"
            if "Legacy intake queue must be drained" in args[2]:
                events.append("queue")
            return ""

        def command(args, **kwargs):
            if args[0] == "/fixture/service-checks":
                events.append(args[1])
            return b"same-image"

        identity = {"database": TEAM_DATABASE, "oid": 23, "system_identifier": "42"}
        with (
            patch.object(runner, "verify_identity"),
            patch.object(runner, "psql", side_effect=sql) as psql,
            patch.object(runner, "run", side_effect=command),
            patch.object(runner, "offline_restore", side_effect=lambda *args: (events.append("restore") or ([], ""))) as restore,
            patch.object(runner, "apply_batch", side_effect=lambda *args: events.append("commit")) as commit,
        ):
            def apply():
                runner.apply("fixture", TEAM_DATABASE, self.temp / "state",
                             {"20261202_01": self.changes["20261202_01"]}, self.source,
                             service_checks="/fixture/service-checks", identity=identity, reviewed_release=gate)

            apply()
            self.assertEqual(events, ["plan", "approval", "preflight", "pause", "queue", "restore", "reserve", "commit"])
            events.clear()
            commit.reset_mock()
            gate.check_approval.side_effect = InvalidRelease("awaiting approval")
            with self.assertRaisesRegex(InvalidRelease, "awaiting approval"):
                apply()
            self.assertEqual(events, ["plan"])
            commit.assert_not_called()
            gate.check_approval.side_effect = None
            restore.side_effect = RuntimeError("unverified restore")
            with self.assertRaisesRegex(RuntimeError, "unverified restore"):
                apply()
            commit.assert_not_called()
            def blocked_queue(*args, **kwargs):
                if "Legacy intake" in args[2]:
                    raise RuntimeError("queue not drained")
                return sql(*args, **kwargs)

            psql.side_effect = blocked_queue
            restore.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "queue not drained"):
                apply()
            restore.assert_not_called()
            commit.assert_not_called()

    def test_pull_entry_requires_protected_dev_independent_reviews_and_exact_runs(self):
        spec = importlib.util.spec_from_file_location("pull_migrations", runner.HERE / "pull-migrations.py")
        pull = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pull)
        gate = self.gate()
        with (
            patch.object(pull, "enabled_identity", return_value={"database": TEAM_DATABASE}),
            patch.object(pull, "ReviewedTeamdevV22Release", return_value=gate),
            patch.object(pull, "fetch_dev", return_value=self.source),
            patch.object(pull, "protected_dev", return_value=True) as protected,
            patch.object(pull, "approved_merge", return_value=True) as approved,
            patch.object(pull, "successful_run", return_value=123) as runs,
            patch.object(pull, "reviewed_hooks", return_value=Path("/fixture/service-checks")),
            patch.object(pull, "git_plan", return_value=self.changes),
            patch.object(pull, "apply") as apply,
        ):
            args = (self.manifest, self.evidence, self.journal, {}, self.now)
            pull.reviewed_teamdev_v22_release(*args)
            apply.assert_called_once()
            for check, message in ((protected, "protected dev"), (approved, "independently reviewed"),
                                   (runs, "exact-SHA")):
                apply.reset_mock()
                old = check.return_value
                check.return_value = False
                with self.assertRaisesRegex(RuntimeError, message):
                    pull.reviewed_teamdev_v22_release(*args)
                check.return_value = old
                apply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
