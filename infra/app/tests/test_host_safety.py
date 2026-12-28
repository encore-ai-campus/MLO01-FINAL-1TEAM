"""Review regression checks for the two host routes."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_pull_deploy import cd, NEW, APPROVED


class HostSafety(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app02 = cd.Runtime(self.root, "app02")

    def test_no_implicit_initial_pull_or_failed_digest(self):
        with patch.object(self.app02, "candidate") as candidate, patch.object(self.app02, "preflight") as db:
            with self.assertRaisesRegex(RuntimeError, "--bootstrap"):
                cd.Deployment(self.app02, self.root).run("deploy", APPROVED)
            candidate.assert_not_called()
            db.assert_not_called()
        self.assertFalse((self.root / "state.json").exists())

    def test_legacy_recovered_app02_has_no_bootstrap_to_cancel(self):
        restored = {**NEW, "ref": "rag-api:cd-rollback-" + NEW["image_id"].split(":")[1]}
        path = self.root / "state.json"
        cd.write_state(path, {"current": restored, "previous": None, "failed": {}})
        before = path.read_bytes()
        with patch.object(self.app02, "undo_initial") as undo:
            with self.assertRaisesRegex(RuntimeError, "No recorded previous deployment"):
                cd.Deployment(self.app02, self.root).run("rollback", None)
            undo.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

    def test_check_still_allowed(self):
        with patch.object(self.app02, "candidate", return_value=NEW), \
                patch.object(self.app02, "preflight") as db, patch.object(self.app02, "activate") as up:
            cd.Deployment(self.app02, self.root).run("check", APPROVED)
            db.assert_called_once_with(NEW)
            up.assert_not_called()

    def test_app01_never_cleans_up_an_initial_container(self):
        state = {"current": NEW, "previous": None}
        cd.write_state(self.root / "state.json", state)
        with patch.object(cd.Runtime, "undo_initial") as undo, self.assertRaisesRegex(RuntimeError, "No recorded"):
            cd.Deployment(cd.Runtime(self.root), self.root).run("rollback", None)
        undo.assert_not_called()
        self.assertEqual(cd.read_state(self.root / "state.json"), state)

    def test_corrupt_pending_held_and_audited(self):
        cd.write_state(self.root / "state.json", {"pending": {"target": NEW, "previous": None}})
        with self.assertRaisesRegex(RuntimeError, "Missing recovery"):
            cd.Deployment(self.app02, self.root).run("deploy", None)
        self.assertTrue(cd.read_state(self.root / "state.json")["recovery_required"])
        self.assertIn("recovery-required", (self.root / "history.jsonl").read_text())

    def test_malformed_pending_never_removes_a_container(self):
        for pending in (None, {}, {"target": {}, "previous": None, "bootstrap": True},
                        {"target": NEW, "previous": None, "bootstrap": "false"}):
            cd.write_state(self.root / "state.json", {"pending": pending})
            with patch.object(self.app02, "run") as command, self.assertRaises((RuntimeError, KeyError)):
                cd.Deployment(self.app02, self.root).run("deploy", None)
            command.assert_not_called()
            self.assertTrue(cd.read_state(self.root / "state.json")["recovery_required"])
        self.assertEqual((self.root / "history.jsonl").read_text().count("recovery-required"), 4)

    def test_undo_only_matches_one_owned_container(self):
        cid = "a" * 64
        with patch.object(self.app02, "run", return_value="") as run:
            self.app02.undo_initial(NEW)
            run.assert_called_once()
        for data in [[cid + "\n" + "b" * 64], [cid, f"app02 rag-api /other {NEW['image_id']}"]]:
            with patch.object(self.app02, "run", side_effect=data) as run, self.assertRaises(RuntimeError):
                self.app02.undo_initial(NEW)
            self.assertEqual(run.call_count, len(data))

    def test_main_routes(self):
        state, approval = self.root / "cd-state", self.root / "cd" / "approved.json"
        with patch.multiple(cd, APP=self.root, STATE_DIR=state, APPROVAL=approval), \
                patch.object(cd.os, "geteuid", return_value=0), patch.object(cd.os, "umask"), \
                patch.object(cd, "approval", return_value=None) as read, patch.object(cd, "Deployment") as deploy:
            for host, project, directory, path in [
                ("app01", "app", state, approval),
                ("app02", "app02", state.with_name("cd-state-app02"), approval.with_name("approved-app02.json")),
            ]:
                with patch.object(cd.socket, "gethostname", return_value=host), patch.object(cd.sys, "argv", ["cd"]):
                    cd.main()
                    self.assertEqual(read.call_args.args[0], path)
                    runtime, destination = deploy.call_args.args
                    self.assertEqual((runtime.project, destination), (project, directory))
            for host in ["app01", "app99", "APP02"]:
                with patch.object(cd.socket, "gethostname", return_value=host), \
                        patch.object(cd.sys, "argv", ["cd", "--bootstrap"]), self.assertRaises(RuntimeError):
                    cd.main()

            (state / "app02").mkdir()
            with patch.object(cd.socket, "gethostname", return_value="app02"), \
                    patch.object(cd.sys, "argv", ["cd", "--bootstrap"]), self.assertRaisesRegex(RuntimeError, "legacy"):
                cd.main()
