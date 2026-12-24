"""Paired image and service profile checks. No deployment or registry required."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_pull_deploy import cd, OLD, NEW


class ProfileTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = cd.Runtime(self.root)
        self.folder = self.root / "db-profiles"
        self.folder.mkdir(mode=0o700)
        self.old, self.new = dict(OLD), dict(NEW)
        for target, name in [(self.old, "rag_dev"), (self.new, "rag_v21_teamdev")]:
            path = self.path(target)
            path.write_text(f"RAG_DB_NAME={name}\nDATABASE_URL=fixture-only\n")
            path.chmod(0o600)

    def path(self, target):
        return self.folder / (target["image_id"].split(":")[1] + ".env")

    @patch.object(cd, "command")
    def test_preflight_and_activation_use_same_profile_in_both_directions(self, command):
        for target in (self.new, self.old):
            command.reset_mock()
            with patch.object(self.runtime, "image_id", return_value=target["image_id"]), \
                    patch.object(self.runtime, "rollback_contract", return_value=("v1.12", "")):
                if target is self.old:
                    self.runtime.service_env(target, pin=True)
                self.runtime.preflight(target, rollback=target is self.old)
                self.runtime.activate(target)
            self.assertEqual(command.call_count, 3)
            for call in command.call_args_list:
                args = call.args[0]
                path = str(self.path(target))
                self.assertEqual(args[args.index("--env-file") + 1], path)
                self.assertEqual(call.kwargs["env"]["RAG_SERVICE_ENV_FILE"], path)
                self.assertEqual(call.kwargs["env"]["RAG_IMAGE"], target["ref"])
            self.assertNotIn("fixture-only", json.dumps(target))

    def test_no_fallback_after_profile_is_pinned(self):
        self.runtime.service_env(self.old, pin=True)
        self.path(self.old).write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "changed"):
            self.runtime.service_env(self.old, pin=True)
        self.folder.rename(self.root / "unavailable")
        with self.assertRaisesRegex(RuntimeError, "missing"):
            self.runtime.service_env(self.old)
        self.assertIsNone(self.runtime.service_env(self.new))

    def test_link_permissions_and_unknown_image_fail_closed(self):
        self.path(self.old).chmod(0o640)
        with self.assertRaises(RuntimeError):
            self.runtime.service_env(self.old, pin=True)
        self.path(self.old).unlink()
        with self.assertRaises(FileNotFoundError):
            self.runtime.service_env(self.old, pin=True)
        self.path(self.old).symlink_to(self.path(self.new))
        with self.assertRaises(RuntimeError):
            self.runtime.service_env(self.old, pin=True)
        self.folder.chmod(0o755)
        with self.assertRaises(RuntimeError):
            self.runtime.service_env(self.new, pin=True)

    @patch.object(cd, "command")
    def test_live_drift_fails_without_logging_values(self, command):
        self.runtime.service_env(self.old, pin=True)
        desired = {"DATABASE_URL": "fixture-only", "RAG_DB_NAME": "rag_dev"}
        cfg = json.dumps({"services": {"rag-api": {"environment": desired}}})
        command.side_effect = [cfg, '["DATABASE_URL=fixture-only"]']
        self.runtime.check_live_database(self.old)
        for data in ['["DATABASE_URL=other"]', '["DATABASE_URL=fixture-only","RAG_DB_NAME=x"]',
                     '["DATABASE_URL=fixture-only","RAG_DB_CONTRACT=v2.4"]', "invalid"]:
            command.side_effect = [cfg, data]
            with self.assertRaises(RuntimeError) as err:
                self.runtime.check_live_database(self.old)
            self.assertNotIn("fixture-only", str(err.exception))

    @patch.object(cd, "command")
    def test_auth_drift_is_rejected_even_with_same_rag_database(self, command):
        self.runtime.service_env(self.new, pin=True)
        profile = dict(DATABASE_URL="fixture-only", RAG_DB_NAME="rag_v21_teamdev",
                       RAG_DB_CONTRACT="v2.4", AUTH_DATABASE_URL="auth-fixture",
                       AUTH_PUBLIC_ORIGIN="https://example.invalid", AUTH_MODE="local",
                       AUTH_HMAC_KEY="fixture-key", AUTH_REQUIRED="true",
                       AUTH_ACCOUNT_WRITES_ENABLED="false", FORWARDED_ALLOW_IPS="127.0.0.1")
        cfg = json.dumps({"services": {"rag-api": {"environment": profile}}})

        def inspect(values):
            command.side_effect = [cfg, json.dumps([f"{k}={v}" for k, v in values.items()])]
            self.runtime.check_live_database(self.new)

        inspect(profile)
        for key in [*profile, "AUTH_ACCOUNT_DATABASE_URL"]:
            if key.startswith("AUTH_") or key == "FORWARDED_ALLOW_IPS":
                with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "authentication") as err:
                    inspect({**profile, key: "unapproved-fixture"})
                self.assertNotIn("fixture", str(err.exception))
        with self.assertRaisesRegex(RuntimeError, "authentication"):
            inspect({k: v for k, v in profile.items() if k != "AUTH_MODE"})

    def test_recovery_after_restart_blocks_changed_profile_then_restores_pair(self):
        rt = self.runtime
        rt.service_env(self.old, pin=True)
        rt.service_env(self.new, pin=True)
        state = {"pending": {"previous": self.old, "target": self.new}}
        cd.write_state(self.root / "state.json", state)
        path = self.path(self.old)
        original = path.read_bytes()
        path.write_text("wrong")
        with patch.object(rt, "image_id", return_value=self.old["image_id"]), \
                patch.object(rt, "rollback_contract", return_value=("v1.12", "")), \
                patch.object(rt, "verify") as verify, patch.object(cd, "command") as command:
            with self.assertRaises(RuntimeError):
                cd.Deployment(rt, self.root).run("deploy", None)
            command.assert_not_called()
            self.assertTrue(cd.Deployment(rt, self.root).state["recovery_required"])
            path.write_bytes(original)
            cd.Deployment(rt, self.root).run("rollback", None)
            verify.assert_called_once_with(self.old)
            self.assertEqual(command.call_args.kwargs["env"]["RAG_SERVICE_ENV_FILE"], str(path))
            self.assertEqual(cd.Deployment(rt, self.root).state["current"], self.old)

    def test_reject_repin_of_current_state(self):
        self.runtime.service_env(self.old, pin=True)
        with patch.object(self.runtime, "preserve", return_value=dict(OLD)):
            with self.assertRaisesRegex(RuntimeError, "differs"):
                cd.Deployment(self.runtime, self.root).preserve_current(self.old)
