"""Paired image and service profile checks. No deployment or registry required."""
import json
import os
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

    def compose_source(self, path):
        return json.dumps({"services": {"rag-api": {"env_file": [{"path": str(path)}]}}})

    @patch.object(cd, "command")
    def test_stale_compose_rejected_before_db_probe(self, command):
        command.return_value = self.compose_source(self.root / ".env")
        with patch.object(self.runtime, "image_id", return_value=self.new["image_id"]):
            with self.assertRaisesRegex(RuntimeError, "Compose"):
                self.runtime.preflight(self.new)
        self.assertFalse(any("run" in call.args[0] for call in command.call_args_list))

    @patch.object(cd, "command")
    def test_multiple_optional_and_overridden_sources_fail_closed(self, command):
        self.runtime.service_env(self.new, pin=True)
        path = self.path(self.new)
        entry = {"path": str(path)}
        for service in ({"env_file": [entry, entry]},
                        {"env_file": [{**entry, "required": False}]},
                        {"env_file": [entry], "environment": {"DATABASE_URL": "override"}},
                        {}):
            command.return_value = json.dumps({"services": {"rag-api": service}})
            with self.assertRaisesRegex(RuntimeError, "Compose"):
                self.runtime.check_profile_source(self.new, path)

    @patch.object(cd, "command")
    def test_literal_dollars_compared_exactly_once(self, command):
        self.runtime.service_env(self.new, pin=True)
        env = {"DATABASE_URL": "fixture$$literal", "AUTH_HMAC_KEY": "two$$$$end"}
        cfg = json.dumps({"services": {"rag-api": {"environment": env}}})
        for suffix in ("$", "$$"):
            command.side_effect = [cfg, json.dumps(["DATABASE_URL=fixture" + suffix + "literal",
                                                    "AUTH_HMAC_KEY=two$$end"])]
            if suffix == "$":
                self.runtime.check_live_database(self.new)
            else:
                with self.assertRaisesRegex(RuntimeError, "binding differs"):
                    self.runtime.check_live_database(self.new)

    def test_preserve_must_validate_running_settings_before_preflight(self):
        rt = self.runtime
        with (patch.object(rt, "live", return_value=(self.old["image_id"], 0)),
              patch.object(rt, "run"), patch.object(rt, "preflight") as probe,
              patch.object(rt, "check_live_database", side_effect=RuntimeError("drift"))):
            with self.assertRaisesRegex(RuntimeError, "drift"):
                rt.preserve()
            probe.assert_not_called()

    def test_verify_checks_live_binding_after_http(self):
        rt = self.runtime
        with (patch.object(cd, "wait_healthy"),
              patch.object(rt, "check_live_database", side_effect=RuntimeError("drift")) as guard):
            with self.assertRaisesRegex(RuntimeError, "drift"):
                rt.verify(self.new)
            guard.assert_called_once_with(self.new)

    def test_profile_file_and_directory_owner_and_link_count(self):
        uid = os.geteuid()
        with patch.object(cd.os, "geteuid", return_value=uid + 1):
            with self.assertRaisesRegex(RuntimeError, "directory"):
                self.runtime.service_env(self.new, pin=True)
        with patch.object(cd.os, "geteuid", side_effect=[uid, uid + 1]):
            with self.assertRaisesRegex(RuntimeError, "Unsafe database profile"):
                self.runtime.service_env(self.new, pin=True)
        (self.root / "alias").hardlink_to(self.path(self.new))
        with self.assertRaisesRegex(RuntimeError, "Unsafe database profile"):
            self.runtime.service_env(self.new, pin=True)

    @patch.object(cd, "command")
    def test_preflight_and_activation_use_same_profile_in_both_directions(self, command):
        for target in (self.new, self.old):
            command.reset_mock()
            command.return_value = self.compose_source(self.path(target))
            with patch.object(self.runtime, "image_id", return_value=target["image_id"]), \
                    patch.object(self.runtime, "rollback_contract", return_value=("v1.12", "")):
                if target is self.old:
                    self.runtime.service_env(target, pin=True)
                self.runtime.preflight(target, rollback=target is self.old)
                self.runtime.activate(target)
            self.assertEqual(command.call_count, 5)
            self.assertIn("--no-env-resolution", command.call_args_list[0].args[0])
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
            command.return_value = self.compose_source(path)
            cd.Deployment(rt, self.root).run("rollback", None)
            verify.assert_called_once_with(self.old)
            self.assertEqual(command.call_args.kwargs["env"]["RAG_SERVICE_ENV_FILE"], str(path))
            self.assertEqual(cd.Deployment(rt, self.root).state["current"], self.old)

    def test_reject_repin_of_current_state(self):
        self.runtime.service_env(self.old, pin=True)
        with patch.object(self.runtime, "preserve", return_value=dict(OLD)):
            with self.assertRaisesRegex(RuntimeError, "differs"):
                cd.Deployment(self.runtime, self.root).preserve_current(self.old)
