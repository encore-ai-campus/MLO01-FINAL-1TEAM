"""Exercise the host deployment transaction without contacting APP01 or GHCR."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("pull_deploy", ROOT / "pull-deploy.py")
cd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cd)

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
OLD = {"ref": "rag-api:local", "image_id": "sha256:" + "1" * 64}
APPROVED = {"sha": SHA, "digest": DIGEST}
NEW = {**APPROVED, "ref": f"{cd.IMAGE}@{DIGEST}", "run": 12,
       "image_id": "sha256:" + "2" * 64}


class Fixture:
    def __init__(self, app):
        self.app = app
        self.active = OLD
        self.switches = []
        self.schema_error = False
        self.rollback_schema_error = False
        self.api_error = False
        self.interrupted = False

    def candidate(self, approved):
        if approved != APPROVED:
            raise ValueError("unexpected candidate")
        return NEW

    def preflight(self, target, *, rollback=False):
        if self.schema_error or (rollback and target == OLD and self.rollback_schema_error):
            raise RuntimeError("database contract failed")

    def preserve(self):
        return self.active

    def activate(self, target):
        self.active = target
        self.switches.append(target)

    def verify(self, target):
        if target == NEW:
            if self.interrupted:
                raise KeyboardInterrupt
            if self.api_error:
                raise RuntimeError("API failed")
        if self.active != target:
            raise RuntimeError("wrong image")


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.env = self.path / ".env"
        self.original = b"DATABASE_URL=postgresql://example.invalid/dummy\n"
        self.env.write_bytes(self.original)
        self.runtime = Fixture(self.path)

    def tearDown(self):
        self.assertEqual(self.env.read_bytes(), self.original)

    def deploy(self, mode="deploy", approved=APPROVED):
        cd.Deployment(self.runtime, self.path).run(mode, approved)
        return cd.read_state(self.path / "state.json")

    def test_app02_first_release_and_rollback(self):
        self.runtime.project = "app02"
        with (patch.object(self.runtime, "require_empty", create=True) as check,
              patch.object(self.runtime, "undo_initial", create=True) as remove,
              patch.object(self.runtime, "preserve", side_effect=AssertionError)):
            state = self.deploy("bootstrap")
            self.assertEqual(state["current"], NEW)
            self.assertEqual(check.call_count, 2)
            with self.assertRaises(RuntimeError):
                self.deploy("bootstrap")
            state = self.deploy("rollback", None)
            remove.assert_called_once_with(NEW)
            self.assertNotIn("current", state)
            self.assertEqual(state["failed"][DIGEST], SHA)

    def test_app02_rollback_after_failed_first_upgrade_preserves_bootstrap(self):
        self.runtime.project = "app02"
        first = {**OLD, "sha": "c" * 40, "digest": "sha256:" + "d" * 64}
        with (patch.object(self.runtime, "require_empty", create=True),
              patch.object(self.runtime, "candidate", return_value=first)):
            self.deploy("bootstrap", {"sha": first["sha"], "digest": first["digest"]})
        self.runtime.api_error = True
        with patch.object(self.runtime, "undo_initial", create=True) as remove:
            with self.assertRaisesRegex(RuntimeError, "API failed"):
                self.deploy()
            with self.assertRaisesRegex(RuntimeError, "No recorded previous deployment"):
                self.deploy("rollback", None)
            remove.assert_not_called()
        state = cd.read_state(self.path / "state.json")
        self.assertEqual(state["current"], first)
        self.assertEqual(state["failed"], {DIGEST: SHA})
        self.assertNotIn("previous", state)
        self.assertNotIn("pending", state)
        self.assertEqual(self.runtime.switches, [first, NEW, first])
        self.assertEqual(self.runtime.active, first)

    def test_app02_interrupted_upgrade_recovery_keeps_real_rollback_target(self):
        self.runtime.project = "app02"
        earlier = {"image_id": "sha256:" + "3" * 64, "ref": "rag-api:earlier"}
        cd.write_state(self.path / "state.json", {"current": OLD, "previous": earlier})
        self.runtime.interrupted = True
        with self.assertRaises(KeyboardInterrupt):
            self.deploy()
        state = self.deploy(approved=None)
        self.assertEqual(state["current"], OLD)
        self.assertEqual(state["previous"], earlier)
        self.assertEqual(self.deploy("rollback", None)["current"], earlier)
        self.assertEqual(self.runtime.switches, [NEW, OLD, earlier])

    def test_bootstrap_requires_explicit_approval_and_empty_host(self):
        self.runtime.project = "app02"
        with self.assertRaises(RuntimeError):
            self.deploy("bootstrap", None)
        with patch.object(self.runtime, "require_empty", side_effect=RuntimeError, create=True):
            with self.assertRaises(RuntimeError):
                self.deploy("bootstrap")
        self.assertFalse(self.runtime.switches)

    def test_failed_bootstrap_checks_db_before_up_and_recovers_smoke_failure(self):
        self.runtime.project = "app02"
        with (patch.object(self.runtime, "require_empty", create=True),
              patch.object(self.runtime, "undo_initial", create=True) as undo):
            self.runtime.schema_error = True
            with self.assertRaisesRegex(RuntimeError, "database contract"):
                self.deploy("bootstrap")
            self.assertFalse(self.runtime.switches)
            undo.assert_not_called()
            self.runtime.schema_error = False
            other = self.path / "independent"
            other.mkdir()
            self.runtime.api_error = True
            with self.assertRaisesRegex(RuntimeError, "API failed"):
                cd.Deployment(self.runtime, other).run("bootstrap", APPROVED)
            undo.assert_called_once_with(NEW)
            self.assertNotIn("current", cd.read_state(other / "state.json"))

    def test_interrupted_bootstrap_holds_on_uncertain_cleanup(self):
        self.runtime.project = "app02"
        self.runtime.interrupted = True
        with patch.object(self.runtime, "require_empty", create=True), self.assertRaises(KeyboardInterrupt):
            self.deploy("bootstrap")
        with patch.object(self.runtime, "undo_initial", create=True) as undo:
            undo.side_effect = RuntimeError("identity")
            with self.assertRaisesRegex(RuntimeError, "identity"):
                self.deploy(approved=None)
            with self.assertRaisesRegex(RuntimeError, "operator"):
                self.deploy()
            undo.side_effect = None
            self.assertNotIn("pending", self.deploy("rollback", None))

    def test_only_known_hosts_and_owned_container_can_bootstrap(self):
        with self.assertRaises(KeyError):
            cd.Runtime(self.path, "other")
        with self.assertRaises(RuntimeError):
            cd.Runtime(self.path).require_empty()
        runtime = cd.Runtime(self.path, "app02")
        cid = "1" * 64
        with patch.object(runtime, "run", return_value=cid), self.assertRaises(RuntimeError):
            runtime.require_empty()
        with patch.object(runtime, "run", side_effect=[cid, "app rag-api wrong image"]) as run:
            with self.assertRaisesRegex(RuntimeError, "unrelated"):
                runtime.undo_initial(NEW)
            self.assertEqual(run.call_count, 2)
        owned = f"app02 rag-api {self.path} {NEW['image_id']}"
        with patch.object(runtime, "run", side_effect=[cid, owned, None, None]) as run:
            runtime.undo_initial(NEW)
            self.assertEqual(run.call_args_list[-1].args[0], ["docker", "rm", cid])

    def test_success_idempotency_and_manual_rollback(self):
        state = self.deploy()
        self.assertEqual(state["current"], NEW)
        self.assertEqual(state["previous"], OLD)
        self.deploy()
        self.assertEqual(self.runtime.switches, [NEW])
        state = self.deploy("rollback", None)
        self.assertEqual(state["current"], OLD)
        self.assertEqual(state["failed"], {DIGEST: SHA})
        self.deploy()
        self.assertEqual(self.runtime.switches, [NEW, OLD])
        history = (self.path / "history.jsonl").read_text()
        self.assertNotIn("DATABASE_URL", history)

    def test_no_approval_skips_candidate(self):
        with patch.object(self.runtime, "candidate") as candidate:
            self.deploy(approved=None)
            candidate.assert_not_called()
        self.assertFalse(self.runtime.switches)

    def test_api_failure_restores_old_image_and_blocks_retry(self):
        self.runtime.api_error = True
        with self.assertRaisesRegex(RuntimeError, "API failed"):
            self.deploy()
        self.assertEqual(self.runtime.switches, [NEW, OLD])
        state = self.deploy()
        self.assertEqual(state["failed"], {DIGEST: SHA})
        self.assertEqual(self.runtime.switches, [NEW, OLD])

    def test_interruption_restores_on_next_run_even_without_approval(self):
        self.runtime.interrupted = True
        with self.assertRaises(KeyboardInterrupt):
            self.deploy()
        self.assertEqual(self.runtime.active, NEW)
        state = self.deploy(approved=None)
        self.assertNotIn("pending", state)
        self.assertEqual(state["current"], OLD)
        self.assertEqual(self.runtime.switches, [NEW, OLD])

    def test_bad_database_schema_blocks_before_switch(self):
        self.runtime.schema_error = True
        with self.assertRaisesRegex(RuntimeError, "database contract failed"):
            self.deploy()
        self.assertEqual(self.runtime.switches, [])
        self.assertEqual(self.deploy()["failed"], {DIGEST: SHA})

    def test_incompatible_fallback_requires_operator_before_new_attempts(self):
        self.runtime.api_error = True
        self.runtime.rollback_schema_error = True
        with self.assertRaisesRegex(RuntimeError, "database contract failed"):
            self.deploy()
        self.assertEqual(self.runtime.switches, [NEW])
        state = cd.read_state(self.path / "state.json")
        self.assertTrue(state["recovery_required"])
        self.assertEqual(state["pending"]["previous"], OLD)

        self.runtime.rollback_schema_error = False
        with self.assertRaisesRegex(RuntimeError, "requires operator verification"):
            self.deploy()
        self.assertEqual(self.runtime.switches, [NEW])
        state = self.deploy("rollback", None)
        self.assertNotIn("recovery_required", state)
        self.assertEqual(self.runtime.switches, [NEW, OLD])
        self.assertEqual(state["failed"], {DIGEST: SHA})

    def test_invalid_rollback_json_holds_recovery_until_operator_retry(self):
        self.runtime.api_error = True
        runtime = cd.Runtime(self.path)

        def check_contract(target, *, rollback=False):
            if rollback:
                runtime.rollback_contract(target["image_id"])

        with (
            patch.object(self.runtime, "preflight", side_effect=check_contract),
            patch.object(runtime, "run", return_value="["),
            self.assertRaises(json.JSONDecodeError),
        ):
            self.deploy()

        state = cd.read_state(self.path / "state.json")
        self.assertTrue(state["recovery_required"])
        self.assertEqual(state["pending"], {"previous": OLD, "target": NEW})
        history = (self.path / "history.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(history[-1])["event"], "recovery-required")
        with self.assertRaisesRegex(RuntimeError, "requires operator verification"):
            self.deploy(approved=None)
        self.assertEqual(self.runtime.switches, [NEW])

        state = self.deploy("rollback", None)
        self.assertNotIn("recovery_required", state)
        self.assertNotIn("pending", state)
        self.assertEqual(state["current"], OLD)
        self.assertEqual(state["failed"], {DIGEST: SHA})
        self.assertEqual(self.runtime.switches, [NEW, OLD])

    def test_non_string_image_environment_blocks_rollback_before_compose(self):
        runtime = cd.Runtime(self.path)
        with (
            patch.object(runtime, "image_id", return_value=OLD["image_id"]),
            patch.object(runtime, "run", return_value='["APP_IMAGE_DB_CONTRACT=v2.1", null]'),
            patch.object(cd, "read_rollback_contracts") as history,
            patch.object(runtime, "compose") as compose,
        ):
            with self.assertRaisesRegex(RuntimeError, "Unexpected image environment"):
                runtime.preflight(OLD, rollback=True)
            history.assert_not_called()
            compose.assert_not_called()

    def test_incompatible_manual_rollback_keeps_the_active_release(self):
        self.deploy()
        self.runtime.rollback_schema_error = True
        with self.assertRaisesRegex(RuntimeError, "database contract failed"):
            self.deploy("rollback", None)
        self.assertEqual(self.runtime.switches, [NEW])
        self.assertEqual(cd.read_state(self.path / "state.json")["current"], NEW)

    def test_preflight_rejects_changed_local_image_before_running_a_probe(self):
        runtime = cd.Runtime(self.path)
        with patch.object(runtime, "image_id", return_value=OLD["image_id"]), patch.object(runtime, "compose") as compose:
            with self.assertRaisesRegex(RuntimeError, "recorded image ID"):
                runtime.preflight(NEW)
            compose.assert_not_called()

    def test_standard_preflight_preserves_existing_contract_resolution(self):
        runtime = cd.Runtime(self.path)
        with (
            patch.object(runtime, "image_id", return_value=OLD["image_id"]),
            patch.object(runtime, "rollback_contract") as contract,
            patch.object(runtime, "compose"),
        ):
            runtime.preflight(OLD)
            contract.assert_not_called()

    def test_unmarked_legacy_images_use_enrolled_contract_for_their_image_id(self):
        runtime = cd.Runtime(self.path)
        legacy_contracts = {OLD["image_id"]: "v1.12", NEW["image_id"]: "v2.1"}
        with (
            patch.object(runtime, "image_id", side_effect=[OLD["image_id"], NEW["image_id"]]),
            patch.object(runtime, "run", return_value='["PATH=/usr/bin"]') as inspect,
            patch.object(cd, "read_rollback_contracts", return_value=legacy_contracts),
            patch.object(runtime, "compose") as compose,
        ):
            runtime.preflight(OLD, rollback=True)
            runtime.preflight(NEW, rollback=True)
        self.assertIn("APP_IMAGE_DB_CONTRACT=v1.12", compose.call_args_list[1].args[1])
        self.assertIn("APP_IMAGE_DB_CONTRACT=v2.1", compose.call_args_list[3].args[1])
        self.assertEqual([call.args[0][-1] for call in inspect.call_args_list], [OLD["image_id"], NEW["image_id"]])

    def test_unmarked_without_matching_history_is_held_before_compose(self):
        runtime = cd.Runtime(self.path)
        with (
            patch.object(runtime, "image_id", return_value=OLD["image_id"]),
            patch.object(runtime, "run", return_value="null"),
            patch.object(cd, "read_rollback_contracts", return_value={NEW["image_id"]: "v1.12"}),
            patch.object(runtime, "compose") as compose,
        ):
            with self.assertRaisesRegex(RuntimeError, "could not be verified"):
                runtime.preflight(OLD, rollback=True)
            compose.assert_not_called()

    def test_declared_image_contract_takes_precedence_over_host_history(self):
        runtime = cd.Runtime(self.path)
        with (
            patch.object(runtime, "run", return_value='["APP_IMAGE_DB_CONTRACT=v2.4", "APP_IMAGE_DB_FEATURES=settings"]'),
            patch.object(cd, "read_rollback_contracts") as history,
        ):
            self.assertEqual(runtime.rollback_contract(NEW["image_id"]), ("v2.4", "settings"))
            history.assert_not_called()

    def test_rollback_probe_uses_v24_requirements_from_the_inspected_image(self):
        runtime = cd.Runtime(self.path)
        with (
            patch.object(runtime, "image_id", return_value=NEW["image_id"]),
            patch.object(runtime, "run", return_value='["APP_IMAGE_DB_CONTRACT=v2.4", "APP_IMAGE_DB_FEATURES=settings"]'),
            patch.object(runtime, "compose") as compose,
        ):
            runtime.preflight(NEW, rollback=True)
        self.assertIn("APP_IMAGE_DB_FEATURES=settings", compose.call_args_list[1].args[1])

    def test_concurrent_invocation_does_not_acquire_lock(self):

        with cd.locked(self.path / "deploy.lock") as first, cd.locked(self.path / "deploy.lock") as second:
            self.assertTrue(first)
            self.assertFalse(second)

    def test_host_command_uses_existing_env_file_and_image_only_override(self):
        runtime = cd.Runtime(self.path)
        with patch.object(cd, "command") as command:
            runtime.compose(NEW, ["config", "--quiet"])
        args = command.call_args.args[0]
        self.assertIn(str(self.env), args)
        self.assertEqual(command.call_args.kwargs["env"]["RAG_IMAGE"], NEW["ref"])
        self.assertNotIn("DATABASE_URL", command.call_args.kwargs["env"])


class CandidateTest(unittest.TestCase):
    def test_failed_ci_blocks_before_any_docker_or_attestation_command(self):
        runtime = cd.Runtime(Path("/opt/app"))
        run = {"id": 42, "path": cd.WORKFLOW, "head_sha": SHA, "head_branch": "dev",
               "head_repository": {"full_name": cd.REPO}, "event": "push",
               "status": "completed", "conclusion": "failure"}
        with patch.object(cd, "github_json", return_value={"workflow_runs": [run]}), patch.object(runtime, "run") as command:
            with self.assertRaisesRegex(RuntimeError, "No successful"):
                runtime.candidate(APPROVED)
            command.assert_not_called()

    def test_successful_rag_without_publication_is_not_eligible(self):
        run = {"id": 42, "path": cd.WORKFLOW, "head_sha": SHA, "head_branch": "dev",
               "head_repository": {"full_name": cd.REPO}, "event": "push",
               "status": "completed", "conclusion": "success"}
        with patch.object(cd, "github_json", side_effect=[{"workflow_runs": [run]}, {"jobs": []}]):
            with self.assertRaisesRegex(RuntimeError, "No successful"):
                cd.successful_ci(SHA)

    def test_mismatched_tag_digest_blocks_before_attestation(self):
        runtime = cd.Runtime(Path("/opt/app"))
        with patch.object(cd, "successful_ci", return_value=12), patch.object(runtime, "run", return_value="Digest: " + OLD["image_id"]) as command:
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                runtime.candidate(APPROVED)
            self.assertEqual(command.call_count, 1)

    def test_attestation_failure_blocks_pull(self):
        runtime = cd.Runtime(Path("/opt/app"))
        output = ["Digest: " + DIGEST, RuntimeError("attestation failed")]
        with patch.object(cd, "successful_ci", return_value=12), patch.object(runtime, "run", side_effect=output) as command:
            with self.assertRaisesRegex(RuntimeError, "attestation failed"):
                runtime.candidate(APPROVED)
            self.assertEqual(command.call_count, 2)
            flags = command.call_args.args[0]
            self.assertIn("refs/heads/dev", flags)
            self.assertIn(SHA, flags)
            self.assertIn(f"{cd.REPO}/{cd.WORKFLOW}", flags)
            self.assertIn("--deny-self-hosted-runners", flags)

    def test_verified_digest_is_pulled_and_revision_is_checked(self):
        runtime = cd.Runtime(Path("/opt/app"))
        output = ["Digest: " + DIGEST, None, None, SHA, NEW["image_id"]]
        with patch.object(cd, "successful_ci", return_value=12), patch.object(runtime, "run", side_effect=output) as command:
            self.assertEqual(runtime.candidate(APPROVED), NEW)
            self.assertEqual(command.call_args_list[2].args[0], ["docker", "pull", NEW["ref"]])


if __name__ == "__main__":
    unittest.main()
